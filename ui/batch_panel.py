"""
Whispered UI - Batch Processing Panel
Widget for managing batch file queue
"""

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPushButton,
    QLabel, QListWidget, QListWidgetItem, QProgressBar,
    QFileDialog, QAbstractItemView, QComboBox
)
from typing import Callable, Optional

from PyQt6.QtCore import pyqtSignal

from batch_processor import BatchProcessor, BatchItem, BatchStatus
from domain.queue import QueueSnapshot
from ui.theme import set_role
from ui.toast import show_toast
from ui.transcription_progress import TRANSCRIPTION_WARNING_MESSAGES, localized_progress
from ui.empty_state import EmptyStateWidget
from core.i18n import tr
from ui.i18n_helpers import Retranslator
from core.book_batch_worker import BookBatchWorker
from core.worker_registry import WorkerRegistry


STATUS_ICONS = {
    BatchStatus.PENDING: "○",
    BatchStatus.PROCESSING: "●",
    BatchStatus.COMPLETE: "✓",
    BatchStatus.ERROR: "×",
    BatchStatus.CANCELLED: "!",
}


# ============================================================================
# BATCH ITEM WIDGET
# ============================================================================

class BatchItemWidget(QWidget):
    """Widget representing a single batch item."""

    remove_requested = pyqtSignal(int)
    retry_requested = pyqtSignal(int)

    def __init__(self, index: int, item: BatchItem, parent=None):
        super().__init__(parent)
        self.index = index
        self.item = item
        self._setup_ui()
        self.update_display()

    def _setup_ui(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(8)

        # Status icon
        self.status_label = QLabel()
        self.status_label.setFixedWidth(20)
        layout.addWidget(self.status_label)

        # Filename
        self.name_label = QLabel()
        self.name_label.setProperty("role", "muted")
        layout.addWidget(self.name_label, stretch=1)

        # Progress bar (only visible during processing)
        self.progress_bar = QProgressBar()
        self.progress_bar.setFixedWidth(80)
        self.progress_bar.setFixedHeight(8)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setVisible(False)
        layout.addWidget(self.progress_bar)

        # What the recipe's later steps are doing / why they stopped.
        self.stage_label = QLabel()
        self.stage_label.setProperty("role", "dim")
        layout.addWidget(self.stage_label)

        self.retry_btn = QPushButton(tr("run_retry"))
        self.retry_btn.setProperty("variant", "ghost")
        self.retry_btn.setVisible(False)
        self.retry_btn.clicked.connect(lambda: self.retry_requested.emit(self.index))
        layout.addWidget(self.retry_btn)

        # Remove button
        self.remove_btn = QPushButton("×")
        self.remove_btn.setFixedSize(20, 20)
        self.remove_btn.setProperty("variant", "danger")
        self.remove_btn.setAccessibleName(tr("batch_remove"))
        self.remove_btn.setToolTip(tr("batch_remove"))
        self.remove_btn.clicked.connect(lambda: self.remove_requested.emit(self.index))
        layout.addWidget(self.remove_btn)

    def update_display(self):
        """Update the display based on current item state."""
        # Status icon
        icon = STATUS_ICONS.get(self.item.status, "?")
        self.status_label.setText(icon)

        # Filename with color
        self.name_label.setText(self.item.filename)
        role = {
            BatchStatus.PENDING: "muted",
            BatchStatus.PROCESSING: "warning-text",
            BatchStatus.COMPLETE: "success-text",
            BatchStatus.ERROR: "danger-text",
            BatchStatus.CANCELLED: "warning-text",
        }.get(self.item.status, "muted")
        set_role(self.name_label, role)
        set_role(self.status_label, role)

        # The recipe's later steps (UX-14): text, never colour alone.
        if self.item.follow_up_error:
            self.stage_label.setText(tr("queue_follow_up_failed", error=self.item.follow_up_error))
            set_role(self.stage_label, "danger-text")
        elif self.item.awaiting_follow_up:
            self.stage_label.setText(tr("queue_follow_up_waiting"))
            set_role(self.stage_label, "dim")
        else:
            self.stage_label.setText(self.item.stage)
            set_role(self.stage_label, "dim")
        self.stage_label.setToolTip(self.item.follow_up_error)
        self.retry_btn.setVisible(
            self.item.status in (BatchStatus.ERROR, BatchStatus.CANCELLED)
            or bool(self.item.follow_up_error)
        )

        # Progress bar
        if self.item.status == BatchStatus.PROCESSING:
            self.progress_bar.setVisible(True)
            self.progress_bar.setValue(self.item.progress)
            self.remove_btn.setEnabled(False)
        else:
            self.progress_bar.setVisible(False)
            self.remove_btn.setEnabled(True)


# ============================================================================
# BATCH PANEL
# ============================================================================

class BatchPanel(QWidget):
    """Panel for batch file management."""

    # Signals
    start_requested = pyqtSignal()
    queue_changed = pyqtSignal(int)
    # The persistent queue (UX-14): the controller mirrors these to storage.
    order_changed = pyqtSignal(list)         # queue ids, in the new order
    item_removed = pyqtSignal(object)        # queue id (or None)
    queue_cleared = pyqtSignal(list)         # queue ids
    retry_item_requested = pyqtSignal(int)   # row index

    def __init__(self, parent=None):
        super().__init__(parent)
        self.processor = BatchProcessor()
        # Called when files are added: returns the QueueSnapshot to freeze
        # for them (None = no persistence, e.g. in tests/book jobs). Set by
        # MainWindow's QueueController.
        # Called with a recipe key, or None for the start screen's recipe.
        self.snapshot_provider: Optional[Callable[[Optional[str]], QueueSnapshot]] = None
        self._book_worker: BookBatchWorker | None = None
        self._book_items: list[BatchItem] = []
        self._registry = WorkerRegistry(parent=self)
        self._i18n = Retranslator()
        self._setup_ui()
        self._connect_signals()
        self._i18n.call(self._retranslate_batch)
        self._i18n.bind()
        # _refresh_list() is what sets file_list/empty_state visibility;
        # without an initial call both are visible at once on cold start.
        self._refresh_list()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        # Header
        header_layout = QHBoxLayout()

        header_label = self._i18n.text(QLabel(), "batch_summary_title")
        header_label.setProperty("role", "section-title")
        header_layout.addWidget(header_label)

        self.count_label = QLabel(tr("batch_summary", pending=0, complete=0, error=0))
        self.count_label.setProperty("role", "dim")
        header_layout.addWidget(self.count_label)

        self.job_kind_combo = QComboBox()
        self._i18n.combo_items(self.job_kind_combo, [
            ("queue_kind_transcribe", "transcribe"),
            ("queue_kind_book", "book"),
        ])
        header_layout.addWidget(self.job_kind_combo)

        header_layout.addStretch()

        # Add files button
        self.add_btn = self._i18n.text(QPushButton(), "batch_add_files", tooltip="batch_add_files")
        self.add_btn.clicked.connect(self._add_files)
        header_layout.addWidget(self.add_btn)

        layout.addLayout(header_layout)

        # File list
        self.file_list = QListWidget()
        self.file_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.file_list.model().rowsMoved.connect(self._sync_visual_order)
        layout.addWidget(self.file_list, stretch=1)

        self.empty_state = EmptyStateWidget(
            "layers",
            tr("batch_empty_title"),
            tr("batch_empty_hint"),
            tr("batch_add_files"),
        )
        self.empty_state.action_button.clicked.connect(self._add_files)
        layout.addWidget(self.empty_state, stretch=1)

        # Action buttons
        actions_layout = QHBoxLayout()
        actions_layout.setSpacing(4)

        self.start_btn = self._i18n.text(QPushButton(), "batch_start_all")
        self.start_btn.setProperty("variant", "primary")
        self.start_btn.clicked.connect(self._start_batch)
        self.start_btn.setEnabled(False)
        actions_layout.addWidget(self.start_btn)

        self.cancel_btn = self._i18n.text(QPushButton(), "btn_cancel")
        self.cancel_btn.setProperty("variant", "danger")
        self.cancel_btn.clicked.connect(self.cancel_processing)
        self.cancel_btn.setVisible(False)
        actions_layout.addWidget(self.cancel_btn)

        self.clear_btn = self._i18n.text(QPushButton(), "batch_clear")
        self.clear_btn.clicked.connect(self._clear_queue)
        self.clear_btn.setEnabled(False)
        actions_layout.addWidget(self.clear_btn)

        layout.addLayout(actions_layout)

    def _retranslate_batch(self) -> None:
        self.empty_state.set_texts(
            tr("batch_empty_title"), tr("batch_empty_hint"), tr("batch_add_files")
        )
        self._refresh_list()

    def _connect_signals(self):
        """Connect processor signals."""
        self.processor.item_started.connect(self._on_item_started)
        self.processor.item_progress.connect(self._on_item_progress)
        self.processor.item_finished.connect(self._on_item_finished)
        self.processor.item_error.connect(self._on_item_error)
        self.processor.batch_finished.connect(self._on_batch_finished)

    def _add_files(self):
        """Open file dialog to add files."""
        is_book = self.job_kind_combo.currentData() == "book"
        filepaths, _ = QFileDialog.getOpenFileNames(
            self,
            tr("batch_add_files_title"),
            "",
            tr("queue_book_file_filter") if is_book else tr("batch_file_filter")
        )

        self._add_paths(filepaths)
        self._refresh_list()

    def _add_paths(self, paths: "list[str]", recipe_key: Optional[str] = None) -> int:
        """Add *paths*, persisting each with a snapshot of the recipe and
        transcription settings chosen *now* (UX-14). A file already waiting
        in the stored queue is not added twice."""
        import os

        snapshot = (
            self.snapshot_provider(recipe_key)
            if self.snapshot_provider is not None
            and self.job_kind_combo.currentData() != "book" else None
        )
        queue_ids: dict = {}
        if snapshot is not None:
            from application import queue_store

            known = {item.filepath for item in self.processor.items}
            fresh = [p for p in paths if os.path.isfile(p) and p not in known]
            try:
                queue_ids = queue_store.enqueue(fresh, snapshot)
            except Exception as exc:  # noqa: BLE001 - queueing must still work in memory
                from core.logger import get_logger
                get_logger(__name__).warning("Could not persist the queue: %s", exc)
                snapshot = None
        added = 0
        for path in paths:
            if snapshot is not None and path not in queue_ids:
                continue  # already queued
            if self.processor.add_file(
                path, queue_id=queue_ids.get(path),
                transcription=snapshot.transcription if snapshot is not None else None,
            ):
                added += 1
        return added

    def restore_items(self, items: "list") -> int:
        """Show unfinished stored items again after a restart. Nothing is
        started — Start stays the user's decision."""
        import os

        restored = 0
        for stored in items:
            if stored.snapshot is None:
                continue
            exists = os.path.isfile(stored.source_path)
            has_record = stored.record_id is not None
            if not exists and not has_record:
                continue  # the controller marks it failed
            batch_item = BatchItem(
                filepath=stored.source_path, queue_id=stored.id,
                transcription=stored.snapshot.transcription,
            )
            if has_record:
                batch_item.status = BatchStatus.COMPLETE
                batch_item.progress = 100
                batch_item.awaiting_follow_up = True
            self.processor.append_item(batch_item)
            restored += 1
        self._refresh_list()
        return restored

    def add_files(self, filepaths: "list[str]", recipe_key: Optional[str] = None) -> int:
        """Add already-resolved paths to the queue — what a multi-file
        drop (B5a) or a watch folder (B5b) calls instead of opening the
        file dialog _add_files() does; both need the same refresh
        afterward. Returns the count actually added (skips duplicates
        already in the queue, same as _add_files())."""
        count = self._add_paths(filepaths, recipe_key)
        self._refresh_list()
        return count

    def _refresh_list(self):
        """Refresh the file list display."""
        self.file_list.clear()

        for i, item in enumerate(self.processor.items):
            widget = BatchItemWidget(i, item)
            widget.remove_requested.connect(self._remove_item)
            widget.retry_requested.connect(self.retry_item_requested.emit)

            list_item = QListWidgetItem(self.file_list)
            list_item.setSizeHint(widget.sizeHint())
            self.file_list.addItem(list_item)
            self.file_list.setItemWidget(list_item, widget)

        # Update counts and buttons
        count = self.processor.count
        complete = sum(item.status == BatchStatus.COMPLETE for item in self.processor.items)
        errors = sum(item.status == BatchStatus.ERROR for item in self.processor.items)
        pending = max(0, count - complete - errors)
        self.count_label.setText(
            tr("batch_summary", pending=pending, complete=complete, error=errors)
        )
        start_enabled = count > 0 and not self.processor.is_processing
        self.start_btn.setEnabled(start_enabled)
        if start_enabled:
            self.start_btn.setToolTip("")
        elif self.processor.is_processing:
            self.start_btn.setToolTip(tr("tooltip_batch_start_disabled_busy"))
        else:
            self.start_btn.setToolTip(tr("tooltip_batch_start_disabled_empty"))
        self.clear_btn.setEnabled(count > 0 and not self.processor.is_processing)
        self.file_list.setVisible(count > 0)
        self.empty_state.setVisible(count == 0)
        # The empty state already has its own "Add files" CTA — showing
        # the header's copy of the same action too, right above it, reads
        # as a redundant duplicate rather than a shortcut.
        self.add_btn.setVisible(count > 0)
        self.job_kind_combo.setEnabled(count == 0 and not self._is_processing())
        self.queue_changed.emit(count)

    def is_processing(self) -> bool:
        """The queue (or a book batch) is running."""
        return self._is_processing()

    def finish_batch(self) -> None:
        """Put the panel back in its idle state (a start was refused)."""
        self._on_batch_finished()

    def _is_processing(self) -> bool:
        return self.processor.is_processing or bool(
            self._book_worker and self._book_worker.isRunning()
        )

    def _sync_visual_order(self, *_args) -> None:
        """Keep BatchProcessor's execution order equal to drag-drop order."""
        paths: list[str] = []
        for row in range(self.file_list.count()):
            widget = self.file_list.itemWidget(self.file_list.item(row))
            if isinstance(widget, BatchItemWidget):
                paths.append(widget.item.filepath)
        if self.processor.reorder_by_paths(paths):
            self.order_changed.emit([i.queue_id for i in self.processor.items
                                     if i.queue_id is not None])
            self._refresh_list()
        self.cancel_btn.setVisible(self.processor.is_processing)

    def _remove_item(self, index: int):
        """Remove an item from the queue."""
        items = self.processor.items
        queue_id = items[index].queue_id if 0 <= index < len(items) else None
        if self.processor.remove_item(index):
            self.item_removed.emit(queue_id)
        self._refresh_list()

    def _clear_queue(self):
        """Clear all items from the queue."""
        ids = [i.queue_id for i in self.processor.items if i.queue_id is not None]
        self.processor.clear()
        self.queue_cleared.emit(ids)
        self._refresh_list()

    def _start_batch(self):
        """Emit signal to start batch processing."""
        self.start_btn.setEnabled(False)
        self.clear_btn.setEnabled(False)
        self.add_btn.setEnabled(False)
        self.cancel_btn.setVisible(True)
        if self.job_kind_combo.currentData() == "book":
            self._start_book_batch()
        else:
            self.start_requested.emit()

    def _start_book_batch(self) -> None:
        items = self.processor.items
        if not items:
            self._on_batch_finished()
            return
        # The worker reports positions in this list; the visible one may
        # change while it runs.
        self._book_items = items
        worker = BookBatchWorker([item.filepath for item in items], parent=self)
        worker.file_started.connect(self._on_book_started)
        worker.file_progress.connect(self._on_book_progress)
        worker.file_finished.connect(self._on_book_finished)
        worker.file_error.connect(self._on_book_error)
        worker.batch_finished.connect(self._on_book_batch_finished)
        self._book_worker = worker
        self._registry.register(worker, name="book_batch")
        worker.start()

    def _refresh_row(self, item: BatchItem) -> None:
        for row, listed in enumerate(self.processor.items):
            if listed is item:
                self._update_item_widget(row)
                return

    def _on_book_started(self, index: int, _total: int, _filename: str) -> None:
        item = self._book_items[index]
        item.status = BatchStatus.PROCESSING
        self._refresh_row(item)

    def _on_book_progress(self, index: int, percentage: int, message: str) -> None:
        item = self._book_items[index]
        item.progress = percentage
        item.message = message
        self._refresh_row(item)

    def _on_book_finished(self, index: int, result) -> None:
        item = self._book_items[index]
        item.status = BatchStatus.COMPLETE
        item.progress = 100
        item.result = result
        self._refresh_row(item)

    def _on_book_error(self, index: int, error: str) -> None:
        item = self._book_items[index]
        item.status = BatchStatus.ERROR
        item.error = error
        self._refresh_row(item)

    def _on_book_batch_finished(self, _completed: int, _total: int) -> None:
        self._book_worker = None
        self._on_batch_finished()

    def start_processing(
        self,
        model_name: str,
        language: str = 'auto',
        translate: bool = False,
        n_threads: int = 4,
        enable_diarization: bool = False,
        num_speakers: int | None = None,
        use_gpu: bool = True,
        asr_engine: str | None = None,
    ):
        """Start the batch processing with given settings."""
        self.processor.start(
            model_name=model_name,
            language=language,
            translate=translate,
            n_threads=n_threads,
            enable_diarization=enable_diarization,
            num_speakers=num_speakers,
            use_gpu=use_gpu,
            asr_engine=asr_engine,
        )

    def cancel_processing(self):
        """Cancel the current batch processing."""
        if self._book_worker and self._book_worker.isRunning():
            self._book_worker.cancel()
        else:
            self.processor.cancel()

    def shutdown(self) -> None:
        """Part of the Shutdownable protocol (ui/shutdownable.py) — called
        once from closeEvent."""
        if self._book_worker and self._book_worker.isRunning():
            self._book_worker.cancel()
        # Bounded: cancels the batch thread and its transcription child.
        self.processor.shutdown()
        if self._book_worker and self._book_worker.isRunning():
            if not self._book_worker.wait(3000):
                # Outliving the bounded wait must not mean abandoning it —
                # WorkerRegistry keeps it alive and deletes it once its
                # QThread actually finishes, instead of leaving
                # self._book_worker pointing at an unsupervised thread.
                self._registry.retire(self._book_worker)
            self._book_worker = None

    def _on_item_started(self, index: int):
        """Handle item started."""
        self._update_item_widget(index)

    def _on_item_progress(self, index: int, progress: int, message: str):
        """Handle item progress update."""
        if message in TRANSCRIPTION_WARNING_MESSAGES:
            show_toast(self, localized_progress(message), kind="warning")
        self._update_item_widget(index)

    def _on_item_finished(self, index: int, result):
        """Handle item completion."""
        self._update_item_widget(index)

    def _on_item_error(self, index: int, error: str):
        """Handle item error."""
        self._update_item_widget(index)

    def _on_batch_finished(self):
        """Handle batch completion."""
        self.start_btn.setEnabled(self.processor.count > 0)
        self.clear_btn.setEnabled(self.processor.count > 0)
        self.add_btn.setEnabled(True)
        self.cancel_btn.setVisible(False)
        self._book_worker = None
        self._refresh_list()

    def refresh_item(self, index: int) -> None:
        """Re-render one row (the controller changed its stage or error)."""
        self._update_item_widget(index)

    def _update_item_widget(self, index: int):
        """Update a specific item widget."""
        if index < 0 or index >= self.file_list.count():
            return

        list_item = self.file_list.item(index)
        widget = self.file_list.itemWidget(list_item)
        if isinstance(widget, BatchItemWidget):
            widget.item = self.processor.items[index]
            widget.update_display()

    def get_results(self):
        """Get all completed results."""
        return self.processor.get_results()

    def export_all(self, output_dir: str, format_key: str = 'txt'):
        """Export all completed transcriptions.

        Returns a list of :class:`~batch_processor.ExportOutcome` objects so
        callers can see which items failed and why.
        """
        return self.processor.export_all(output_dir, format_key)
