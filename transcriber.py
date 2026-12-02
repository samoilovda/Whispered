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


def _group_words_into_segments(words: list) -> list:
    """Group word-level items into phrase Segments.

    Called when word_timestamps=True: whisper emits one raw segment per word;
    this re-groups them into readable phrases using punctuation and pause heuristics.
    """
    if not words:
        return []

    segments = []
    phrase: list = []

    def _flush(phrase):
        if not phrase:
            return
        raw = ''.join(w.text for w in phrase)
        # collapse multiple spaces that whisper sometimes emits
        text = re.sub(r' {2,}', ' ', raw).strip()
        segments.append(Segment(
            start=phrase[0].start,
            end=phrase[-1].end,
            text=text,
            speaker=None,
            words=list(phrase),
        ))

    for i, word in enumerate(words):
        if phrase:
            prev = phrase[-1]
            pause = word.start - prev.end
            ends_sentence = prev.text.rstrip().endswith(('.', '?', '!', '…'))
            if ends_sentence or pause > _PHRASE_PAUSE_GAP or len(phrase) >= _PHRASE_MAX_WORDS:
                _flush(phrase)
                phrase = []
        phrase.append(word)

    _flush(phrase)
    return segments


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


def _vad_params(models_dir: str) -> dict[str, Any]:
    from core.model_manifest import MANIFEST, VAD_MODEL_KEY

    entry = MANIFEST[VAD_MODEL_KEY]
    path = os.path.join(models_dir, entry.filename)
    try:
        from pywhispercpp.constants import PARAMS_SCHEMA

        if {"vad", "vad_model_path"} <= PARAMS_SCHEMA.keys() and os.path.getsize(path) == entry.size_bytes:
            return {"vad": True, "vad_model_path": path}
    except (ImportError, OSError):
        pass
    logger.warning("File VAD unavailable: the Silero model or a compatible whisper binding is missing")
    return {}


def _detect_language_in_windows(model: Any, path: str) -> Optional[tuple[str, float, bool]]:
    """Vote across bounded, non-quiet windows of normalized PCM."""
    import numpy as np

    votes: dict[str, list[float]] = {}
    try:
        with wave.open(path, "rb") as wav:
            if (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) != (16000, 2, 1):
                return None
            window = 5 * wav.getframerate()
            total = wav.getnframes()
            if total < 2 * window:
                return None
            remaining = total - window
            offsets = (0, remaining // 2, remaining) if total >= 3 * window else (0, remaining)
            for offset in offsets:
                wav.setpos(offset)
                pcm = np.frombuffer(wav.readframes(window), dtype="<i2").astype(np.float32) / 32768
                if len(pcm) < 16000 or float(pcm.std()) < 0.003:
                    continue
                try:
                    (language, probability), _ = model.auto_detect_language(pcm)
                except (RuntimeError, ValueError, TypeError, IndexError):
                    continue
                confidence = float(probability)
                if language and math.isfinite(confidence):
                    votes.setdefault(language, []).append(confidence)
    except (OSError, EOFError, wave.Error):
        return None
    if not votes:
        return None
    best = max(votes, key=lambda lang: (len(votes[lang]), sum(votes[lang])))
    confidence = sum(votes[best]) / len(votes[best])
    return best, confidence, len(votes) > 1 or confidence < 0.65


# Temperature used for the single fallback retry of a detected repetition loop.
# Verified against pywhispercpp.constants.PARAMS_SCHEMA ("temperature", "temperature_inc").
_REPETITION_RETRY_TEMPERATURE = 0.4


def _clamp_timestamp(value: float, duration: float) -> float:
    """Clamp a shifted segment/word timestamp inside [0, duration] when known."""
    value = max(0.0, value)
    return min(value, duration) if duration > 0.0 else value


def _raw_to_segments(
    segments_raw: list[Any],
    *,
    word_timestamps: bool,
    offset_sec: float = 0.0,
    duration: float = 0.0,
) -> list[Segment]:
    """Convert raw pywhispercpp segments into domain ``Segment`` objects shifted by ``offset_sec``."""
    if word_timestamps:
        words: list[Word] = []
        for s in segments_raw:
            start = _clamp_timestamp(offset_sec + s.t0 / 100.0, duration)
            end = max(start, _clamp_timestamp(offset_sec + s.t1 / 100.0, duration))
            words.append(Word(start=start, end=end, text=s.text))
        return _group_words_into_segments(words)

    segments: list[Segment] = []
    for seg in segments_raw:
        start = _clamp_timestamp(offset_sec + seg.t0 / 100.0, duration)
        end = max(start, _clamp_timestamp(offset_sec + seg.t1 / 100.0, duration))
        segments.append(Segment(
            start=start,
            end=end,
            text=seg.text,
            speaker=None,
            confidence=_confidence(getattr(seg, "probability", None)),
        ))
    return segments


def _retry_decode_params(base_params: dict[str, Any]) -> dict[str, Any]:
    """Build retry decode kwargs with temperature > 0 verified against PARAMS_SCHEMA."""
    retry_params = dict(base_params)
    try:
        from pywhispercpp.constants import PARAMS_SCHEMA
        schema_keys = set(PARAMS_SCHEMA.keys())
    except ImportError:
        schema_keys = set()
    if not schema_keys or "temperature" in schema_keys:
        retry_params["temperature"] = _REPETITION_RETRY_TEMPERATURE
    if "temperature_inc" in schema_keys:
        retry_params.setdefault("temperature_inc", 0.2)
    return retry_params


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

        # Load the model (will download if not present)
        from utils import get_models_dir
        models_dir = get_models_dir()
        try:
            from pywhispercpp.model import Model
            started = time.monotonic()
            model = Model(
                model_name,
                models_dir=models_dir,
                context_params={"use_gpu": use_gpu},
            )
            stage_seconds["model_load"] = time.monotonic() - started
        except MemoryError:
            q.put(('error', "transcribe_error_memory", {"model": model_name}))
            return
        except Exception as e:
            q.put(('error', "transcribe_error_model", {"model": model_name, "error": str(e)}))
            return

        q.put(('progress', 15, "Preparing transcription..."))

        # Use thread count from settings. Heterogeneous by design — this is
        # the pywhispercpp kwargs bag (ints, strs, bools, floats).
        params: dict[str, Any] = {
            'n_threads': n_threads,
        }
        if batch_vad and not word_timestamps:
            params.update(_vad_params(models_dir))

        # Resolve language before transcribing. pywhispercpp defaults to an
        # empty language ('' — not real auto-detection) when the parameter is
        # omitted, which makes whisper.cpp decode non-English speech as if it
        # were English and fall into severe repetition-loop hallucinations.
        # detect_language=True alone only runs detection and returns no
        # segments, so auto mode needs an explicit detect-then-transcribe.
        if language != 'auto':
            params['language'] = language
        else:
            # After "Preparing" (15 %): the bar must not step back.
            q.put(('progress', 16, "Detecting language..."))
            started = time.monotonic()
            try:
                detected = _detect_language_in_windows(model, audio_path) if language_windows else None
                if detected is None:
                    (detected_lang, probability), _ = model.auto_detect_language(audio_path)
                    confidence = float(probability)
                else:
                    detected_lang, confidence, uncertain = detected
                    if uncertain:
                        q.put(('progress', 16, LANGUAGE_UNCERTAIN_MESSAGE))
                logger.info("Auto-detected language: %s (p=%.3f)", detected_lang, confidence)
                params['language'] = detected_lang
            except Exception as e:
                logger.warning("Language auto-detection failed, falling back to English: %s", e)
                params['language'] = 'en'
                # Said out loud: a Russian recording decoded as English is
                # garbage (audit 2026-11-04 W13); MainWindow warns at the end.
                q.put(('progress', 16, LANGUAGE_FALLBACK_MESSAGE))
            stage_seconds["language_detection"] = time.monotonic() - started

        # Enable translation if requested
        if translate:
            params['translate'] = True

        # Custom vocabulary / initial prompt
        if initial_prompt:
            params['initial_prompt'] = initial_prompt
            # Custom vocabulary can contain names and other private context;
            # record only diagnostic size, never its contents.
            logger.info("Using initial prompt (%d chars)", len(initial_prompt))

        # Tweaks for improving transcription quality
        params['no_context'] = True  # Equivalent to condition_on_previous_text=False
        params['no_speech_thold'] = 0.6 # no_speech_threshold

        # Video mode: request word-level timing (one raw segment per word)
        if word_timestamps:
            params['token_timestamps'] = True
            params['split_on_word'] = True
            params['max_len'] = 1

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

        # Detect long silence pauses on 16 kHz WAV so whisper.cpp never decodes
        # minutes-long silence stretches that trigger post-pause loops.
        pauses = (
            detect_long_pauses_wav(audio_path, min_pause_sec=min_pause_seconds)
            if min_pause_seconds > 0.0
            else []
        )

        # Run transcription
        q.put(('progress', 20, "Transcribing audio..."))
        # extract_probability adds whisper.cpp's per-segment confidence
        # (R6); measured: same text, no measurable slowdown.
        started = time.monotonic()
        segment_groups: list[list[Segment]] = []
        if not pauses:
            def segment_cb(seg: Any) -> None:
                emit_decode_progress(seg.t1 / 100.0)

            segments_raw = model.transcribe(
                audio_path, new_segment_callback=segment_cb, extract_probability=True, **params,
            )
            segment_groups.append(
                _raw_to_segments(
                    segments_raw, word_timestamps=word_timestamps, offset_sec=0.0, duration=duration,
                )
            )
        else:
            chunks = speech_chunks_from_pauses(duration, pauses)
            logger.info(
                "Detected %d long silence pause(s) (>= %.1fs); transcribing %d speech chunk(s)",
                len(pauses), min_pause_seconds, len(chunks),
            )
            for chunk_start, chunk_end in chunks:
                audio_slice = read_wav_slice_float32(audio_path, chunk_start, chunk_end)
                if audio_slice is None or audio_slice.size == 0:
                    continue

                def chunk_cb(seg: Any, offset: float = chunk_start) -> None:
                    emit_decode_progress(offset + seg.t1 / 100.0)

                chunk_raw = model.transcribe(
                    audio_slice, new_segment_callback=chunk_cb, extract_probability=True, **params,
                )
                segment_groups.append(
                    _raw_to_segments(
                        chunk_raw,
                        word_timestamps=word_timestamps,
                        offset_sec=chunk_start,
                        duration=duration,
                    )
                )
                emit_decode_progress(chunk_end)

        # Safety net against repetition loops anywhere in the recording:
        # runs per speech chunk (so retries never bridge skipped long pauses),
        # after all normal decoding finishes (so pywhispercpp's sticky params
        # cannot leak retry temperature into later chunks).
        retry_params = _retry_decode_params(params)

        def _retry_loop_window(win_start: float, win_end: float) -> Optional[list[Segment]]:
            audio_slice = read_wav_slice_float32(audio_path, win_start, win_end)
            if audio_slice is None or audio_slice.size == 0:
                return None
            try:
                retry_raw = model.transcribe(
                    audio_slice, extract_probability=True, **retry_params,
                )
            except Exception as exc:
                logger.warning("Repetition-guard retry failed: %s", exc)
                return None
            return _raw_to_segments(
                retry_raw,
                word_timestamps=word_timestamps,
                offset_sec=win_start,
                duration=duration,
            )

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
            language=params['language'],
            duration=duration or max(segment.end for segment in segments),
            source_duration=duration or None,
            stage_seconds=stage_seconds,
            peak_rss_bytes=peak_rss,
            vad_applied=bool(params.get("vad")),
            removed_repeats=total_removed_repeats,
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

        if not models_ready and not self.prepare_models(model_name, enable_diarization):
            if on_error:
                on_error("Model download was cancelled or failed.")
            return None

        if batch_vad is None or language_windows is None or long_pause_min_seconds is None:
            from config import get_config

            cfg = get_config()
            batch_vad = cfg.batch_vad_enabled if batch_vad is None else batch_vad
            language_windows = cfg.file_language_windows if language_windows is None else language_windows
            long_pause_min_seconds = (
                cfg.long_pause_min_seconds if long_pause_min_seconds is None else long_pause_min_seconds
            )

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
    def prepare_models(model_name: str, enable_diarization: bool = False) -> bool:
        """Verify/download models from the GUI thread before worker startup.

        This method no longer imports ``ui.model_downloader`` directly.
        Callers on the GUI thread should open download dialogs themselves and
        then call this method, or provide an alternative progress mechanism.

        The bare minimum check: if the model file is present (any size > 0)
        we consider it ready and let the native parser validate it on load.
        No size/sha256 check here (hashing a 1.6 GB model on every run is
        too slow): the downloader verifies a model once, when it fetches it
        through ``core.model_repository``.
        """
        try:
            from utils import get_models_dir
            import os
            model_file = os.path.join(get_models_dir(), f"ggml-{model_name}.bin")
            if not os.path.exists(model_file) or os.path.getsize(model_file) == 0:
                logger.warning(
                    "prepare_models: model file not found or empty: %s",
                    model_file,
                )
                return False
            # Diarization models are not checked here: diarizer.py
            # downloads them (46 MB, sha256-pinned) on first use.
            return True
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
