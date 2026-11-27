"""Hallucination filter and the pipeline on a track with long pauses."""

from __future__ import annotations

import math
import shutil
import struct
import wave
from pathlib import Path

import pytest

from domain.hallucination import collapse_loops, filter_segments, is_credit_line
from domain.transcription import Segment


@pytest.mark.parametrize("text", [
    "Корректор А.Семкин",
    "Корректор А. Егорова",
    "Субтитры сделал DimaTorzok",
    "Добавил субтитры DimaTorzok",
    "Продолжение следует...",
    "Субтитры создавались сообществом Amara.org",
    "Спасибо за просмотр!",
])
def test_credit_lines_are_detected(text):
    assert is_credit_line(text)


@pytest.mark.parametrize("text", [
    "Корректор нужен нам на проект, давай найдём",
    "Продолжение следует обсудить в четверг с Романом и командой",
    "Спасибо.",
    "",
])
def test_real_speech_is_not_a_credit_line(text):
    assert not is_credit_line(text)


def test_loop_of_a_phrase_collapses_to_one_copy():
    text = "И вот это главное. " + "Корректор А.Семкин " * 20 + "дальше"
    out, n = collapse_loops(text)
    assert n == 1
    assert out.count("Семкин") == 1
    assert out.startswith("И вот это главное.") and out.endswith("дальше")


def test_short_real_repeats_survive():
    assert collapse_loops("да, да, да, конечно") == ("да, да, да, конечно", 0)
    assert collapse_loops("нет нет нет нет")[1] == 0
    assert collapse_loops("нет " * 6)[1] == 1


def test_two_word_phrase_repeated_three_times_collapses():
    out, n = collapse_loops("ну вот ну вот ну вот и всё")
    assert n == 1
    assert out == "ну вот и всё"


def test_filter_drops_credit_silence_and_repeats():
    speech = [(0.0, 10.0), (70.0, 80.0)]
    segments = [
        Segment(1.0, 5.0, "Добрый день, начинаем встречу."),
        Segment(20.0, 28.0, "Корректор А.Семкин"),                # credit on silence
        Segment(35.0, 45.0, "Какой-то текст посреди тишины."),    # text on silence
        Segment(71.0, 75.0, "Повтор одной и той же фразы."),
        Segment(75.0, 79.0, "Повтор одной и той же фразы."),      # loop across segments
        Segment(79.0, 80.0, "Да."),
        Segment(79.5, 80.0, "Да."),                               # short repeat is speech
    ]
    kept, report = filter_segments(segments, speech)
    assert [s.text for s in kept] == [
        "Добрый день, начинаем встречу.", "Повтор одной и той же фразы.", "Да.", "Да.",
    ]
    assert report.dropped_credit == 1
    assert report.dropped_silence == 1
    assert report.dropped_repeat_segments == 1
    assert report.as_dict()["examples"]


def test_filter_without_vad_keeps_text_on_silence():
    kept, report = filter_segments([Segment(35.0, 45.0, "Обычная фраза.")], None)
    assert len(kept) == 1 and report.dropped_silence == 0


# ---------------------------------------------------------------------------
# Pipeline on a synthetic Zoom folder whose tracks have minute-long pauses
# ---------------------------------------------------------------------------

def _write_track(path: Path, bursts, duration: float, rate: int = 16000) -> None:
    """Mono int16 WAV: a 300 Hz tone in each (start, end) burst, silence elsewhere."""
    frames = bytearray()
    for i in range(int(duration * rate)):
        t = i / rate
        loud = any(s <= t < e for s, e in bursts)
        value = int(12000 * math.sin(2 * math.pi * 300 * t)) if loud else 0
        frames += struct.pack("<h", value)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(frames))


def test_pipeline_on_tracks_with_long_pauses(tmp_path, monkeypatch):
    import recording_pipeline as rp

    root = tmp_path / "2026-11-27 13.14.07 Meeting"
    tracks = root / "Audio Record"
    tracks.mkdir(parents=True)
    (root / "recording.conf").write_text('{"magic_number":"965228236","items":[]}', encoding="utf-8")
    _write_track(tracks / "audioDen21965228236.wav", [(1.0, 4.0), (95.0, 98.0)], 120.0)
    _write_track(tracks / "audioТонкиеМа11965228236.wav", [(40.0, 44.0)], 120.0)

    def fake_convert(path: str) -> str:
        out = tmp_path / (Path(path).stem + ".conv.wav")
        shutil.copy(path, out)
        return str(out)

    calls = []

    def fake_whisper(pcm, windows, options, tmp_dir, tag, is_cancelled=None, on_progress=None):
        # Every window must stay well inside the track and skip the long pauses.
        calls.append((tag, list(windows)))
        out = []
        for start, end in windows:
            out.append(Segment(start + 0.1, end - 0.1, f"Реплика {tag} в {start:.0f}."))
        # What whisper invents on a silent stretch, and a loop:
        if tag == "track_1":
            out.append(Segment(50.0, 58.0, "Корректор А.Семкин"))
            out.append(Segment(60.0, 70.0, "Спасибо за внимание. " * 12))
        return out

    monkeypatch.setattr(rp, "convert_to_wav", fake_convert)
    monkeypatch.setattr(rp, "find_silero_vad", lambda explicit="": None)
    monkeypatch.setattr(rp, "transcribe_windows_whisper", fake_whisper)

    run = rp.run_pipeline(root, rp.PipelineOptions(engine="whisper", speaker_names={"ТонкиеМа": "Роман"}))

    assert run.kind == "zoom_multitrack" and run.vad_backend == "energy"
    windows = dict(calls)
    # Long silences are never sent to the engine.
    for spans in windows.values():
        assert sum(e - s for s, e in spans) < 15.0
    assert all(not (10.0 < s < 90.0) for s, _ in windows["track_1"])
    names = {run.result.speaker_label(s.speaker) for s in run.result.segments}
    assert names == {"Den", "Роман"}
    texts = " ".join(s.text for s in run.result.segments)
    assert "Семкин" not in texts and "Спасибо за внимание" not in texts
    assert run.filters.dropped_credit + run.filters.dropped_silence >= 2
    starts = [s.start for s in run.result.segments]
    assert starts == sorted(starts)
