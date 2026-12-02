"""Tests for long-pause silence splitting and post-decode repetition guard.

Covers:
1. Pure energy-based long-pause detector on synthetic numpy signals (zero
   silence, -50 dBFS quiet background, short pauses below threshold,
   relative-to-recording threshold).
2. Chunked transcription and timestamp shifting in ``_run_transcription_process``
   (default mode, ``word_timestamps=True``, single ``auto_detect_language``
   call, monotonic progress, ``batch_vad`` compatibility).
3. Repetition detector and single-retry guard (40 identical segments -> 1,
   intra-segment n-gram loops, normal adjacent similar phrases untouched,
   retry invoked exactly once with ``temperature > 0``, no user text logged).
"""

from __future__ import annotations

import logging
import queue
import sys
import wave
from pathlib import Path
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest

from domain.transcription import Segment


def _make_speech_noise(rng: np.random.Generator, seconds: float, rate: int = 16_000, rms_dbfs: float = -18.0) -> np.ndarray:
    """Speech-like modulated band-limited noise with target RMS in dBFS."""
    n = int(round(seconds * rate))
    raw = rng.standard_normal(n).astype(np.float64)
    # Slow syllable-rate amplitude envelope (~3 Hz) so it resembles real speech dynamics.
    t = np.arange(n, dtype=np.float64) / rate
    envelope = 0.55 + 0.45 * np.sin(2.0 * np.pi * 3.0 * t)
    sig = raw * envelope
    target_rms = 10.0 ** (rms_dbfs / 20.0)
    current_rms = float(np.sqrt(np.mean(sig * sig))) or 1.0
    sig = np.clip(sig * (target_rms / current_rms), -0.99, 0.99)
    return (sig * 32767.0).astype(np.int16)


def _make_background(rng: np.random.Generator, seconds: float, rate: int = 16_000, rms_dbfs: float | None = None) -> np.ndarray:
    """Pure digital silence (rms_dbfs=None) or steady quiet noise at rms_dbfs."""
    n = int(round(seconds * rate))
    if rms_dbfs is None:
        return np.zeros(n, dtype=np.int16)
    raw = rng.standard_normal(n).astype(np.float64)
    target_rms = 10.0 ** (rms_dbfs / 20.0)
    current_rms = float(np.sqrt(np.mean(raw * raw))) or 1.0
    sig = np.clip(raw * (target_rms / current_rms), -0.99, 0.99)
    return (sig * 32767.0).astype(np.int16)


def _write_wav_int16(path: Path, samples: np.ndarray, rate: int = 16_000) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples.astype("<i2").tobytes())


# ---------------------------------------------------------------------------
# 1. Pure silence detector tests
# ---------------------------------------------------------------------------


def test_detect_long_pauses_finds_two_pauses_within_half_second():
    from core.long_pause import detect_long_pauses

    rng = np.random.default_rng(123)
    signal = np.concatenate([
        _make_speech_noise(rng, 30.0),
        _make_background(rng, 300.0, rms_dbfs=None),
        _make_speech_noise(rng, 30.0),
        _make_background(rng, 100.0, rms_dbfs=None),
        _make_speech_noise(rng, 10.0),
    ])

    pauses = detect_long_pauses(signal, sample_rate=16_000, min_pause_sec=20.0)

    assert len(pauses) == 2
    assert abs(pauses[0][0] - 30.0) <= 0.5
    assert abs(pauses[0][1] - 330.0) <= 0.5
    assert abs(pauses[1][0] - 360.0) <= 0.5
    assert abs(pauses[1][1] - 460.0) <= 0.5


def test_detect_long_pauses_treats_minus_50_dbfs_background_as_silence():
    from core.long_pause import detect_long_pauses

    rng = np.random.default_rng(456)
    signal = np.concatenate([
        _make_speech_noise(rng, 30.0, rms_dbfs=-20.0),
        _make_background(rng, 300.0, rms_dbfs=-50.0),
        _make_speech_noise(rng, 30.0, rms_dbfs=-20.0),
        _make_background(rng, 100.0, rms_dbfs=-50.0),
        _make_speech_noise(rng, 10.0, rms_dbfs=-20.0),
    ])

    pauses = detect_long_pauses(signal, sample_rate=16_000, min_pause_sec=20.0)

    assert len(pauses) == 2
    assert abs(pauses[0][0] - 30.0) <= 0.5
    assert abs(pauses[0][1] - 330.0) <= 0.5
    assert abs(pauses[1][0] - 360.0) <= 0.5
    assert abs(pauses[1][1] - 460.0) <= 0.5


def test_detect_long_pauses_ignores_short_pauses_below_threshold():
    from core.long_pause import detect_long_pauses

    rng = np.random.default_rng(789)
    signal = np.concatenate([
        _make_speech_noise(rng, 15.0),
        _make_background(rng, 5.0, rms_dbfs=-50.0),
        _make_speech_noise(rng, 15.0),
        _make_background(rng, 18.0, rms_dbfs=None),
        _make_speech_noise(rng, 15.0),
    ])

    pauses = detect_long_pauses(signal, sample_rate=16_000, min_pause_sec=20.0)

    assert pauses == []


def test_detect_long_pauses_uses_relative_threshold_on_quiet_recording():
    from core.long_pause import detect_long_pauses

    rng = np.random.default_rng(101)
    # Very quiet speech (-38 dBFS) vs near-silent pause (-70 dBFS): an absolute
    # -35 dBFS threshold would wrongly swallow the whole recording as silence.
    signal = np.concatenate([
        _make_speech_noise(rng, 25.0, rms_dbfs=-38.0),
        _make_background(rng, 40.0, rms_dbfs=-70.0),
        _make_speech_noise(rng, 25.0, rms_dbfs=-38.0),
    ])

    pauses = detect_long_pauses(signal, sample_rate=16_000, min_pause_sec=20.0)

    assert len(pauses) == 1
    assert abs(pauses[0][0] - 25.0) <= 0.5
    assert abs(pauses[0][1] - 65.0) <= 0.5


def test_speech_chunks_from_pauses_adds_padding_and_skips_empty_edges():
    from core.long_pause import speech_chunks_from_pauses

    chunks = speech_chunks_from_pauses(470.0, [(30.0, 330.0), (360.0, 460.0)], pad_sec=0.5)
    assert chunks == [(0.0, 30.5), (329.5, 360.5), (459.5, 470.0)]

    # Leading and trailing silences must not generate empty edge chunks.
    edge_chunks = speech_chunks_from_pauses(100.0, [(0.0, 30.0), (70.0, 100.0)], pad_sec=0.5)
    assert edge_chunks == [(29.5, 70.5)]


# ---------------------------------------------------------------------------
# 2. Chunking & timestamp shifting in _run_transcription_process
# ---------------------------------------------------------------------------


def _install_fake_whisper(monkeypatch, model_factory):
    package = ModuleType("pywhispercpp")
    package.__path__ = []
    model_mod = ModuleType("pywhispercpp.model")
    model_mod.Model = model_factory
    constants_mod = ModuleType("pywhispercpp.constants")
    constants_mod.PARAMS_SCHEMA = {
        "temperature": {"type": float, "default": 0.0},
        "temperature_inc": {"type": float, "default": 0.2},
        "vad": {"type": bool, "default": False},
        "vad_model_path": {"type": str, "default": None},
    }
    monkeypatch.setitem(sys.modules, "pywhispercpp", package)
    monkeypatch.setitem(sys.modules, "pywhispercpp.model", model_mod)
    monkeypatch.setitem(sys.modules, "pywhispercpp.constants", constants_mod)


def test_run_transcription_splits_long_pauses_shifts_timestamps_and_detects_language_once(
    tmp_path, monkeypatch
):
    sys.modules.pop("transcriber", None)
    from transcriber import _run_transcription_process

    rng = np.random.default_rng(2026)
    signal = np.concatenate([
        _make_speech_noise(rng, 20.0),
        _make_background(rng, 40.0, rms_dbfs=-50.0),
        _make_speech_noise(rng, 20.0),
        _make_background(rng, 30.0, rms_dbfs=None),
        _make_speech_noise(rng, 15.0),
    ])
    wav_path = tmp_path / "pauses.wav"
    _write_wav_int16(wav_path, signal)

    detect_calls: list[object] = []
    transcribe_calls: list[dict] = []

    class FakeModel:
        def __init__(self, *args, **kwargs):
            pass

        def auto_detect_language(self, media):
            detect_calls.append(media)
            return (("ru", 0.98), {"ru": 0.98})

        def transcribe(self, media, new_segment_callback=None, **kwargs):
            idx = len(transcribe_calls)
            transcribe_calls.append({"media": media, "kwargs": dict(kwargs)})
            seg = SimpleNamespace(
                t0=100, t1=400, text=f"Фраза номер {idx + 1}.", probability=0.92
            )
            if new_segment_callback:
                new_segment_callback(seg)
            return [seg]

    _install_fake_whisper(monkeypatch, FakeModel)
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))

    messages: queue.Queue = queue.Queue()
    _run_transcription_process(
        str(wav_path), "tiny", "auto", False, 2, False, None, messages,
    )

    events = list(messages.queue)
    result = next(msg[1] for msg in events if msg[0] == "result")

    # Exactly one language auto-detect call on the whole file.
    assert len(detect_calls) == 1
    # Three speech chunks transcribed separately (numpy slices, not the full path).
    assert len(transcribe_calls) == 3
    assert all(isinstance(call["media"], np.ndarray) for call in transcribe_calls)

    # Shifted absolute timestamps and zero segments inside the pauses (20..60 and 80..110).
    assert len(result.segments) == 3
    assert abs(result.segments[0].start - 1.0) <= 0.6
    assert abs(result.segments[0].end - 4.0) <= 0.6
    assert abs(result.segments[1].start - 60.5) <= 0.8
    assert abs(result.segments[1].end - 63.5) <= 0.8
    assert abs(result.segments[2].start - 110.5) <= 0.8
    assert abs(result.segments[2].end - 113.5) <= 0.8
    for seg in result.segments:
        assert not (22.0 <= seg.start <= 58.0)
        assert not (82.0 <= seg.start <= 108.0)

    # Progress percentages are monotonic.
    pcts = [msg[1] for msg in events if msg[0] == "progress"]
    assert pcts == sorted(pcts)


def test_run_transcription_without_long_pauses_uses_single_call(tmp_path, monkeypatch):
    sys.modules.pop("transcriber", None)
    from transcriber import _run_transcription_process

    rng = np.random.default_rng(7)
    wav_path = tmp_path / "continuous.wav"
    _write_wav_int16(wav_path, _make_speech_noise(rng, 25.0))

    transcribe_media: list[object] = []

    class FakeModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, media, new_segment_callback=None, **kwargs):
            transcribe_media.append(media)
            return [SimpleNamespace(t0=50, t1=200, text="Обычная речь.", probability=0.95)]

    _install_fake_whisper(monkeypatch, FakeModel)
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))

    messages: queue.Queue = queue.Queue()
    _run_transcription_process(
        str(wav_path), "tiny", "ru", False, 2, False, None, messages,
    )
    result = next(msg[1] for msg in messages.queue if msg[0] == "result")

    assert transcribe_media == [str(wav_path)]
    assert len(result.segments) == 1
    assert result.segments[0].start == pytest.approx(0.5)


def test_run_transcription_word_timestamps_shifts_word_timings_across_pauses(
    tmp_path, monkeypatch
):
    sys.modules.pop("transcriber", None)
    from transcriber import _run_transcription_process

    rng = np.random.default_rng(11)
    signal = np.concatenate([
        _make_speech_noise(rng, 10.0),
        _make_background(rng, 30.0, rms_dbfs=None),
        _make_speech_noise(rng, 10.0),
    ])
    wav_path = tmp_path / "cut_mode.wav"
    _write_wav_int16(wav_path, signal)

    chunk_index = 0

    class FakeModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, media, new_segment_callback=None, **kwargs):
            nonlocal chunk_index
            chunk_index += 1
            return [
                SimpleNamespace(t0=100, t1=150, text=f" Слово{chunk_index}"),
                SimpleNamespace(t0=160, t1=220, text=" финал."),
            ]

    _install_fake_whisper(monkeypatch, FakeModel)
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))

    messages: queue.Queue = queue.Queue()
    _run_transcription_process(
        str(wav_path), "tiny", "ru", False, 2, False, None, messages,
        word_timestamps=True,
    )
    result = next(msg[1] for msg in messages.queue if msg[0] == "result")

    assert len(result.segments) == 2
    assert len(result.segments[1].words) == 2
    # Second chunk starts near 39.5s (40s pause end minus 0.5s padding).
    assert abs(result.segments[1].words[0].start - 40.5) <= 0.8
    assert abs(result.segments[1].words[1].end - 41.7) <= 0.8


def test_run_transcription_preserves_batch_vad_when_silero_model_exists(
    tmp_path, monkeypatch
):
    sys.modules.pop("transcriber", None)
    from core.model_manifest import MANIFEST, VAD_MODEL_KEY
    from transcriber import _run_transcription_process

    entry = MANIFEST[VAD_MODEL_KEY]
    vad_path = tmp_path / entry.filename
    vad_path.write_bytes(bytes(entry.size_bytes))

    rng = np.random.default_rng(19)
    signal = np.concatenate([
        _make_speech_noise(rng, 10.0),
        _make_background(rng, 30.0, rms_dbfs=None),
        _make_speech_noise(rng, 10.0),
    ])
    wav_path = tmp_path / "with_vad.wav"
    _write_wav_int16(wav_path, signal)

    seen_kwargs: list[dict] = []

    class FakeModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, media, new_segment_callback=None, **kwargs):
            seen_kwargs.append(dict(kwargs))
            idx = len(seen_kwargs)
            return [SimpleNamespace(t0=50, t1=150, text=f"Кусок {idx}.", probability=0.9)]

    _install_fake_whisper(monkeypatch, FakeModel)
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))

    messages: queue.Queue = queue.Queue()
    _run_transcription_process(
        str(wav_path), "tiny", "ru", False, 2, False, None, messages,
        batch_vad=True,
    )
    result = next(msg[1] for msg in messages.queue if msg[0] == "result")

    assert result.vad_applied is True
    assert len(seen_kwargs) == 2
    assert all(kw.get("vad") is True and kw.get("vad_model_path") == str(vad_path) for kw in seen_kwargs)


# ---------------------------------------------------------------------------
# 3. Repetition detector & single-retry guard tests
# ---------------------------------------------------------------------------


def test_repetition_guard_collapses_40_identical_segments_and_retries_once():
    from domain.repetition_guard import guard_repetitions

    segments = [
        Segment(start=0.0, end=2.0, text="Начало записи."),
        *[
            Segment(start=2.0 + i * 2.0, end=4.0 + i * 2.0, text="Одна и та же фраза.")
            for i in range(40)
        ],
        Segment(start=84.0, end=86.0, text="Конец записи."),
    ]

    retry_windows: list[tuple[float, float]] = []

    def retry_still_looping(start: float, end: float) -> list[Segment]:
        retry_windows.append((start, end))
        return [
            Segment(start=start + i * 2.0, end=start + (i + 1) * 2.0, text="Одна и та же фраза!")
            for i in range(10)
        ]

    cleaned, report = guard_repetitions(segments, retry_fn=retry_still_looping)

    assert len(retry_windows) == 1
    assert retry_windows[0] == (2.0, 82.0)
    assert [s.text for s in cleaned] == ["Начало записи.", "Одна и та же фраза!", "Конец записи."]
    assert report.windows_detected == 1
    assert report.windows_retried == 1
    assert report.removed_repeats == 39


def test_repetition_guard_leaves_two_similar_adjacent_phrases_untouched():
    from domain.repetition_guard import guard_repetitions

    segments = [
        Segment(start=0.0, end=2.0, text="Мы обсуждаем план работы."),
        Segment(start=2.1, end=4.0, text="Мы обсуждаем план работы!"),
        Segment(start=4.2, end=6.0, text="Теперь переходим к итогам."),
    ]

    retry_calls = 0

    def retry_should_not_run(start: float, end: float):
        nonlocal retry_calls
        retry_calls += 1
        return []

    cleaned, report = guard_repetitions(segments, retry_fn=retry_should_not_run)

    assert retry_calls == 0
    assert cleaned == segments
    assert report.windows_detected == 0
    assert report.removed_repeats == 0


def test_repetition_guard_handles_intra_segment_ngram_loop():
    from domain.repetition_guard import guard_repetitions

    looped = Segment(start=10.0, end=20.0, text="Вот это поворот. " * 12)
    retry_calls = 0

    def retry_still_looped(start: float, end: float) -> list[Segment]:
        nonlocal retry_calls
        retry_calls += 1
        return [Segment(start=start, end=end, text="Вот это поворот. " * 6)]

    cleaned, report = guard_repetitions([looped], retry_fn=retry_still_looped)

    assert retry_calls == 1
    assert len(cleaned) == 1
    assert cleaned[0].text.strip() == "Вот это поворот."
    assert report.removed_repeats >= 1


def test_repetition_guard_ignores_numbered_items_and_catches_near_duplicates():
    from domain.repetition_guard import guard_repetitions

    numbered = [
        Segment(start=0.0, end=2.0, text="Фраза номер 1."),
        Segment(start=2.0, end=4.0, text="Фраза номер 2."),
        Segment(start=4.0, end=6.0, text="Фраза номер 3."),
        Segment(start=6.0, end=8.0, text="Фраза номер 4."),
    ]
    cleaned_num, rep_num = guard_repetitions(numbered)
    assert cleaned_num == numbered
    assert rep_num.removed_repeats == 0

    near_dups = [
        Segment(start=0.0, end=2.0, text="Подписывайтесь на канал и ставьте лайки."),
        Segment(start=2.0, end=4.0, text="Подписывайтесь на канал и ставьте лайк!"),
        Segment(start=4.0, end=6.0, text="подписывайтесь на канал и ставьте лайки"),
        Segment(start=6.0, end=8.0, text="Подписывайтесь на канал и ставьте лайк."),
    ]
    cleaned_dup, rep_dup = guard_repetitions(near_dups)
    assert len(cleaned_dup) == 1
    assert rep_dup.removed_repeats == 3


def test_run_transcription_retries_loop_with_positive_temperature_and_logs_without_text(
    tmp_path, monkeypatch, caplog
):
    sys.modules.pop("transcriber", None)
    from transcriber import _run_transcription_process

    rng = np.random.default_rng(99)
    wav_path = tmp_path / "loop.wav"
    _write_wav_int16(wav_path, _make_speech_noise(rng, 20.0))

    secret_phrase = "Секретная фраза пользователя."
    transcribe_calls: list[dict] = []

    class FakeModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, media, new_segment_callback=None, **kwargs):
            transcribe_calls.append({"media": media, "kwargs": dict(kwargs)})
            if len(transcribe_calls) == 1:
                return [
                    SimpleNamespace(t0=i * 40, t1=(i + 1) * 40, text=secret_phrase, probability=0.8)
                    for i in range(40)
                ]
            # Retry still repeats -> guard must keep 1 and NOT retry a second time.
            return [
                SimpleNamespace(t0=i * 40, t1=(i + 1) * 40, text=secret_phrase, probability=0.8)
                for i in range(5)
            ]

    _install_fake_whisper(monkeypatch, FakeModel)
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))

    messages: queue.Queue = queue.Queue()
    with caplog.at_level(logging.INFO):
        _run_transcription_process(
            str(wav_path), "tiny", "ru", False, 2, False, None, messages,
        )

    result = next(msg[1] for msg in messages.queue if msg[0] == "result")

    # Initial pass + exactly one retry with temperature > 0.
    assert len(transcribe_calls) == 2
    assert transcribe_calls[1]["kwargs"].get("temperature", 0.0) > 0.0
    assert isinstance(transcribe_calls[1]["media"], np.ndarray)
    assert len(result.segments) == 1
    assert result.removed_repeats == 39

    # Privacy: never log transcript text.
    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "39" in joined_logs
    assert secret_phrase not in joined_logs


def test_short_replies_in_dialogue_are_not_a_loop():
    from domain.repetition_guard import find_repetition_windows

    segs = [Segment(start=i * 2.0, end=i * 2.0 + 1.0, text="Угу.") for i in range(3)]
    assert find_repetition_windows(segs) == []
    loop = [Segment(start=i * 2.0, end=i * 2.0 + 1.0, text="Угу.") for i in range(6)]
    assert find_repetition_windows(loop) != []


def test_run_transcription_drops_subtitle_credit_lines(tmp_path, monkeypatch):
    # Music after a long pause: whisper writes subtitle credits, not speech.
    sys.modules.pop("transcriber", None)
    from transcriber import _run_transcription_process

    rng = np.random.default_rng(11)
    wav_path = tmp_path / "music.wav"
    _write_wav_int16(wav_path, _make_speech_noise(rng, 25.0))

    class FakeModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, media, new_segment_callback=None, **kwargs):
            return [
                SimpleNamespace(t0=50, t1=200, text="Обычная речь.", probability=0.95),
                SimpleNamespace(t0=200, t1=400, text="Субтитры создавал DimaTorzok", probability=0.5),
            ]

    _install_fake_whisper(monkeypatch, FakeModel)
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))

    messages: queue.Queue = queue.Queue()
    _run_transcription_process(str(wav_path), "tiny", "ru", False, 2, False, None, messages)
    result = next(msg[1] for msg in messages.queue if msg[0] == "result")

    assert [s.text for s in result.segments] == ["Обычная речь."]


def test_every_non_16k_wav_input_is_converted_before_pause_detection(tmp_path):
    # Pause detection reads only 16 kHz 16-bit WAV: an MP3 handed straight to
    # pywhispercpp skipped it silently (2-hour MP3 with a 5-minute pause).
    sys.modules.pop("transcriber", None)
    from transcriber import _needs_wav_conversion

    ok = tmp_path / "ok.wav"
    _write_wav_int16(ok, np.zeros(16000, dtype=np.float32))
    hi = tmp_path / "hi.wav"
    with wave.open(str(hi), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x00" * 2 * 44100)

    assert _needs_wav_conversion(str(tmp_path / "talk.mp3")) is True
    assert _needs_wav_conversion(str(tmp_path / "talk.MP3")) is True
    assert _needs_wav_conversion(str(tmp_path / "clip.m4a")) is True
    assert _needs_wav_conversion(str(hi)) is True
    assert _needs_wav_conversion(str(ok)) is False
