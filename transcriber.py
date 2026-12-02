"""
Whispered - Transcription Backend
Wrapper for pywhispercpp to handle transcription tasks
"""

import os
import math
import re
import sys
from subprocess import SubprocessError
import time
import wave
from typing import Any, Callable, Optional
from PyQt6.QtCore import QObject, Qt, pyqtSignal


from utils import get_cached_gpu
from core import asr_engines
from core.asr_engines import (
    ASR_ENGINE_WHISPER,
    BACKEND_GIGAAM_V4,
    BACKEND_WHISPER_CPP,
    CUT_FALLBACK_WHISPER_CPP_MESSAGE,
    GIGAAM_FALLBACK_LANG_MESSAGE,
    GIGAAM_FALLBACK_UNAVAILABLE_MESSAGE,
    GIGAAM_V4_LANGUAGES,
    REPETITION_RETRY_TEMPERATURE as _REPETITION_RETRY_TEMPERATURE,
    clamp_timestamp as _clamp_timestamp,  # noqa: F401 (re-exported)
    group_words_into_segments as _group_words_into_segments,  # noqa: F401 (re-exported)
    raw_whisper_cpp_to_segments as _raw_to_segments,  # noqa: F401 (re-exported)
    retry_decode_params_whisper_cpp as _retry_decode_params,  # noqa: F401 (re-exported)
    shift_segments,
    vad_params_whisper_cpp as _vad_params,  # noqa: F401 (re-exported)
)
from core.base_worker import BaseWorker
from core.logger import get_logger
from core.long_pause import (
    DEFAULT_MIN_PAUSE_SECONDS,
    detect_long_pauses_wav,
    read_wav_slice_float32,
    speech_chunks_from_pauses,
)
from core.worker_registry import WorkerRegistry
from domain.hallucination import is_credit_line
from domain.repetition_guard import guard_repetitions
from domain.transcription import Segment, TranscriptionResult, Word, merge_confidence  # noqa: F401 (re-exported)

logger = get_logger(__name__)


# Re-exported: the transcription child and tests import them from here.
from core.audio_convert import (  # noqa: E402,F401
    FFmpegUnavailableError,
    MediaConversionError,
    convert_to_wav as _convert_to_wav,
    probe_media_duration,
    wav_duration_seconds,
)


# Formats that need FFmpeg conversion
FORMATS_NEEDING_CONVERSION = {'.m4a', '.aac', '.wma', '.opus', '.ogg', '.flac',
                               '.mp4', '.mkv', '.avi', '.mov', '.webm', '.wmv', '.flv', '.m4v'}


def _needs_wav_conversion(path: str) -> bool:
    """True unless ``path`` is already a 16 kHz 16-bit mono WAV.

    Long-pause detection and chunk slicing read only that format; anything
    else (MP3 included, which pywhispercpp could decode itself) goes through
    FFmpeg first, or the pause guard silently does nothing.
    """
    if os.path.splitext(path)[1].lower() != ".wav":
        return True
    try:
        with wave.open(path, "rb") as w:
            return not (w.getframerate() == 16000 and w.getsampwidth() == 2 and w.getnchannels() == 1)
    except (OSError, EOFError, wave.Error):
        return True


import multiprocessing as mp
import queue

# Word-grouping thresholds for video mode phrase segmentation
_PHRASE_PAUSE_GAP = 0.6    # seconds of silence that forces a new phrase
_PHRASE_MAX_WORDS = 14     # max words before forcing a new phrase

# Offline whisper.cpp can emit very short fragments on long, continuous
# recordings.  Keep live ASR untouched, but make saved batch transcripts and
# subtitles sentence-like without creating cues that are too long to edit.
_BATCH_MERGE_MAX_GAP = 0.8
_BATCH_MERGE_MAX_DURATION = 15.0
_BATCH_MERGE_MAX_WORDS = 35
_SENTENCE_END_RE = re.compile(r"[.!?…][\"'”’»)]*$")


# Sent as progress when auto-detection fails and English is used instead.
LANGUAGE_FALLBACK_MESSAGE = "Language detection failed, using English"
LANGUAGE_UNCERTAIN_MESSAGE = "The automatic language choice is uncertain"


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


def _coalesce_batch_segments(segments: list[Segment]) -> list[Segment]:
    """Merge adjacent offline fragments into readable sentence-level cues.

    Boundaries are preserved at sentence punctuation, meaningful pauses,
    overlaps and speaker changes.  Start/end timestamps come from the first
    and last fragment, word timing objects are retained, and joining text uses
    the same whitespace semantics as ``TranscriptionResult.full_text``.
    Live transcription intentionally does not call this helper.
    """
    if len(segments) < 2:
        return list(segments)

    result: list[Segment] = []
    group: list[Segment] = []

    def flush() -> None:
        if not group:
            return
        text = " ".join(item.text.strip() for item in group if item.text.strip())
        if not text:
            return
        result.append(Segment(
            start=group[0].start,
            end=group[-1].end,
            text=text,
            speaker=group[0].speaker,
            words=[word for item in group for word in item.words],
            confidence=merge_confidence(group),
        ))
        group.clear()

    for segment in segments:
        if not group:
            group.append(segment)
            continue

        previous = group[-1]
        gap = segment.start - previous.end
        group_duration = segment.end - group[0].start
        group_words = sum(len(item.text.split()) for item in group)
        next_words = len(segment.text.split())
        sentence_complete = bool(_SENTENCE_END_RE.search(previous.text.strip()))
        same_speaker = previous.speaker == segment.speaker
        can_merge = (
            same_speaker
            and not sentence_complete
            and -0.05 <= gap <= _BATCH_MERGE_MAX_GAP
            and group_duration <= _BATCH_MERGE_MAX_DURATION
            and group_words + next_words <= _BATCH_MERGE_MAX_WORDS
        )
        if not can_merge:
            flush()
        group.append(segment)

    flush()
    return result


def _build_initial_prompt(vocabulary: list[str]) -> Optional[str]:
    """Build an initial-prompt string from a vocabulary list.

    Whisper uses the prompt as prior context (~200 tokens max).
    Terms are joined by comma-space; long lists are truncated.
    """
    if not vocabulary:
        return None
    # Roughly 4 chars/token; 200 tokens ≈ 800 chars
    joined = ", ".join(t.strip() for t in vocabulary if t.strip())
    if len(joined) > 800:
        logger.warning("Custom vocabulary truncated to ~200 tokens for whisper prompt")
        joined = joined[:800].rsplit(",", 1)[0]
    return joined or None


def _detect_language_in_windows(model: Any, path: str) -> Optional[tuple[str, float, bool]]:
    """Vote across bounded, non-quiet windows of normalized PCM."""
    return asr_engines._vote_language_windows(
        path, lambda pcm: model.auto_detect_language(pcm)[0]
    )


def _run_transcription_process(
    filepath: str,
    model_name: str,
    language: str,
    translate: bool,
    n_threads: int,
    enable_diarization: bool,
    num_speakers: Optional[int],
    q: mp.Queue,
    initial_prompt: Optional[str] = None,
    word_timestamps: bool = False,
    use_gpu: bool = True,
    batch_vad: bool = False,
    language_windows: bool = False,
    min_pause_seconds: float = DEFAULT_MIN_PAUSE_SECONDS,
    asr_engine: str = ASR_ENGINE_WHISPER,
):
    """Run transcription in a separate process to allow hard cancellation."""
    temp_wav_path = None
    stage_seconds: dict[str, float] = {}
    try:
        # Check if file exists
        if not os.path.isfile(filepath):
            q.put(('error', "transcribe_error_not_found", {"path": filepath}))
            return

        # Check if we need to convert the file
        file_ext = os.path.splitext(filepath)[1].lower()
        audio_path = filepath

        if _needs_wav_conversion(filepath):
            q.put(('progress', 5, "Converting audio format..."))
            started = time.monotonic()
            try:
                temp_wav_path = _convert_to_wav(filepath)
                audio_path = temp_wav_path
            except FFmpegUnavailableError:
                from core.external_tools import ffmpeg_install_hint
                hint = ffmpeg_install_hint()
                q.put(('error', "transcribe_error_no_ffmpeg", {"ext": file_ext, "hint": hint}))
                return
            except MediaConversionError as exc:
                q.put(('error', "transcribe_error_convert", {"ext": file_ext, "error": str(exc)}))
                return
            stage_seconds["conversion"] = time.monotonic() - started

        q.put(('progress', 10, "Loading model (downloading if needed)..."))

        from utils import get_models_dir
        models_dir = get_models_dir()

        requested_backend, notices = asr_engines.select_backend(
            asr_engine,
            language=language,
            translate=translate,
            word_timestamps=word_timestamps,
        )
        for notice in notices:
            logger.info("ASR engine fallback: %s", notice)
            q.put(('progress', 10, notice))

        def _load_backend(target_backend: str) -> Optional[asr_engines.ASREngine]:
            load_started = time.monotonic()
            current = target_backend

            if current == BACKEND_GIGAAM_V4:
                try:
                    eng = asr_engines.create_gigaam_v4_engine(
                        models_dir=models_dir,
                        n_threads=n_threads,
                        fallback_whisper_model=model_name,
                        use_gpu=use_gpu,
                    )
                    stage_seconds["model_load"] = stage_seconds.get("model_load", 0.0) + (
                        time.monotonic() - load_started
                    )
                    logger.info("Loaded ASR engine: %s (model=%s)", eng.name, eng.model_id)
                    return eng
                except Exception as exc:
                    logger.warning("GigaAM v4 failed to load, falling back to Whisper: %s", exc)
                    q.put(('progress', 10, GIGAAM_FALLBACK_UNAVAILABLE_MESSAGE))

            try:
                eng = asr_engines.create_whisper_cpp_engine(
                    model_name=model_name,
                    models_dir=models_dir,
                    n_threads=n_threads,
                    use_gpu=use_gpu,
                    batch_vad=batch_vad,
                )
                stage_seconds["model_load"] = stage_seconds.get("model_load", 0.0) + (
                    time.monotonic() - load_started
                )
                logger.info("Loaded ASR engine: %s (model=%s)", eng.name, eng.model_id)
                return eng
            except MemoryError:
                q.put(('error', "transcribe_error_memory", {"model": model_name}))
                return None
            except Exception as exc:
                q.put(('error', "transcribe_error_model", {"model": model_name, "error": str(exc)}))
                return None

        engine = _load_backend(requested_backend)
        if engine is None:
            return

        q.put(('progress', 15, "Preparing transcription..."))

        # Resolve language once per file.
        if language != 'auto':
            resolved_language = language
        else:
            # After "Preparing" (15 %): the bar must not step back.
            q.put(('progress', 16, "Detecting language..."))
            started = time.monotonic()
            try:
                detected_lang, confidence, uncertain = engine.detect_language(
                    audio_path, language_windows=language_windows
                )
                if uncertain:
                    q.put(('progress', 16, LANGUAGE_UNCERTAIN_MESSAGE))
                logger.info("Auto-detected language: %s (p=%.3f)", detected_lang, confidence)
                resolved_language = detected_lang
            except Exception as e:
                logger.warning("Language auto-detection failed, falling back to English: %s", e)
                resolved_language = 'en'
                # Said out loud: a Russian recording decoded as English is
                # garbage (audit 2026-11-04 W13); MainWindow warns at the end.
                q.put(('progress', 16, LANGUAGE_FALLBACK_MESSAGE))
            stage_seconds["language_detection"] = time.monotonic() - started

            if engine.name == BACKEND_GIGAAM_V4 and resolved_language.lower() not in GIGAAM_V4_LANGUAGES:
                logger.info(
                    "Auto-detected language %r is not supported by GigaAM v4; falling back to Whisper",
                    resolved_language,
                )
                q.put(('progress', 16, GIGAAM_FALLBACK_LANG_MESSAGE))
                engine = _load_backend(BACKEND_WHISPER_CPP)
                if engine is None:
                    return

        if initial_prompt:
            # Custom vocabulary can contain names and other private context;
            # record only diagnostic size, never its contents.
            logger.info("Using initial prompt (%d chars)", len(initial_prompt))

        # Converted PCM preserves the full audio timeline, including trailing silence.
        try:
            duration = wav_duration_seconds(audio_path)
        except (OSError, EOFError, wave.Error, ZeroDivisionError):
            try:
                duration = probe_media_duration(audio_path)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, SubprocessError):
                duration = 0.0
        if not math.isfinite(duration) or duration <= 0.0:
            duration = 0.0

        # Speaker detection takes roughly half as long again as
        # whisper itself — leave it room on the bar.
        span = 45 if enable_diarization else 70
        max_pct = 20
        max_shown_sec = 0

        def emit_decode_progress(current_time: float) -> None:
            nonlocal max_pct, max_shown_sec
            if duration <= 1.0:
                return
            clamped_time = max(0.0, min(current_time, duration))
            pct = min(20 + span, int(20 + span * (clamped_time / duration)))
            if pct < max_pct:
                pct = max_pct
            else:
                max_pct = pct
            shown_sec = max(max_shown_sec, int(clamped_time))
            max_shown_sec = shown_sec
            q.put(('progress', pct, f"Transcribing... {shown_sec}s / {int(duration)}s"))

        # Detect long silence pauses on 16 kHz WAV for every engine so long
        # silence stretches are skipped uniformly before decoding.
        pauses = (
            detect_long_pauses_wav(audio_path, min_pause_sec=min_pause_seconds)
            if min_pause_seconds > 0.0
            else []
        )

        # Run transcription through the unified ASREngine contract.
        q.put(('progress', 20, "Transcribing audio..."))
        started = time.monotonic()

        def _decode_all(active_engine: asr_engines.ASREngine) -> list[list[Segment]]:
            groups: list[list[Segment]] = []
            if not pauses:
                audio_slice = read_wav_slice_float32(audio_path, 0.0, duration) if duration > 0.0 else None
                raw_segs = active_engine.transcribe_slice(
                    audio_slice if audio_slice is not None else [],
                    language=resolved_language,
                    translate=translate,
                    initial_prompt=initial_prompt,
                    word_timestamps=word_timestamps,
                    on_segment_end=emit_decode_progress,
                    audio_path=audio_path,
                )
                groups.append(shift_segments(raw_segs, offset_sec=0.0, duration=duration))
                return groups

            chunks = speech_chunks_from_pauses(duration, pauses)
            logger.info(
                "Detected %d long silence pause(s) (>= %.1fs); transcribing %d speech chunk(s)",
                len(pauses), min_pause_seconds, len(chunks),
            )
            for chunk_start, chunk_end in chunks:
                audio_slice = read_wav_slice_float32(audio_path, chunk_start, chunk_end)
                if audio_slice is None or audio_slice.size == 0:
                    continue

                def _chunk_progress(rel_end: float, offset: float = chunk_start) -> None:
                    emit_decode_progress(offset + rel_end)

                chunk_segs = active_engine.transcribe_slice(
                    audio_slice,
                    language=resolved_language,
                    translate=translate,
                    initial_prompt=initial_prompt,
                    word_timestamps=word_timestamps,
                    on_segment_end=_chunk_progress,
                )
                groups.append(
                    shift_segments(chunk_segs, offset_sec=chunk_start, duration=duration)
                )
                emit_decode_progress(chunk_end)
            return groups

        try:
            segment_groups = _decode_all(engine)
        except Exception as exc:
            if word_timestamps and engine.name != BACKEND_WHISPER_CPP:
                logger.warning(
                    "Word timestamps failed on %s (%s); falling back to whisper.cpp",
                    engine.name, exc,
                )
                q.put(('progress', 20, CUT_FALLBACK_WHISPER_CPP_MESSAGE))
                engine = _load_backend(BACKEND_WHISPER_CPP)
                if engine is None:
                    return
                segment_groups = _decode_all(engine)
            else:
                raise

        # Safety net against repetition loops anywhere in the recording:
        # runs per speech chunk (so retries never bridge skipped long pauses),
        # re-running any looping window through the SAME engine.
        active_engine = engine

        def _retry_loop_window(win_start: float, win_end: float) -> Optional[list[Segment]]:
            audio_slice = read_wav_slice_float32(audio_path, win_start, win_end)
            if audio_slice is None or audio_slice.size == 0:
                return None
            try:
                retry_segs = active_engine.transcribe_slice(
                    audio_slice,
                    language=resolved_language,
                    translate=translate,
                    initial_prompt=initial_prompt,
                    word_timestamps=word_timestamps,
                    retry_temperature=_REPETITION_RETRY_TEMPERATURE,
                )
            except Exception as exc:
                logger.warning("Repetition-guard retry failed: %s", exc)
                return None
            return shift_segments(retry_segs, offset_sec=win_start, duration=duration)

        segments = []
        total_windows_detected = 0
        total_windows_retried = 0
        total_removed_repeats = 0
        dropped_credits = 0

        def _drop_credits(group: list[Segment]) -> list[Segment]:
            # Subtitle credits ("Субтитры создавал …") are whisper's text for
            # music and noise, never speech — same rule as recording_pipeline.
            nonlocal dropped_credits
            kept = [seg for seg in group if not is_credit_line(seg.text.strip())]
            dropped_credits += len(group) - len(kept)
            return kept

        for group in segment_groups:
            cleaned_group, group_report = guard_repetitions(
                _drop_credits(group), retry_fn=_retry_loop_window
            )
            # A retry may bring credits back.
            segments.extend(_drop_credits(cleaned_group))
            total_windows_detected += group_report.windows_detected
            total_windows_retried += group_report.windows_retried
            total_removed_repeats += group_report.removed_repeats

        if dropped_credits:
            logger.info("Dropped %d subtitle-credit hallucination segment(s)", dropped_credits)
        if total_removed_repeats > 0:
            logger.info(
                "Repetition guard removed %d duplicate segment(s)/loop(s) across %d window(s) (retried %d)",
                total_removed_repeats,
                total_windows_detected,
                total_windows_retried,
            )

        stage_seconds["decode"] = time.monotonic() - started

        q.put(('progress', 65 if enable_diarization else 90, "Processing results..."))

        # Run diarization if enabled
        if enable_diarization:
            started = time.monotonic()
            q.put(('progress', 65, "Identifying speakers..."))
            try:
                from diarizer import Diarizer
                from domain.diarization import assign_speakers
                diarizer = Diarizer()
                if not diarizer.is_available():
                    logger.warning("Diarization skipped: sherpa-onnx is not installed")
                    q.put(('progress', 90, "Diarization not available, skipping..."))
                else:
                    if num_speakers is None:
                        from config import get_config
                        num_speakers = get_config().default_num_speakers
                    diarization = diarizer.diarize(
                        audio_path,
                        num_speakers=num_speakers,
                        on_progress=lambda p, m: q.put(('progress', 65 + int(p * 0.34), m))
                    )
                    # Before _coalesce_batch_segments below, which then
                    # never joins two speakers' sentences into one cue.
                    assign_speakers(segments, diarization)
                    q.put(('progress', 99, f"Found {diarization.num_speakers} speakers"))
            except Exception as e:
                # The transcript is still worth delivering without labels.
                logger.exception("Diarization failed")
                q.put(('progress', 99, f"Diarization error: {str(e)[:120]}"))
            finally:
                stage_seconds["diarization"] = time.monotonic() - started

        # Word-timestamp mode deliberately keeps its finer phrase grouping for
        # Cut.  The default offline path benefits from sentence-level cues.
        if not word_timestamps:
            segments = _coalesce_batch_segments(segments)

        if not segments:
            q.put(('error', "transcribe_error_no_speech", {}))
            return

        peak_rss = None
        if sys.platform in ("darwin", "linux"):
            import resource

            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            peak_rss = rss if sys.platform == "darwin" else rss * 1024

        # Create result
        result = TranscriptionResult(
            segments=segments,
            language=resolved_language,
            duration=duration or max(segment.end for segment in segments),
            source_duration=duration or None,
            stage_seconds=stage_seconds,
            peak_rss_bytes=peak_rss,
            vad_applied=bool(engine.vad_applied),
            removed_repeats=total_removed_repeats,
            engine=engine.name,
            model=engine.model_id,
        )

        q.put(('progress', 100, "Complete!"))
        q.put(('result', result))

    except Exception as e:
        error_msg = str(e)
        if 'CUDA' in error_msg or 'cuda' in error_msg:
            q.put(('error', "transcribe_error_cuda", {"error": error_msg}))
        else:
            q.put(('error', error_msg))
    finally:
        # Clean up temporary WAV file
        if temp_wav_path and os.path.exists(temp_wav_path):
            try:
                os.remove(temp_wav_path)
            except OSError:
                pass
        import gc
        gc.collect()
        # A process exit code alone cannot tell the parent whether a terminal
        # result was delivered.  This explicit sentinel closes that protocol.
        try:
            q.put(('terminal',))
        except (OSError, ValueError):
            # The parent already closed the queue (it cancelled us); there
            # is nobody left to tell.
            pass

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
        self._process = None

    def _on_error(self, msg: str) -> None:
        self.error.emit(msg)

    def _execute(self):
        """Run the transcription in a separate thread, spawning a child process."""
        import multiprocessing as mp
        ctx = mp.get_context('spawn')  # Use spawn so CUDA/Qt don't conflict
        q = ctx.Queue()

        self._process = ctx.Process(
            target=_run_transcription_process,
            args=(
                self.filepath,
                self.model_name,
                self.language,
                self.translate,
                self.n_threads,
                self.enable_diarization,
                self.num_speakers,
                q,
                self.initial_prompt,
                self.word_timestamps,
                self.use_gpu,
                self.batch_vad,
                self.language_windows,
                self.long_pause_min_seconds,
                self.asr_engine,
            )
        )
        self._process.start()

        try:
            while self._process.is_alive():
                if self.is_cancelled():
                    self.progress.emit(0, "Cancelling...")
                    q.close()
                    self._process.terminate()
                    self._process.join(timeout=5)
                    if self._process.is_alive():
                        logger.warning("Transcription process did not exit after termination; forcing stop")
                        self._process.kill()
                        self._process.join(timeout=3)
                    self.error.emit("Cancelled")
                    return

                try:
                    # Poll queue with timeout allowing us to check is_alive
                    msg = q.get(timeout=0.1)
                    if msg[0] == 'progress':
                        self.progress.emit(msg[1], msg[2])
                    elif msg[0] == 'result':
                        self.finished.emit(msg[1])
                        return
                    elif msg[0] == 'error':
                        self.error.emit(_error_text(msg))
                        return
                except queue.Empty:
                    continue

            # The multiprocessing feeder may publish the final message just
            # after ``is_alive`` flips to false.  Wait briefly for the
            # explicit terminal sentinel instead of using Queue.empty(),
            # which is documented as unreliable across processes.
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                try:
                    msg = q.get(timeout=max(0.01, deadline - time.monotonic()))
                    if msg[0] == 'progress':
                        self.progress.emit(msg[1], msg[2])
                    elif msg[0] == 'result':
                        self.finished.emit(msg[1])
                        return
                    elif msg[0] == 'error':
                        self.error.emit(_error_text(msg))
                        return
                    elif msg[0] == 'terminal':
                        break
                except queue.Empty:
                    break

            if not self.is_cancelled():
                self.error.emit(
                    "Transcription process exited without a result "
                    f"(exit code {self._process.exitcode})."
                )
            else:
                self.error.emit("Cancelled")

        finally:
            if self._process and self._process.is_alive():
                self._process.terminate()
                self._process.join(timeout=5)
                if self._process.is_alive():
                    logger.warning("Transcription process still alive after termination; forcing stop")
                    self._process.kill()
                    self._process.join(timeout=3)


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

        if not models_ready and not self.prepare_models(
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
