"""Transcribe a meeting or stream recording for the LLM package.

Input is either a Zoom recording folder with per-participant tracks
(``Audio Record/``, see ``domain/multitrack.py``) or a single media file.
For Zoom, each participant's track is transcribed on its own, so the
speaker of every phrase is known from the file it came from: no
diarization. A single file is one track; diarization is optional.

Per track:

1. decode to 16 kHz mono (``core.audio_convert``);
2. find speech with Silero VAD (``core.onnx_speech``; falls back to the
   energy VAD of ``core.multitrack_audio`` when the model is absent);
3. cut padded windows that keep short pauses (``domain.speech_windows``);
4. transcribe with the chosen engine:
   * ``whisper`` — windows joined into one gated WAV with a 1 s silence
     between them, one whisper.cpp run in a spawned child (the same
     ``_run_transcription_process`` as the app; ``no_context`` is on, the
     equivalent of ``--max-context 0``), timestamps mapped back;
   * ``gigaam`` — GigaAM v3 e2e-rnnt per window, with real word timings
     and confidences;
5. drop hallucinations (``domain.hallucination``) and fix the spelling of
   project terms (``core.asr_terms``, glossary section "Проекты и сервисы");

then cross-track bleed is suppressed (``core.multitrack_bleed``) and the
tracks are merged into one ``TranscriptionResult``.

Blocking and heavy: call from a worker thread, a child process or a CLI
(``tools/llm_package.py``). ``is_cancelled`` is polled between steps and
terminates a running whisper child.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import queue
import tempfile
import time
import wave
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.audio_convert import convert_to_wav, probe_media_duration
from core.logger import get_logger
from core.multitrack_audio import (
    SpeechWindow,
    build_gated_track,
    detect_speech_windows,
    remap_segment_to_track_time,
    write_wav,
)
from core.multitrack_bleed import TrackAudio, suppress_bleed
from core.onnx_speech import (
    GIGAAM_V4_MODEL,
    SAMPLE_RATE,
    GigaamRecognizer,
    GigaamV4Recognizer,
    SpeechModelUnavailable,
    VadParams,
    find_gigaam,
    find_gigaam_v4,
    find_silero_vad,
    silero_speech_intervals,
    transcribe_windows_gigaam,
)
from domain.hallucination import FilterReport, filter_segments
from domain.multitrack import MultiTrackRecording, detect_multitrack
from domain.multitrack_merge import TrackResult, merge_track_results
from domain.speech_windows import Interval, WindowPlan, expand_intervals, normalize_intervals, plan_windows
from domain.transcription import Segment, TranscriptionResult

logger = get_logger(__name__)

ENGINES = ("whisper", "gigaam", "gigaam-v4")
ProgressFn = Callable[[int, str], None]
CancelFn = Callable[[], bool]


class PipelineCancelled(RuntimeError):
    """Raised when ``is_cancelled`` turned true mid-run."""


@dataclass
class PipelineOptions:
    engine: str = "whisper"
    whisper_model: str = "large-v3-turbo"
    language: str = "ru"
    n_threads: int = 4
    use_gpu: bool = True
    initial_prompt: Optional[str] = None
    diarize_single_file: bool = False
    num_speakers: Optional[int] = None
    silero_vad_path: str = ""
    gigaam_model_dir: str = ""
    vad: VadParams = field(default_factory=VadParams)
    windows: WindowPlan = field(default_factory=WindowPlan)
    whisper_gap: float = 1.0
    whisper_silence_tolerance: float = 1.0
    bleed_suppression: bool = True
    fix_terms: bool = True           # glossary "heard as" -> spelling (core/asr_terms.py)
    speaker_names: Dict[str, str] = field(default_factory=dict)  # Zoom name or track id -> name


@dataclass
class TrackInfo:
    source: str
    file: Path
    zoom_name: str
    name: str
    duration: float
    speech_seconds: float
    windows: int
    segments: int
    asr_seconds: float


@dataclass
class PipelineResult:
    result: TranscriptionResult
    kind: str                      # "zoom_multitrack" | "single_file"
    root: Path
    mixed_audio: Optional[Path]
    video: Optional[Path]
    tracks: List[TrackInfo]
    filters: FilterReport
    bleed_suppressed_seconds: float
    term_fixes: int
    vad_backend: str
    engine: str
    model: str
    params: Dict[str, Any]
    wall_seconds: float


# ---------------------------------------------------------------------------
# Audio helpers
# ---------------------------------------------------------------------------

def _read_wav_float(path: str) -> Tuple[Any, bytes]:
    import numpy as np

    with wave.open(path, "rb") as wf:
        if (wf.getframerate(), wf.getsampwidth(), wf.getnchannels()) != (SAMPLE_RATE, 2, 1):
            raise ValueError(f"{path}: expected 16 kHz mono int16")
        pcm = wf.readframes(wf.getnframes())
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    return samples, pcm


def speech_intervals(
    wav_path: str, samples: Any, options: PipelineOptions
) -> Tuple[List[Interval], str]:
    """Silero VAD when its model is found, else the energy VAD."""
    model = find_silero_vad(options.silero_vad_path)
    if model is not None:
        try:
            return normalize_intervals(silero_speech_intervals(samples, model, options.vad)), "silero"
        except SpeechModelUnavailable as exc:
            logger.warning("Silero VAD unavailable, using energy VAD: %s", exc)
    windows = detect_speech_windows(wav_path, context_padding_seconds=0.01)
    return normalize_intervals((w.start, w.end) for w in windows), "energy"


# ---------------------------------------------------------------------------
# whisper.cpp in a spawned child
# ---------------------------------------------------------------------------

def run_whisper_child(
    wav_path: str,
    options: PipelineOptions,
    is_cancelled: Optional[CancelFn] = None,
    on_progress: Optional[Callable[[int], None]] = None,
) -> TranscriptionResult:
    """One whisper.cpp pass over ``wav_path`` in a spawned process."""
    from transcriber import _run_transcription_process

    ctx = mp.get_context("spawn")
    q: Any = ctx.Queue()
    proc = ctx.Process(
        target=_run_transcription_process,
        args=(wav_path, options.whisper_model, options.language, False, options.n_threads,
              False, None, q, options.initial_prompt, False, options.use_gpu),
        kwargs={"asr_engine": "whisper"},
    )
    proc.start()
    result: Optional[TranscriptionResult] = None
    error: Optional[str] = None
    no_speech = False
    try:
        while True:
            if is_cancelled is not None and is_cancelled():
                proc.terminate()
                raise PipelineCancelled()
            try:
                msg = q.get(timeout=0.2)
            except queue.Empty:
                if not proc.is_alive():
                    break
                continue
            if msg[0] == "progress" and on_progress is not None:
                on_progress(int(msg[1]))
            elif msg[0] == "result":
                result = msg[1]
            elif msg[0] == "error":
                no_speech = msg[1] == "transcribe_error_no_speech"
                error = " ".join(str(part) for part in msg[1:])
            elif msg[0] == "terminal":
                break
    finally:
        proc.join(timeout=10)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=5)
    if no_speech:
        return TranscriptionResult(segments=[], language=options.language, duration=0.0)
    if error:
        raise RuntimeError(f"whisper failed on {wav_path}: {error}")
    if result is None:
        raise RuntimeError(f"whisper exited without a result (exit code {proc.exitcode})")
    return result


def transcribe_windows_whisper(
    pcm: bytes,
    windows: Sequence[Interval],
    options: PipelineOptions,
    tmp_dir: str,
    tag: str,
    is_cancelled: Optional[CancelFn] = None,
    on_progress: Optional[Callable[[int], None]] = None,
) -> List[Segment]:
    if not windows:
        return []
    bps = 2
    speech = [
        SpeechWindow(start=s, end=e, pcm=pcm[int(s * SAMPLE_RATE) * bps:int(e * SAMPLE_RATE) * bps])
        for s, e in windows
    ]
    gated = build_gated_track(speech, sample_rate=SAMPLE_RATE, gap_seconds=options.whisper_gap)
    gated_path = os.path.join(tmp_dir, f"{tag}_gated.wav")
    write_wav(gated_path, gated.pcm, sample_rate=SAMPLE_RATE)
    raw = run_whisper_child(gated_path, options, is_cancelled, on_progress)
    return [remap_segment_to_track_time(seg, gated.mapping) for seg in raw.segments]


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

@dataclass
class _Track:
    source: str
    path: Path
    zoom_name: str


def _resolve_name(track: _Track, names: Dict[str, str]) -> str:
    return names.get(track.zoom_name) or names.get(track.source) or track.zoom_name


def run_pipeline(
    source: Path,
    options: PipelineOptions,
    on_progress: Optional[ProgressFn] = None,
    is_cancelled: Optional[CancelFn] = None,
) -> PipelineResult:
    """Transcribe a Zoom folder (or any file inside it) or a single file."""
    if options.engine not in ENGINES:
        raise ValueError(f"unknown engine {options.engine!r}; expected one of {ENGINES}")
    started = time.monotonic()
    source = Path(source)

    def progress(pct: int, msg: str) -> None:
        if on_progress is not None:
            on_progress(max(0, min(100, pct)), msg)

    def check() -> None:
        if is_cancelled is not None and is_cancelled():
            raise PipelineCancelled()

    recording: Optional[MultiTrackRecording] = detect_multitrack(source)
    if recording is not None:
        kind = "zoom_multitrack"
        tracks = [_Track(f"track_{i}", t.path, t.display_name)
                  for i, t in enumerate(recording.tracks, start=1)]
        root, mixed, video = recording.root, recording.mixed_audio, recording.video
    elif source.is_file():
        kind = "single_file"
        tracks = [_Track("track_1", source, "Спикер")]
        root, mixed = source.parent, source
        video = source if source.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm", ".m4v"} else None
    else:
        raise FileNotFoundError(f"{source}: neither a Zoom recording folder nor a media file")

    recognizer: Optional[GigaamRecognizer | GigaamV4Recognizer] = None
    if options.engine == "gigaam":
        model_dir = find_gigaam(options.gigaam_model_dir)
        if model_dir is None:
            raise SpeechModelUnavailable(
                "GigaAM v3 ONNX model not found: set gigaam_model_dir or download "
                "istupakov/gigaam-v3-onnx into the Hugging Face cache"
            )
        recognizer = GigaamRecognizer(model_dir, n_threads=options.n_threads)
    elif options.engine == "gigaam-v4":
        model_dir = find_gigaam_v4(options.gigaam_model_dir)
        if model_dir is None:
            raise SpeechModelUnavailable(
                "GigaAM v4 ONNX model not found: set gigaam_model_dir or download "
                "istupakov/gigaam-v4-onnx into the models folder"
            )
        recognizer = GigaamV4Recognizer(model_dir, n_threads=options.n_threads)

    filters = FilterReport()
    infos: List[TrackInfo] = []
    audios: List[TrackAudio] = []
    results: List[TrackResult] = []
    vad_backend = "energy"
    term_fixes = 0
    durations: List[float] = []
    n = len(tracks)
    with tempfile.TemporaryDirectory(prefix="whispered-pkg-") as tmp_dir:
        for idx, track in enumerate(tracks):
            check()
            base = int(90 * idx / n)
            span = 90 / n
            name = _resolve_name(track, options.speaker_names)
            progress(base, f"{name}: decoding audio")
            wav_path = convert_to_wav(str(track.path))
            try:
                samples, pcm = _read_wav_float(wav_path)
                duration = len(samples) / SAMPLE_RATE
                durations.append(duration)
                progress(int(base + span * 0.05), f"{name}: finding speech")
                speech, vad_backend = speech_intervals(wav_path, samples, options)
                windows = plan_windows(speech, duration, options.windows)
                check()
                t0 = time.monotonic()
                if options.engine in ("gigaam", "gigaam-v4"):
                    assert recognizer is not None
                    segments = transcribe_windows_gigaam(
                        recognizer, samples, windows,
                        on_progress=lambda i, total: progress(
                            int(base + span * (0.1 + 0.85 * i / max(total, 1))),
                            f"{name}: {i}/{total}"),
                        is_cancelled=is_cancelled,
                    )
                    check()
                else:
                    segments = transcribe_windows_whisper(
                        pcm, windows, options, tmp_dir, track.source, is_cancelled,
                        on_progress=lambda p: progress(int(base + span * (0.1 + 0.85 * p / 100)),
                                                       f"{name}: transcribing"),
                    )
                asr_seconds = time.monotonic() - t0
                # whisper's segment bounds are loose: a one-word answer often
                # starts where the previous phrase ended, so its span is mostly
                # the pause before it. GigaAM's come from token timestamps.
                tolerance = options.whisper_silence_tolerance if options.engine == "whisper" else 0.0
                kept, report = filter_segments(
                    sorted(segments, key=lambda s: s.start), expand_intervals(speech, tolerance))
                filters.merge(report)
                if options.fix_terms:
                    kept, fixed = apply_term_fixes(kept)
                    term_fixes += fixed
                if kind == "single_file" and options.diarize_single_file and kept:
                    kept = _diarize(wav_path, kept, options)
                audios.append(TrackAudio(source=track.source, segments=tuple(kept),
                                         pcm=pcm, sample_rate=SAMPLE_RATE))
                results.append(TrackResult(source=track.source, display_name=name,
                                           segments=tuple(kept), language=options.language))
                infos.append(TrackInfo(
                    source=track.source, file=track.path, zoom_name=track.zoom_name, name=name,
                    duration=duration, speech_seconds=sum(e - s for s, e in speech),
                    windows=len(windows), segments=len(kept), asr_seconds=asr_seconds,
                ))
                logger.info("%s: %d windows, %d segments, ASR %.1fs", name, len(windows), len(kept), asr_seconds)
            finally:
                Path(wav_path).unlink(missing_ok=True)

    bleed_seconds = 0.0
    if options.bleed_suppression and len(audios) > 1:
        progress(92, "Removing cross-track echo")
        bleed = suppress_bleed(audios)
        bleed_seconds = bleed.bleed_suppressed_seconds
        results = [replace(r, segments=tuple(bleed.kept.get(r.source, r.segments))) for r in results]

    total = max(durations) if durations else 0.0
    if mixed is not None and kind == "zoom_multitrack":
        try:
            total = max(total, probe_media_duration(str(mixed)))
        except Exception as exc:  # noqa: BLE001 — duration of the mix is only a refinement
            logger.debug("Mixed audio duration unknown: %s", exc)
    merged = merge_track_results(results, total_duration=total)
    if kind == "single_file" and options.diarize_single_file:
        merged = _split_diarized(merged, results)
    progress(95, "Transcript ready")
    if options.engine == "whisper":
        model = options.whisper_model
    elif options.engine == "gigaam-v4":
        model = GIGAAM_V4_MODEL
    else:
        model = "gigaam-v3-e2e-rnnt"
    params: Dict[str, Any] = {
        "language": options.language,
        "vad": {"backend": vad_backend, **vars(options.vad)},
        "windows": vars(options.windows),
        "initial_prompt_chars": len(options.initial_prompt or ""),
        "bleed_suppression": options.bleed_suppression,
        "fix_terms": options.fix_terms,
    }
    if options.engine == "whisper":
        params.update({"no_context": True, "max_context": 0, "no_speech_thold": 0.6,
                       "gap_between_windows": options.whisper_gap, "use_gpu": options.use_gpu,
                       "n_threads": options.n_threads})
    return PipelineResult(
        result=merged, kind=kind, root=root, mixed_audio=mixed, video=video, tracks=infos,
        filters=filters, bleed_suppressed_seconds=bleed_seconds, term_fixes=term_fixes,
        vad_backend=vad_backend,
        engine=options.engine, model=model, params=params,
        wall_seconds=time.monotonic() - started,
    )


def apply_term_fixes(segments: List[Segment]) -> Tuple[List[Segment], int]:
    """Project-term spelling fixes (glossary "heard as" forms) in text and words."""
    from core.asr_terms import fix_terms

    out: List[Segment] = []
    total = 0
    for seg in segments:
        text, n = fix_terms(seg.text)
        if not n:
            out.append(seg)
            continue
        total += n
        words = [replace(w, text=fix_terms(w.text)[0]) for w in seg.words]
        out.append(replace(seg, text=text, words=words))
    return out, total


def _diarize(wav_path: str, segments: List[Segment], options: PipelineOptions) -> List[Segment]:
    """Label one mixed track's segments with diarizer speakers (single file only)."""
    try:
        from diarizer import Diarizer
        from domain.diarization import assign_speakers
    except ImportError:
        return segments
    diarizer = Diarizer()
    if not diarizer.is_available():
        logger.warning("Diarization skipped: sherpa-onnx diarization models are missing")
        return segments
    diarization = diarizer.diarize(wav_path, num_speakers=options.num_speakers)
    labelled = [replace(s) for s in segments]
    assign_speakers(labelled, diarization)
    return labelled


def _split_diarized(merged: TranscriptionResult, results: List[TrackResult]) -> TranscriptionResult:
    """Keep the diarizer's labels instead of the single track id."""
    segments = sorted((s for r in results for s in r.segments), key=lambda s: s.start)
    names = {s.speaker: s.speaker for s in segments if s.speaker}
    return replace(merged, segments=segments, speaker_names=names)
