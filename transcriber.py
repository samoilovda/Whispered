"""Whispered's Qt adapter for batch transcription."""

from typing import Any, Callable, Optional

from PyQt6.QtCore import QObject, Qt, pyqtSignal

from core import asr_engines
from core.asr_engines import (
    ASR_ENGINE_COHERE,
    ASR_ENGINE_WHISPER,
    clamp_timestamp as _clamp_timestamp,  # noqa: F401 (re-exported)
    group_words_into_segments as _group_words_into_segments,  # noqa: F401 (re-exported)
    raw_whisper_cpp_to_segments as _raw_to_segments,  # noqa: F401 (re-exported)
    retry_decode_params_whisper_cpp as _retry_decode_params,  # noqa: F401 (re-exported)
    vad_params_whisper_cpp as _vad_params,  # noqa: F401 (re-exported)
)
from core.audio_convert import (  # noqa: F401 (re-exported)
    FFmpegUnavailableError,
    MediaConversionError,
    convert_to_wav as _convert_to_wav,
    probe_media_duration,
    wav_duration_seconds,
)
from core.base_worker import BaseWorker
from core.logger import get_logger
from core.long_pause import DEFAULT_MIN_PAUSE_SECONDS
from core.transcribe_pipeline import (
    LANGUAGE_FALLBACK_MESSAGE,  # noqa: F401 (re-exported)
    LANGUAGE_UNCERTAIN_MESSAGE,  # noqa: F401 (re-exported)
    TranscriptionFailed,
    _build_initial_prompt,  # noqa: F401 (re-exported)
    _coalesce_batch_segments,  # noqa: F401 (re-exported)
    _needs_wav_conversion,  # noqa: F401 (re-exported)
    _run_transcription_process,  # noqa: F401 (re-exported)
    run_transcription,
)
from core.worker_registry import WorkerRegistry
from domain.cancellation import OperationCancelled
from domain.transcription import Segment, TranscriptionResult, Word, merge_confidence  # noqa: F401 (re-exported)
from utils import get_cached_gpu

logger = get_logger(__name__)


# Formats that need FFmpeg conversion
FORMATS_NEEDING_CONVERSION = {'.m4a', '.aac', '.wma', '.opus', '.ogg', '.flac',
                               '.mp4', '.mkv', '.avi', '.mov', '.webm', '.wmv', '.flv', '.m4v'}


def _error_text(msg: tuple) -> str:
    """A child-process error in the UI language: ``('error', key, kwargs)``
    is translated here, in the app process (audit 2026-11-04 W13);
    ``('error', text)`` is an engine message shown as is."""
    if len(msg) >= 3:
        from core.i18n import tr
        return tr(msg[1], **msg[2])
    return str(msg[1])


def _confidence(value) -> Optional[float]:
    """pywhispercpp's segment probability as a confidence, or None when
    it wasn't computed (NaN) or is out of range."""
    try:
        conf = float(value)
    except (TypeError, ValueError):
        return None
    return conf if 0.0 <= conf <= 1.0 else None


def _detect_language_in_windows(model: Any, path: str) -> Optional[tuple[str, float, bool]]:
    """Vote across bounded, non-quiet windows of normalized PCM."""
    return asr_engines._vote_language_windows(
        path, lambda pcm: model.auto_detect_language(pcm)[0]
    )


class TranscriptionWorker(BaseWorker):
    """Worker thread for running transcription in background."""

    # Signals
    progress = pyqtSignal(int, str)  # (percentage, status message)
    finished = pyqtSignal(object)     # TranscriptionResult or None
    error = pyqtSignal(str)           # Error message

    def _disconnect_business_signals(self) -> None:
        """WorkerRegistry hook: ``finished`` here is a business signal that
        shadows ``QThread.finished``, which the registry's by-name sweep
        skips — disconnect all three explicitly."""
        for signal in (self.progress, self.finished, self.error):
            try:
                signal.disconnect()
            except (RuntimeError, TypeError):
                pass

    def __init__(
        self,
        filepath: str,
        model_name: str,
        language: str = 'auto',
        translate: bool = False,
        n_threads: int = 4,
        enable_diarization: bool = False,
        num_speakers: Optional[int] = None,
        initial_prompt: Optional[str] = None,
        word_timestamps: bool = False,
        use_gpu: bool = True,
        parent: Optional[QObject] = None,
        *,
        batch_vad: bool = False,
        language_windows: bool = False,
        long_pause_min_seconds: float = DEFAULT_MIN_PAUSE_SECONDS,
        asr_engine: str = ASR_ENGINE_WHISPER,
    ):
        super().__init__(parent)
        self.filepath = filepath
        self.model_name = model_name
        self.language = language
        self.translate = translate
        self.n_threads = n_threads
        self.enable_diarization = enable_diarization
        self.num_speakers = num_speakers
        self.initial_prompt = initial_prompt
        self.word_timestamps = word_timestamps
        self.use_gpu = use_gpu
        self.batch_vad = batch_vad
        self.language_windows = language_windows
        self.long_pause_min_seconds = long_pause_min_seconds
        self.asr_engine = asr_engine
        self._cohere_options: dict[str, str] | None = None

    def _on_error(self, msg: str) -> None:
        self.error.emit(msg)

    def _execute(self) -> None:
        """Run the shared spawn pipeline and forward its events to Qt."""
        try:
            cohere_options: dict[str, Any] = {}
            if self.asr_engine == ASR_ENGINE_COHERE:
                from config import get_config

                cfg = get_config()
                cohere_options = {
                    "cohere_variant": cfg.cohere_variant,
                    "cohere_transcript_mode": cfg.cohere_transcript_mode,
                    "cohere_model_dir": cfg.cohere_model_dir,
                    **(self._cohere_options or {}),
                }
            result = run_transcription(
                on_progress=self.progress.emit,
                is_cancelled=self.is_cancelled,
                filepath=self.filepath,
                model_name=self.model_name,
                language=self.language,
                translate=self.translate,
                n_threads=self.n_threads,
                enable_diarization=self.enable_diarization,
                num_speakers=self.num_speakers,
                initial_prompt=self.initial_prompt,
                word_timestamps=self.word_timestamps,
                use_gpu=self.use_gpu,
                batch_vad=self.batch_vad,
                language_windows=self.language_windows,
                min_pause_seconds=self.long_pause_min_seconds,
                asr_engine=self.asr_engine,
                **cohere_options,
            )
        except OperationCancelled:
            self.progress.emit(0, "Cancelling...")
            self.error.emit("Cancelled")
        except TranscriptionFailed as exc:
            self.error.emit(_error_text(exc.event))
        else:
            self.finished.emit(result)


class Transcriber:
    """High-level transcription manager."""

    def __init__(self):
        self.current_worker: Optional[TranscriptionWorker] = None
        # Retains a cancelled worker until its QThread really finishes (the
        # child process may need a few seconds to die) instead of blocking
        # the GUI thread in wait().
        self._registry = WorkerRegistry()
        cached_device = get_cached_gpu()
        self.gpu_type, self.gpu_name = cached_device or (
            "detecting", "Detecting hardware…"
        )

    def is_busy(self) -> bool:
        """Check if a transcription is in progress."""
        return self.current_worker is not None and self.current_worker.isRunning()

    def transcribe(
        self,
        filepath: str,
        model_name: str,
        language: str = 'auto',
        translate: bool = False,
        n_threads: int = 4,
        enable_diarization: bool = False,
        num_speakers: Optional[int] = None,
        initial_prompt: Optional[str] = None,
        word_timestamps: bool = False,
        use_gpu: bool = True,
        on_progress: Optional[Callable[[int, str], None]] = None,
        on_finished: Optional[Callable[[TranscriptionResult], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        models_ready: bool = False,
        direct_callbacks: bool = False,
        batch_vad: Optional[bool] = None,
        language_windows: Optional[bool] = None,
        long_pause_min_seconds: Optional[float] = None,
        asr_engine: Optional[str] = None,
        *,
        _cohere_options: dict[str, str] | None = None,
    ) -> Optional[TranscriptionWorker]:
        """
        Start a transcription job.

        Args:
            filepath: Path to the audio/video file
            model_name: Whisper model name (tiny, base, small, medium, large, turbo)
            language: Language code or 'auto' for auto-detection
            translate: If True, translate to English
            n_threads: Number of CPU threads to use
            enable_diarization: If True, identify speakers
            num_speakers: Number of speakers (None = auto-detect)
            word_timestamps: If True, request word-level timing (video mode)
            use_gpu: Load whisper.cpp with GPU acceleration when available
            on_progress: Callback for progress updates (percentage, message)
            on_finished: Callback when transcription completes
            on_error: Callback for errors
            direct_callbacks: Run the callbacks in the worker's thread. For a
                caller that blocks in a thread with no event loop
                (BatchWorker): an auto connection queues plain callables to
                the connecting thread, where they would never run.

        Returns:
            The worker thread for additional control
        """
        # Cancel any existing job
        self.cancel()

        if (
            batch_vad is None
            or language_windows is None
            or long_pause_min_seconds is None
            or asr_engine is None
        ):
            from config import get_config

            cfg = get_config()
            batch_vad = cfg.batch_vad_enabled if batch_vad is None else batch_vad
            language_windows = cfg.file_language_windows if language_windows is None else language_windows
            long_pause_min_seconds = (
                cfg.long_pause_min_seconds if long_pause_min_seconds is None else long_pause_min_seconds
            )
            asr_engine = cfg.asr_engine if asr_engine is None else asr_engine

        if not models_ready and asr_engine != ASR_ENGINE_COHERE and not self.prepare_models(
            model_name, enable_diarization, asr_engine=asr_engine
        ):
            if on_error:
                on_error("Model download was cancelled or failed.")
            return None

        # Create new worker
        worker = TranscriptionWorker(
            filepath=filepath,
            model_name=model_name,
            language=language,
            translate=translate,
            n_threads=n_threads,
            enable_diarization=enable_diarization,
            num_speakers=num_speakers,
            initial_prompt=initial_prompt,
            word_timestamps=word_timestamps,
            use_gpu=use_gpu,
            batch_vad=batch_vad,
            language_windows=language_windows,
            long_pause_min_seconds=long_pause_min_seconds,
            asr_engine=asr_engine,
        )
        worker._cohere_options = _cohere_options

        # Connect signals
        connection = (Qt.ConnectionType.DirectConnection,) if direct_callbacks else ()
        if on_progress:
            worker.progress.connect(on_progress, *connection)
        if on_finished:
            worker.finished.connect(on_finished, *connection)
        if on_error:
            worker.error.connect(on_error, *connection)

        self.current_worker = worker
        self._registry.register(worker, name="transcription")
        worker.start()

        return worker

    @staticmethod
    def prepare_models(
        model_name: str,
        enable_diarization: bool = False,
        *,
        asr_engine: str = ASR_ENGINE_WHISPER,
    ) -> bool:
        """Verify models from the GUI thread before worker startup.

        This method no longer imports ``ui.model_downloader`` directly.
        Callers on the GUI thread should open download dialogs themselves and
        then call this method, or provide an alternative progress mechanism.

        The default engine checks the GGML Whisper model (as Live needs);
        file/batch paths pass ``asr_engine`` explicitly.
        """
        del enable_diarization
        try:
            from utils import get_models_dir

            models_dir = get_models_dir()
            if asr_engine == ASR_ENGINE_COHERE:
                from config import get_config

                cfg = get_config()
                return asr_engines.has_local_model(
                    model_name, asr_engine=asr_engine, models_dir=models_dir,
                    cohere_variant=cfg.cohere_variant, cohere_model_dir=cfg.cohere_model_dir,
                )
            if asr_engines.has_local_model(
                model_name,
                asr_engine=asr_engine,
                models_dir=models_dir,
            ):
                return True
            logger.warning(
                "prepare_models: model files not found for engine=%s model=%s in %s",
                asr_engine,
                model_name,
                models_dir,
            )
            return False
        except Exception as exc:
            logger.warning("Model check failed: %s", exc)
            return False

    def cancel(self):
        """Cancel the current transcription job."""
        worker = self.current_worker
        if worker and worker.isRunning():
            worker.cancel()
            # Non-blocking: the registry keeps the worker alive until it
            # finishes and drops its late signals.
            self._registry.retire(worker)
        self.current_worker = None

    def shutdown(self) -> None:
        """Part of the Shutdownable protocol (ui/shutdownable.py). Cancels,
        then waits a bounded time for the child process to exit."""
        self.cancel()
        unfinished = self._registry.shutdown_all(timeout_ms=5000)
        if unfinished:
            logger.error("Transcription still running at shutdown: %s", unfinished)
