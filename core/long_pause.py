"""Energy-based long-pause detector and WAV slicing for offline transcription.

whisper.cpp can fall into severe repetition loops after long stretches of
silence (minutes-long breaks in lectures or meetings), even with
``no_context=True`` and ``no_speech_thold=0.6``. Splitting a recording around
pauses >= ``DEFAULT_MIN_PAUSE_SECONDS`` lets the decoder skip those silent
stretches completely without any extra dependency or network model.

Qt-free: pure numpy logic over sample arrays plus stdlib ``wave`` helpers.
"""

from __future__ import annotations

import wave
from typing import List, Optional, Sequence, Tuple

import numpy as np

TARGET_SAMPLE_RATE = 16_000
DEFAULT_MIN_PAUSE_SECONDS = 20.0
DEFAULT_WINDOW_SECONDS = 0.1
DEFAULT_RELATIVE_DB = 20.0
DEFAULT_CHUNK_PAD_SECONDS = 0.5
DEFAULT_MIN_CHUNK_SECONDS = 0.2
DEFAULT_MIN_SPEECH_ISLAND_SECONDS = 0.3

# Floor only to distinguish digital zeros from real audio when ref_rms == 0.
_ABS_SILENCE_FLOOR = 1e-5
_STREAM_BLOCK_WINDOWS = 600  # 60 seconds at 100 ms windows (~1.9 MB int16)


def _to_mono_float64(samples: np.ndarray) -> np.ndarray:
    """Normalize a 1D/2D PCM sample array to mono float64 in roughly [-1, 1]."""
    arr = np.asarray(samples)
    if arr.size == 0:
        return np.empty(0, dtype=np.float64)
    if arr.ndim > 1:
        arr = arr.mean(axis=1)
    if np.issubdtype(arr.dtype, np.integer):
        scale = float(int(np.iinfo(arr.dtype).max) + 1)
        return arr.astype(np.float64) / scale
    return arr.astype(np.float64, copy=False)


def _window_rms_from_float64(samples: np.ndarray, window_samples: int) -> np.ndarray:
    """Compute RMS over contiguous non-overlapping windows of ``window_samples``."""
    n = samples.size
    if n == 0 or window_samples <= 0:
        return np.empty(0, dtype=np.float64)
    n_full = n // window_samples
    parts: List[np.ndarray] = []
    if n_full > 0:
        framed = samples[: n_full * window_samples].reshape(n_full, window_samples)
        parts.append(np.sqrt(np.mean(framed * framed, axis=1)))
    rem = n - n_full * window_samples
    if rem > 0:
        tail = samples[n_full * window_samples :]
        parts.append(np.array([float(np.sqrt(np.mean(tail * tail)))], dtype=np.float64))
    return np.concatenate(parts) if len(parts) > 1 else parts[0]


def _bridge_short_speech_islands(silent: np.ndarray, max_island_frames: int) -> np.ndarray:
    """Mark brief non-silent blips (clicks/pops) strictly inside silence as silent."""
    if max_island_frames <= 0 or silent.size < 3:
        return silent
    out = silent.copy()
    n = out.size
    i = 0
    while i < n:
        if out[i]:
            i += 1
            continue
        start = i
        while i < n and not out[i]:
            i += 1
        end = i
        if start > 0 and end < n and (end - start) <= max_island_frames:
            out[start:end] = True
    return out


def _detect_pauses_from_rms(
    rms: np.ndarray,
    total_duration: float,
    *,
    window_sec: float = DEFAULT_WINDOW_SECONDS,
    min_pause_sec: float = DEFAULT_MIN_PAUSE_SECONDS,
    relative_db: float = DEFAULT_RELATIVE_DB,
    min_speech_island_sec: float = DEFAULT_MIN_SPEECH_ISLAND_SECONDS,
) -> List[Tuple[float, float]]:
    """Find contiguous silent intervals >= ``min_pause_sec`` from per-window RMS.

    The silence threshold is computed relative to the recording's active speech
    level (two-pass median of active windows), never as a fixed absolute level.
    """
    if rms.size == 0 or min_pause_sec <= 0.0 or total_duration < min_pause_sec:
        return []

    top_k = min(
        rms.size,
        max(5, int(round(min(3.0, total_duration * 0.05) / window_sec))),
    )
    loudest = np.partition(rms, rms.size - top_k)[-top_k:]
    rough_peak = float(np.median(loudest))

    if rough_peak <= _ABS_SILENCE_FLOOR:
        silent = np.ones(rms.size, dtype=bool)
    else:
        # Active speech frames sit within ~18 dB of the loud speech level;
        # taking their median keeps a brief loud laugh from pushing the
        # threshold up into normal conversation.
        active = rms[rms >= rough_peak * 0.125]
        ref_rms = float(np.median(active)) if active.size else rough_peak
        threshold = max(ref_rms * (10.0 ** (-relative_db / 20.0)), _ABS_SILENCE_FLOOR)
        silent = rms < threshold

    max_island_frames = int(round(min_speech_island_sec / window_sec))
    silent = _bridge_short_speech_islands(silent, max_island_frames)

    pauses: List[Tuple[float, float]] = []
    n = silent.size
    i = 0
    while i < n:
        if not silent[i]:
            i += 1
            continue
        start_idx = i
        while i < n and silent[i]:
            i += 1
        end_idx = i
        start_sec = start_idx * window_sec
        end_sec = min(total_duration, end_idx * window_sec)
        if end_sec - start_sec >= min_pause_sec:
            pauses.append((start_sec, end_sec))
    return pauses


def detect_long_pauses(
    samples: np.ndarray,
    sample_rate: int = TARGET_SAMPLE_RATE,
    *,
    min_pause_sec: float = DEFAULT_MIN_PAUSE_SECONDS,
    window_sec: float = DEFAULT_WINDOW_SECONDS,
    relative_db: float = DEFAULT_RELATIVE_DB,
    min_speech_island_sec: float = DEFAULT_MIN_SPEECH_ISLAND_SECONDS,
) -> List[Tuple[float, float]]:
    """Detect silence intervals >= ``min_pause_sec`` in a PCM sample array.

    Pure function over a numpy array (int16 or float32/float64). Returns sorted,
    non-overlapping ``(start_sec, end_sec)`` intervals in seconds.
    """
    if sample_rate <= 0 or window_sec <= 0.0:
        return []
    mono = _to_mono_float64(samples)
    if mono.size == 0:
        return []
    window_samples = max(1, int(round(sample_rate * window_sec)))
    effective_window_sec = window_samples / float(sample_rate)
    total_duration = mono.size / float(sample_rate)
    rms = _window_rms_from_float64(mono, window_samples)
    return _detect_pauses_from_rms(
        rms,
        total_duration,
        window_sec=effective_window_sec,
        min_pause_sec=min_pause_sec,
        relative_db=relative_db,
        min_speech_island_sec=min_speech_island_sec,
    )


def speech_chunks_from_pauses(
    duration: float,
    pauses: Sequence[Tuple[float, float]],
    *,
    pad_sec: float = DEFAULT_CHUNK_PAD_SECONDS,
    min_chunk_sec: float = DEFAULT_MIN_CHUNK_SECONDS,
) -> List[Tuple[float, float]]:
    """Turn long-pause intervals into padded speech chunks covering ``[0, duration]``.

    Short context padding (``pad_sec``) is kept at each pause edge so Whisper
    does not lose leading/trailing phonemes at a hard cut. Adjacent chunks never
    overlap. Pure leading/trailing silence does not produce empty edge chunks.
    """
    if duration <= 0.0:
        return []
    if not pauses:
        return [(0.0, duration)]

    raw_speech: List[Tuple[float, float]] = []
    cursor = 0.0
    for pause_start, pause_end in sorted(pauses):
        ps = max(0.0, min(duration, pause_start))
        pe = max(ps, min(duration, pause_end))
        if ps - cursor >= min_chunk_sec:
            raw_speech.append((cursor, ps))
        cursor = max(cursor, pe)
    if duration - cursor >= min_chunk_sec:
        raw_speech.append((cursor, duration))

    padded: List[Tuple[float, float]] = []
    for start, end in raw_speech:
        s = max(0.0, start - pad_sec)
        e = min(duration, end + pad_sec)
        if padded and s < padded[-1][1]:
            mid = (padded[-1][1] + s) / 2.0
            padded[-1] = (padded[-1][0], max(padded[-1][0], mid))
            s = mid
        if e > s:
            padded.append((s, e))
    return padded


def detect_long_pauses_wav(
    path: str,
    *,
    min_pause_sec: float = DEFAULT_MIN_PAUSE_SECONDS,
    window_sec: float = DEFAULT_WINDOW_SECONDS,
    relative_db: float = DEFAULT_RELATIVE_DB,
    min_speech_island_sec: float = DEFAULT_MIN_SPEECH_ISLAND_SECONDS,
) -> List[Tuple[float, float]]:
    """Stream a 16 kHz 16-bit PCM WAV file and return pauses >= ``min_pause_sec``.

    Returns an empty list if the file cannot be read or is not a 16 kHz 16-bit
    mono/stereo WAV so callers fall back cleanly to the single-call path.
    """
    if min_pause_sec <= 0.0 or window_sec <= 0.0:
        return []
    try:
        with wave.open(path, "rb") as wf:
            rate = wf.getframerate()
            sampwidth = wf.getsampwidth()
            nchannels = wf.getnchannels()
            total_frames = wf.getnframes()
            if rate != TARGET_SAMPLE_RATE or sampwidth != 2 or nchannels not in (1, 2):
                return []
            total_duration = total_frames / float(rate)
            if total_duration < min_pause_sec:
                return []

            window_samples = max(1, int(round(rate * window_sec)))
            effective_window_sec = window_samples / float(rate)
            block_frames = window_samples * _STREAM_BLOCK_WINDOWS
            rms_blocks: List[np.ndarray] = []

            remaining = total_frames
            while remaining > 0:
                to_read = min(remaining, block_frames)
                raw = wf.readframes(to_read)
                if not raw:
                    break
                pcm = np.frombuffer(raw, dtype="<i2")
                if nchannels == 2:
                    pcm = pcm.reshape(-1, 2)
                mono = _to_mono_float64(pcm)
                rms_blocks.append(_window_rms_from_float64(mono, window_samples))
                remaining -= to_read
    except (OSError, EOFError, wave.Error):
        return []

    if not rms_blocks:
        return []
    rms = np.concatenate(rms_blocks) if len(rms_blocks) > 1 else rms_blocks[0]
    return _detect_pauses_from_rms(
        rms,
        total_duration,
        window_sec=effective_window_sec,
        min_pause_sec=min_pause_sec,
        relative_db=relative_db,
        min_speech_island_sec=min_speech_island_sec,
    )


def read_wav_slice_float32(
    path: str,
    start_sec: float,
    end_sec: float,
) -> Optional[np.ndarray]:
    """Read ``[start_sec, end_sec]`` from a 16 kHz 16-bit WAV as float32 in [-1, 1].

    Matches ``pywhispercpp.model.Model._load_audio`` scaling (int16 / 32768.0,
    channel-averaged for stereo). Returns ``None`` if the file is incompatible
    or the requested slice is empty.
    """
    if end_sec <= start_sec:
        return None
    try:
        with wave.open(path, "rb") as wf:
            rate = wf.getframerate()
            sampwidth = wf.getsampwidth()
            nchannels = wf.getnchannels()
            total_frames = wf.getnframes()
            if rate != TARGET_SAMPLE_RATE or sampwidth != 2 or nchannels not in (1, 2):
                return None
            start_frame = max(0, min(total_frames, int(round(start_sec * rate))))
            end_frame = max(start_frame, min(total_frames, int(round(end_sec * rate))))
            n_frames = end_frame - start_frame
            if n_frames <= 0:
                return None
            wf.setpos(start_frame)
            raw = wf.readframes(n_frames)
    except (OSError, EOFError, wave.Error):
        return None

    if not raw:
        return None
    pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    if nchannels == 1:
        return np.ascontiguousarray(pcm / 32768.0, dtype=np.float32)
    stereo = pcm.reshape(-1, 2)
    return np.ascontiguousarray((stereo[:, 0] + stereo[:, 1]) / 65536.0, dtype=np.float32)
