"""Qt-free batch transcription, shared by the desktop worker and CLI."""

from __future__ import annotations

import gc
import math
import multiprocessing as mp
import os
import queue
import re
import signal
import sys
import tempfile
import time
import wave
from pathlib import Path
from subprocess import SubprocessError
from typing import Any, Callable, Optional

from core import asr_engines
from core.asr_engines import (
    ASR_ENGINE_COHERE,
    ASR_ENGINE_GIGAAM_V4,
    ASR_ENGINE_WHISPER,
    BACKEND_COHERE_MLX,
    BACKEND_GIGAAM_V4,
    BACKEND_WHISPER_CPP,
    COHERE_FALLBACK_DETECTION_MESSAGE,
    COHERE_FALLBACK_LANG_MESSAGE,
    COHERE_FALLBACK_MODEL_MESSAGE,
    COHERE_LANGUAGES,
    CUT_FALLBACK_WHISPER_CPP_MESSAGE,
    GIGAAM_AUTO_MODEL_MISSING_MESSAGE,
    GIGAAM_AUTO_SELECTED_MESSAGE,
    GIGAAM_FALLBACK_LANG_MESSAGE,
    GIGAAM_FALLBACK_UNAVAILABLE_MESSAGE,
    GIGAAM_V4_LANGUAGES,
    REPETITION_RETRY_TEMPERATURE as _REPETITION_RETRY_TEMPERATURE,
    shift_segments,
)
from core.audio_convert import (
    FFmpegUnavailableError,
    MediaConversionError,
    convert_to_wav as _convert_to_wav,
    probe_media_duration,
    wav_duration_seconds,
)
from core.logger import get_logger
from core.model_manifest import COHERE_DEFAULT_VARIANT
from domain.cancellation import check_cancelled
from domain.hallucination import is_credit_line
from domain.repetition_guard import guard_repetitions
from domain.transcription import Segment, TranscriptionResult, _segment_text_separator, merge_confidence

logger = get_logger(__name__)


class TranscriptionFailed(RuntimeError):
    """A failure reported by the batch child."""

    def __init__(self, event: tuple) -> None:
        super().__init__(str(event[1]))
        self.event = event


class MissingModels(TranscriptionFailed):
    """A required local model is unavailable."""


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
COHERE_SPEAKER_MODELS_SKIPPED = "Missing or invalid speaker models, skipping diarization"


def _coalesce_batch_segments(segments: list[Segment], *, separator: str = " ") -> list[Segment]:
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
        text = separator.join(item.text.strip() for item in group if item.text.strip())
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
    min_pause_seconds: float | None = None,
    asr_engine: str = ASR_ENGINE_WHISPER,
    *,
    local_models_dir: Optional[str] = None,
    cohere_variant: str = COHERE_DEFAULT_VARIANT,
    cohere_transcript_mode: str = "clean",
    cohere_model_dir: str = "",
) -> None:
    """Run transcription in a separate process to allow hard cancellation."""
    temp_wav_path = None
    stage_seconds: dict[str, float] = {}
    try:
        # Check if file exists
        if not os.path.isfile(filepath):
            q.put(('error', "transcribe_error_not_found", {"path": filepath}))
            return

        from core.long_pause import (
            DEFAULT_MIN_PAUSE_SECONDS,
            detect_long_pauses_wav,
            read_wav_slice_float32,
            speech_chunks_from_pauses,
        )
        if min_pause_seconds is None:
            min_pause_seconds = DEFAULT_MIN_PAUSE_SECONDS

        # Check if we need to convert the file
        file_ext = os.path.splitext(filepath)[1].lower()
        audio_path = filepath

        local_only = local_models_dir is not None or asr_engine == ASR_ENGINE_COHERE
        if _needs_wav_conversion(filepath):
            q.put(('progress', 5, "Converting audio format..."))
            started = time.monotonic()
            try:
                temp_wav_path = (
                    _convert_to_wav(filepath)
                    if not local_only
                    else _convert_to_wav(filepath, _local_only=True)
                )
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

        loading = "Loading model..." if local_only else "Loading model (downloading if needed)..."
        q.put(('progress', 10, loading))

        from utils import get_models_dir
        models_dir = local_models_dir if local_models_dir is not None else get_models_dir()
        if asr_engine == ASR_ENGINE_COHERE:
            language = (language or "auto").strip().lower()

        requested_backend, notices = asr_engines.select_backend(
            asr_engine,
            language=language,
            translate=translate,
            word_timestamps=word_timestamps,
            models_dir=models_dir,
            cohere_variant=cohere_variant,
            cohere_model_dir=cohere_model_dir,
        )
        for notice in notices:
            logger.info("ASR engine fallback: %s", notice)
            q.put(('progress', 10, notice))

        cohere_load_error = ""

        def _load_cohere(progress: int) -> Optional[asr_engines.ASREngine]:
            nonlocal cohere_load_error
            started = time.monotonic()
            try:
                cohere = asr_engines.CohereMlxEngine(
                    models_dir, variant=cohere_variant, transcript_mode=cohere_transcript_mode,
                    cohere_model_dir=cohere_model_dir, fallback_whisper_model=model_name,
                    n_threads=n_threads, use_gpu=use_gpu,
                )
            except Exception as exc:
                cohere_load_error = f"{type(exc).__name__}: {exc}"
                logger.warning("Cohere model failed to load, falling back to Whisper: %s", exc)
                q.put(('progress', progress, COHERE_FALLBACK_MODEL_MESSAGE))
                return None
            finally:
                stage_seconds["model_load"] = stage_seconds.get("model_load", 0.0) + time.monotonic() - started
            logger.info("Loaded ASR engine: %s (model=%s)", cohere.name, cohere.model_id)
            return cohere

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

            local_options = {}
            if local_only:
                ggml = Path(models_dir) / f"ggml-{model_name}.bin"
                if not asr_engines.has_local_model(model_name, models_dir=models_dir):
                    if local_models_dir is not None:
                        missing = f"Missing Whisper model: {ggml.name}"
                        if cohere_load_error:
                            q.put(('missing_models', f"Cohere failed to load: {cohere_load_error}. {missing}",
                                   {"cohere_error": cohere_load_error}))
                        else:
                            q.put(('missing_models', missing))
                    else:
                        q.put(('error', "transcribe_error_whisper_fallback_model", {"model": model_name}))
                    return None
                # pywhispercpp may download for a short name. An explicit
                # path works only with local weights, including on fallback.
                local_options["_model_path"] = str(ggml.resolve())

            try:
                eng = asr_engines.create_whisper_cpp_engine(
                    model_name=model_name,
                    models_dir=models_dir,
                    n_threads=n_threads,
                    use_gpu=use_gpu,
                    batch_vad=batch_vad,
                    **local_options,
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

        cohere_requested = requested_backend == BACKEND_COHERE_MLX
        if cohere_requested:
            # Auto mode starts with the local Whisper detector.
            engine = _load_cohere(10) if language != "auto" else None
            if engine is None:
                engine = _load_backend(BACKEND_WHISPER_CPP)
        else:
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
            detection_failed = False
            uncertain = False
            confidence = 0.0
            try:
                detected_lang, confidence, uncertain = engine.detect_language(
                    audio_path, language_windows=language_windows
                )
                if cohere_requested and (
                    not math.isfinite(confidence) or confidence < asr_engines._LANGUAGE_CONFIDENCE_MIN
                ):
                    uncertain = True
                if uncertain:
                    q.put(('progress', 16, LANGUAGE_UNCERTAIN_MESSAGE))
                logger.info("Auto-detected language: %s (p=%.3f)", detected_lang, confidence)
                resolved_language = detected_lang
            except Exception as e:
                logger.warning("Language auto-detection failed, falling back to English: %s", e)
                detection_failed = True
                resolved_language = 'en'
                # Said out loud: a Russian recording decoded as English is
                # garbage (audit 2026-11-04 W13); MainWindow warns at the end.
                q.put(('progress', 16, LANGUAGE_FALLBACK_MESSAGE))
            stage_seconds["language_detection"] = time.monotonic() - started

            if cohere_requested:
                if detection_failed or uncertain:
                    q.put(('progress', 16, COHERE_FALLBACK_DETECTION_MESSAGE))
                elif resolved_language.lower() in COHERE_LANGUAGES:
                    # Release Whisper's weights before allocating the MLX model.
                    engine = None
                    engine = _load_cohere(16) or _load_backend(BACKEND_WHISPER_CPP)
                    if engine is None:
                        return
                else:
                    q.put(('progress', 16, COHERE_FALLBACK_LANG_MESSAGE))

            if not detection_failed and asr_engines.auto_prefers_gigaam(
                asr_engine, resolved_language, confidence, uncertain, translate=translate,
            ):
                if asr_engines.has_local_model("", asr_engine=ASR_ENGINE_GIGAAM_V4, models_dir=models_dir):
                    q.put(('progress', 16, GIGAAM_AUTO_SELECTED_MESSAGE))
                    # Release Whisper's weights before loading GigaAM v4;
                    # _load_backend falls back to Whisper if it fails.
                    engine = None
                    engine = _load_backend(BACKEND_GIGAAM_V4)
                    if engine is None:
                        return
                else:
                    q.put(('progress', 16, GIGAAM_AUTO_MODEL_MISSING_MESSAGE))

            # GigaAM v4 knows only ru/en. Its own script probe (no Whisper
            # weights on disk) cannot tell English from other Latin-script
            # languages, so a doubtful non-Russian result goes to Whisper too.
            doubtful_non_russian = (detection_failed or uncertain) and resolved_language.lower() != "ru"
            if engine.name == BACKEND_GIGAAM_V4 and (
                resolved_language.lower() not in GIGAAM_V4_LANGUAGES or doubtful_non_russian
            ):
                logger.info(
                    "Auto-detected language %r is not supported by GigaAM v4; falling back to Whisper",
                    resolved_language,
                )
                q.put(('progress', 16, GIGAAM_FALLBACK_LANG_MESSAGE))
                engine = _load_backend(BACKEND_WHISPER_CPP)
                if engine is None:
                    return

        if initial_prompt and engine.name != BACKEND_COHERE_MLX:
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
        # re-running a looping window when the engine can vary its decode.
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
        cohere_verbatim = engine.name == BACKEND_COHERE_MLX and cohere_transcript_mode == "verbatim"

        def _drop_credits(group: list[Segment]) -> list[Segment]:
            # Subtitle credits ("Субтитры создавал …") are whisper's text for
            # music and noise, never speech — same rule as recording_pipeline.
            nonlocal dropped_credits
            kept = [seg for seg in group if not is_credit_line(seg.text.strip())]
            dropped_credits += len(group) - len(kept)
            return kept

        for group in segment_groups:
            if cohere_verbatim:
                segments.extend(group)
                continue
            cleaned_group, group_report = guard_repetitions(
                _drop_credits(group),
                retry_fn=None if active_engine.name == BACKEND_COHERE_MLX else _retry_loop_window,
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
        engine_name, engine_model, vad_applied = engine.name, engine.model_id, bool(engine.vad_applied)

        q.put(('progress', 65 if enable_diarization else 90, "Processing results..."))

        # Run diarization if enabled
        if enable_diarization:
            if engine_name == BACKEND_COHERE_MLX:
                del active_engine, engine
                gc.collect()
                mx, _ = asr_engines._cohere_runtime()
                mx.clear_cache()
            started = time.monotonic()
            q.put(('progress', 65, "Identifying speakers..."))
            try:
                from diarizer import Diarizer
                from domain.diarization import assign_speakers
                if not local_only:
                    diarizer = Diarizer()
                else:
                    from diarizer import _LocalDiarizer

                    diarizer = _LocalDiarizer(Path(models_dir), num_threads=n_threads)
                if not diarizer.is_available():
                    if local_models_dir is not None:
                        q.put(('error', "Diarization requires sherpa-onnx"))
                        return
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
                if local_models_dir is not None:
                    kind = 'missing_models' if isinstance(e, FileNotFoundError) else 'error'
                    q.put((kind, f"Diarization failed: {e}"))
                    return
                # The GUI can still deliver the transcript without speaker labels.
                if local_only and isinstance(e, FileNotFoundError):
                    q.put(('progress', 90, COHERE_SPEAKER_MODELS_SKIPPED))
                else:
                    logger.exception("Diarization failed")
                    q.put(('progress', 99, f"Diarization error: {str(e)[:120]}"))
            finally:
                stage_seconds["diarization"] = time.monotonic() - started

        # Word-timestamp mode deliberately keeps its finer phrase grouping for
        # Cut.  The default offline path benefits from sentence-level cues;
        # Cohere's word-built phrases split mid-sentence without it.
        if not word_timestamps:
            segments = _coalesce_batch_segments(
                segments, separator=_segment_text_separator(resolved_language, engine_name),
            )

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
            vad_applied=vad_applied,
            removed_repeats=total_removed_repeats,
            engine=engine_name,
            model=engine_model,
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
        gc.collect()
        # A process exit code alone cannot tell the parent whether a terminal
        # result was delivered.  This explicit sentinel closes that protocol.
        try:
            q.put(('terminal',))
        except (OSError, ValueError):
            # The parent already closed the queue (it cancelled us); there
            # is nobody left to tell.
            pass


def _isolated_child(
    q: mp.Queue, options: dict[str, Any], temp_dir: str, headless: bool, quiet: bool,
) -> None:
    """Let the parent clean up conversion files and FFmpeg however this
    process ends; for the CLI, also isolate native output."""
    if os.name == "posix":
        os.setsid()  # FFmpeg inherits this process group.
    if headless:
        if quiet:
            with open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), 2)
        os.dup2(2, 1)
    tempfile.tempdir = temp_dir
    _run_transcription_process(q=q, **options)


def run_transcription(
    *,
    on_progress: Callable[[int, str], None],
    is_cancelled: Callable[[], bool],
    quiet: bool = False,
    **options: Any,
) -> TranscriptionResult:
    """Spawn the batch child, forward progress and reap it on every exit."""
    ctx = mp.get_context("spawn")
    headless = options.get("local_models_dir") is not None
    # The converted audio lives here, so cancelling (which kills the child
    # before it can tidy up) never leaves a copy of the recording behind.
    workspace = tempfile.TemporaryDirectory(prefix="whispered-", ignore_cleanup_errors=True)
    messages = ctx.Queue()
    process = ctx.Process(
        target=_isolated_child, args=(messages, options, workspace.name, headless, quiet))

    received: tuple | None = None
    try:
        check_cancelled(is_cancelled)
        process.start()
        while True:
            check_cancelled(is_cancelled)
            try:
                event = messages.get(timeout=0.1)
            except queue.Empty:
                if process.exitcode is not None:
                    break
                continue
            if event[0] == "progress":
                on_progress(event[1], event[2])
            elif event[0] == "terminal":
                break
            else:
                received = event

        check_cancelled(is_cancelled)
        if received is not None:
            if received[0] == "result":
                return received[1]
            if received[0] == "missing_models":
                raise MissingModels(received)
            raise TranscriptionFailed(received)
        raise TranscriptionFailed((
            "error", f"Transcription process exited without a result (exit code {process.exitcode})."
        ))
    finally:
        if process.pid is not None:
            if received is not None:
                process.join(timeout=0.5)
            if os.name == "posix" and (process.is_alive() or is_cancelled()):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass  # No group yet, or (macOS) only an exited child in it.
            if process.is_alive():
                process.terminate()
                process.join(timeout=3)
                if process.is_alive():
                    process.kill()
            process.join()
        process.close()
        messages.close()
        workspace.cleanup()
