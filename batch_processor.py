"""
Whispered - Batch Processor
Process multiple audio/video files in sequence
"""

import os
import threading
from dataclasses import dataclass
from typing import Optional, List
from enum import Enum
from PyQt6.QtCore import QObject, pyqtSignal

from core.base_worker import BaseWorker
from core.logger import get_logger
from core.worker_registry import WorkerRegistry
from transcriber import Transcriber, TranscriptionResult

logger = get_logger(__name__)


# ============================================================================
# DATA CLASSES
# ============================================================================

class BatchStatus(Enum):
    """Status of a batch item."""
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETE = "complete"
    ERROR = "error"
    CANCELLED = "cancelled"


@dataclass
class BatchItem:
    """A single item in the batch queue."""
    filepath: str
    status: BatchStatus = BatchStatus.PENDING
    progress: int = 0
    message: str = ""
    result: Optional[TranscriptionResult] = None
    error: Optional[str] = None
    # The persistent queue (UX-14): the stored row this item mirrors, and
    # the settings it was queued with. With a snapshot the worker uses
    # *its* transcription settings, not whatever the controls say when the
    # batch starts.
    queue_id: Optional[int] = None
    transcription: Optional[dict] = None
    # What the recipe's later steps are doing for this file (the queue
    # runs them after transcription): shown beside the name. ``follow_up_error``
    # is set when one failed — the item stays COMPLETE (its transcript is
    # saved) but is offered a Retry; ``awaiting_follow_up`` marks a
    # restored item whose transcript exists and whose steps still wait.
    stage: str = ""
    follow_up_error: str = ""
    awaiting_follow_up: bool = False

    @property
    def filename(self) -> str:
        return os.path.basename(self.filepath)

    @property
    def is_complete(self) -> bool:
        return self.status in (BatchStatus.COMPLETE, BatchStatus.ERROR, BatchStatus.CANCELLED)


@dataclass
class ExportOutcome:
    """Result of exporting a single batch item's transcription.

    Returned by :meth:`BatchProcessor.export_all` to make per-item I/O
    failures visible instead of swallowing them silently.
    """
    path: str                  # intended output path (may not exist on failure)
    success: bool
    error: str = ""            # empty when success is True


def free_stem(folder: str, stem: str, extensions: tuple[str, ...]) -> str:
    """*stem*, or "stem (2)", "stem (3)"… — the first one for which none of
    the files exists in *folder*, so an export never replaces anything."""
    name, n = stem, 2
    while any(os.path.exists(os.path.join(folder, f"{name}.{ext}")) for ext in extensions):
        name, n = f"{stem} ({n})", n + 1
    return name


# ============================================================================
# BATCH WORKER
# ============================================================================

class BatchWorker(BaseWorker):
    """Worker thread for processing batch items."""

    # Signals
    # The item itself, not its row: rows shift when the user removes a file
    # from the list while another is being transcribed.
    item_started = pyqtSignal(object)           # BatchItem
    item_progress = pyqtSignal(object, int, str)  # BatchItem, percentage, message
    item_finished = pyqtSignal(object, object)  # BatchItem, TranscriptionResult
    item_error = pyqtSignal(object, str)        # BatchItem, error message
    batch_finished = pyqtSignal()

    def __init__(
        self,
        items: List[BatchItem],
        model_name: str,
        language: str = 'auto',
        translate: bool = False,
        n_threads: int = 4,
        enable_diarization: bool = False,
        num_speakers: Optional[int] = None,
        use_gpu: bool = True,
        parent: Optional[QObject] = None,
        transcriber: Optional[Transcriber] = None,
        asr_engine: Optional[str] = None,
    ):
        super().__init__(parent)
        self.items = items
        self.model_name = model_name
        self.language = language
        self.translate = translate
        self.n_threads = n_threads
        self.enable_diarization = enable_diarization
        self.num_speakers = num_speakers
        self.use_gpu = use_gpu
        self.asr_engine = asr_engine
        self._transcriber = transcriber if transcriber is not None else Transcriber()
        self._current_item: Optional[BatchItem] = None
        self._batch_finished_emitted = False
        # Set when the current item's transcription ends — or on cancel():
        # Transcriber.cancel() retires the worker and disconnects its
        # signals, so its "Cancelled" error never reaches this thread.
        self._item_done: Optional[threading.Event] = None

    def cancel(self):
        """Cancel the batch processing."""
        super().cancel()
        self._transcriber.cancel()
        item_done = self._item_done
        if item_done is not None:
            item_done.set()

    def _on_error(self, msg: str) -> None:
        # No batch-level error signal exists (only per-item item_error);
        # the execute/finally path has already made every item terminal and
        # emitted batch_finished before BaseWorker forwards the exception.
        logger.error("BatchWorker: unexpected failure, batch aborted: %s", msg)

    def _execute(self):
        """Process all items in sequence."""
        aborted = False
        try:
            while not self.is_cancelled():
                item = next(
                    (i for i in list(self.items) if i.status == BatchStatus.PENDING), None)
                if item is None:
                    break

                self._current_item = item
                self._process_item(item)
        except Exception as exc:
            aborted = True
            if not self.is_cancelled():
                self._mark_current_item_failed(str(exc))
            raise
        finally:
            if aborted or self.is_cancelled():
                self._cancel_unfinished_items()
            self._emit_batch_finished_once()

    def _mark_current_item_failed(self, error: str) -> None:
        """Record a fatal per-item failure before BaseWorker handles it."""
        item = self._current_item
        if item is None or item.is_complete:
            return

        item.status = BatchStatus.ERROR
        item.error = error
        self.item_error.emit(item, error)

    def _cancel_unfinished_items(self) -> None:
        """Make every item terminal when the batch is aborted or cancelled."""
        for item in self.items:
            if item.status in (BatchStatus.PENDING, BatchStatus.PROCESSING):
                item.status = BatchStatus.CANCELLED

    def _emit_batch_finished_once(self) -> None:
        """Emit the batch terminal signal at most once for this worker."""
        if self._batch_finished_emitted:
            return
        self._batch_finished_emitted = True
        self.batch_finished.emit()

    def _process_item(self, item: BatchItem):
        """Process a single batch item."""
        item.status = BatchStatus.PROCESSING
        self.item_started.emit(item)

        # Create synchronous processing using events
        finished_event = threading.Event()
        self._item_done = finished_event
        if self.is_cancelled():
            item.status = BatchStatus.CANCELLED
            return
        error_holder = [None]
        result_holder = [None]

        def on_progress(pct, msg):
            item.progress = pct
            item.message = msg
            self.item_progress.emit(item, pct, msg)

        def on_finished(result):
            result_holder[0] = result
            finished_event.set()

        def on_error(error):
            error_holder[0] = error
            finished_event.set()

        # Start transcription — with the item's own queued settings when it
        # has them, else the batch-wide ones.
        own = item.transcription or {}
        worker = self._transcriber.transcribe(
            filepath=item.filepath,
            model_name=own.get("model_name", self.model_name),
            language=own.get("language", self.language),
            translate=own.get("translate", self.translate),
            n_threads=own.get("n_threads", self.n_threads),
            enable_diarization=own.get("enable_diarization", self.enable_diarization),
            num_speakers=self.num_speakers,
            initial_prompt=own.get("initial_prompt"),
            use_gpu=own.get("use_gpu", self.use_gpu),
            batch_vad=own.get("batch_vad"),
            language_windows=own.get("language_windows"),
            asr_engine=own.get("asr_engine", self.asr_engine),
            _cohere_options={key: own[key] for key in
                             ("cohere_variant", "cohere_transcript_mode", "cohere_model_dir") if key in own},
            on_progress=on_progress,
            on_finished=on_finished,
            on_error=on_error,
            # Model preparation is performed by MainWindow before this
            # QThread starts; it may display Qt dialogs and is unsafe here.
            models_ready=True,
            # This thread blocks below and has no event loop to run queued
            # callbacks in.
            direct_callbacks=True,
        )
        if self.is_cancelled():          # cancel() ran before the job existed
            self._transcriber.cancel()

        # Model download/setup can fail before TranscriptionWorker exists.
        # In that case no callback is guaranteed, so waiting on the event
        # would deadlock this batch thread forever.
        if worker is None:
            item.status = BatchStatus.ERROR
            item.error = "Model download failed"
            self.item_error.emit(item, item.error)
            return

        # Wait for completion
        finished_event.wait()

        if self.is_cancelled():
            item.status = BatchStatus.CANCELLED
            return

        if error_holder[0]:
            item.status = BatchStatus.ERROR
            item.error = error_holder[0]
            self.item_error.emit(item, error_holder[0])
        else:
            item.status = BatchStatus.COMPLETE
            item.result = result_holder[0]
            item.progress = 100
            self.item_finished.emit(item, result_holder[0])


# ============================================================================
# BATCH PROCESSOR
# ============================================================================

class BatchProcessor(QObject):
    """
    Manage batch processing of multiple audio/video files.

    Usage:
        processor = BatchProcessor()
        processor.add_files(["/path/to/file1.mp4", "/path/to/file2.mp4"])
        processor.start(model_name="base", language="auto")
    """

    # Signals (forwarded from worker). The index is the item's row at the
    # moment of the signal; connect directly and don't keep it.
    item_started = pyqtSignal(int)
    item_progress = pyqtSignal(int, int, str)
    item_finished = pyqtSignal(int, object)
    item_error = pyqtSignal(int, str)
    batch_finished = pyqtSignal()

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._items: List[BatchItem] = []
        self._worker: Optional[BatchWorker] = None
        # Created on the first start(), on the GUI thread; owns the
        # transcription child of every batch so shutdown() can bound it.
        self._transcriber: Optional[Transcriber] = None
        # Keeps a batch thread alive until its QThread really finishes.
        self._registry = WorkerRegistry(parent=self)

    @property
    def items(self) -> List[BatchItem]:
        """Get all batch items."""
        return self._items.copy()

    @property
    def count(self) -> int:
        """Get number of items in queue."""
        return len(self._items)

    @property
    def pending_count(self) -> int:
        """Get number of pending items."""
        return sum(1 for item in self._items if item.status == BatchStatus.PENDING)

    @property
    def complete_count(self) -> int:
        """Get number of completed items."""
        return sum(1 for item in self._items if item.status == BatchStatus.COMPLETE)

    @property
    def is_processing(self) -> bool:
        """Check if batch is currently processing."""
        return self._worker is not None and self._worker.isRunning()

    def add_file(
        self, filepath: str, *, queue_id: Optional[int] = None,
        transcription: Optional[dict] = None,
    ) -> bool:
        """Add a file to the batch queue."""
        if not os.path.isfile(filepath):
            return False

        # Check for duplicates
        for item in self._items:
            if item.filepath == filepath:
                return False

        self._items.append(BatchItem(
            filepath=filepath, queue_id=queue_id, transcription=transcription,
        ))
        return True

    def append_item(self, item: BatchItem) -> None:
        """Add a ready-made item (a stored queue item restored at startup)."""
        self._items.append(item)

    def find_by_queue_id(self, queue_id: int) -> Optional[BatchItem]:
        return next((i for i in self._items if i.queue_id == queue_id), None)

    def add_files(self, filepaths: List[str]) -> int:
        """Add multiple files. Returns count of successfully added files."""
        count = 0
        for path in filepaths:
            if self.add_file(path):
                count += 1
        return count

    def remove_item(self, index: int) -> bool:
        """Remove an item from the queue (only if not processing)."""
        if index < 0 or index >= len(self._items):
            return False

        item = self._items[index]
        if item.status == BatchStatus.PROCESSING:
            return False

        self._items.pop(index)
        return True

    def clear(self):
        """Clear all items (cancels if processing)."""
        if self.is_processing:
            self.cancel()
        # A new list: a cancelled batch thread may still be walking the old one.
        self._items = []

    def clear_completed(self):
        """Remove completed and errored items."""
        self._items = [item for item in self._items if not item.is_complete]

    def reorder_by_paths(self, paths: list[str]) -> bool:
        """Apply a user-visible queue order before processing starts."""
        if self.is_processing or len(paths) != len(self._items):
            return False
        by_path = {item.filepath: item for item in self._items}
        if len(by_path) != len(self._items) or set(paths) != set(by_path):
            return False
        self._items = [by_path[path] for path in paths]
        return True

    def start(
        self,
        model_name: str,
        language: str = 'auto',
        translate: bool = False,
        n_threads: int = 4,
        enable_diarization: bool = False,
        num_speakers: Optional[int] = None,
        use_gpu: bool = True,
        asr_engine: Optional[str] = None,
    ):
        """Start processing the batch queue."""
        if self.is_processing:
            return

        if not self._items:
            return

        # Reset pending items
        for item in self._items:
            if item.status in (BatchStatus.ERROR, BatchStatus.CANCELLED):
                item.status = BatchStatus.PENDING
                item.progress = 0
                item.error = None

        # Create and start worker
        if self._transcriber is None:
            self._transcriber = Transcriber()
        self._worker = BatchWorker(
            items=self._items,
            model_name=model_name,
            language=language,
            translate=translate,
            n_threads=n_threads,
            enable_diarization=enable_diarization,
            num_speakers=num_speakers,
            use_gpu=use_gpu,
            transcriber=self._transcriber,
            asr_engine=asr_engine,
        )

        # Connect signals
        self._worker.item_started.connect(self._on_worker_started)
        self._worker.item_progress.connect(self._on_worker_progress)
        self._worker.item_finished.connect(self._on_worker_finished)
        self._worker.item_error.connect(self._on_worker_error)
        self._worker.batch_finished.connect(self._on_batch_finished)

        self._registry.register(self._worker, name="batch")
        self._worker.start()

    # These run on this object's (GUI) thread, where the list is edited, so
    # the row they look up is still right when the listeners use it. A signal
    # about an item that is no longer listed is dropped.

    def _row(self, item: BatchItem) -> Optional[int]:
        return next((row for row, i in enumerate(self._items) if i is item), None)

    def _on_worker_started(self, item: BatchItem) -> None:
        row = self._row(item)
        if row is not None:
            self.item_started.emit(row)

    def _on_worker_progress(self, item: BatchItem, percentage: int, message: str) -> None:
        row = self._row(item)
        if row is not None:
            self.item_progress.emit(row, percentage, message)

    def _on_worker_finished(self, item: BatchItem, result: object) -> None:
        row = self._row(item)
        if row is not None:
            self.item_finished.emit(row, result)

    def _on_worker_error(self, item: BatchItem, error: str) -> None:
        row = self._row(item)
        if row is not None:
            self.item_error.emit(row, error)

    def cancel(self):
        """Cancel the current batch processing without waiting:
        ``batch_finished`` follows once the batch thread has stopped."""
        if self._worker and self._worker.isRunning():
            self._worker.cancel()

    def shutdown(self, timeout_ms: int = 5000) -> None:
        """Cancel and wait a bounded time for the batch thread and its
        transcription child (MainWindow.closeEvent via BatchPanel)."""
        self.cancel()
        unfinished = self._registry.shutdown_all(timeout_ms=timeout_ms)
        if unfinished:
            logger.error("Batch still running at shutdown: %s", unfinished)
        self._worker = None
        if self._transcriber is not None:
            self._transcriber.shutdown()

    def _on_batch_finished(self):
        """Handle batch completion."""
        worker, self._worker = self._worker, None
        if worker is not None:
            # batch_finished is emitted from run(); the thread is still
            # winding down, so the registry keeps it until it has finished.
            self._registry.retire(worker)
        self.batch_finished.emit()

    def get_results(self) -> List[TranscriptionResult]:
        """Get all successful transcription results."""
        return [item.result for item in self._items
                if item.status == BatchStatus.COMPLETE and item.result]

    def export_all(
        self,
        output_dir: str,
        format_key: str = 'txt'
    ) -> List['ExportOutcome']:
        """
        Export all completed transcriptions to a directory.

        Args:
            output_dir: Directory to save files
            format_key: Export format ('txt', 'srt', 'vtt', 'json')

        Returns:
            List of :class:`ExportOutcome` — one per completed item.  Check
            ``outcome.success`` to detect per-item I/O failures; previously
            these were silently dropped.
        """
        from exporters import export_result

        os.makedirs(output_dir, exist_ok=True)
        outcomes: List[ExportOutcome] = []

        for item in self._items:
            if item.status != BatchStatus.COMPLETE or not item.result:
                continue

            # Generate output filename
            ext = 'txt' if format_key in ('txt', 'txt_ts') else format_key
            base_name = free_stem(output_dir, os.path.splitext(item.filename)[0], (ext,))
            output_path = os.path.join(output_dir, f"{base_name}.{ext}")

            try:
                export_result(item.result, output_path, format_key)
                outcomes.append(ExportOutcome(path=output_path, success=True))
            except Exception as exc:
                outcomes.append(
                    ExportOutcome(path=output_path, success=False, error=str(exc))
                )

        return outcomes


# ============================================================================
# CLI FOR TESTING
# ============================================================================

if __name__ == "__main__":
    import sys
    from PyQt6.QtWidgets import QApplication

    app = QApplication(sys.argv)

    processor = BatchProcessor()
    print("Batch processor created")
    print(f"Items: {processor.count}")
    print(f"Processing: {processor.is_processing}")

    # Test adding files
    test_files = [
        "/path/to/file1.mp4",
        "/path/to/file2.wav",
    ]

    for f in test_files:
        result = processor.add_file(f)
        print(f"Added {f}: {result}")

    print(f"\nTotal items: {processor.count}")
    print(f"Pending: {processor.pending_count}")
