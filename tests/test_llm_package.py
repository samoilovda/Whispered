"""LLM package: windows, rendering, files, project terms, frames, GigaAM words."""

from __future__ import annotations

import json

import pytest

from domain.llm_package import (
    UNSURE_CLOSE,
    UNSURE_OPEN,
    Frame,
    PackageInput,
    SpeakerInfo,
    format_ts,
    frame_filename,
    interpolate_words,
    marked_text,
    parse_speaker_overrides,
    render_json,
    render_markdown,
)
from domain.speech_windows import WindowPlan, expand_intervals, overlap_seconds, plan_windows
from domain.transcription import ScoredWord, Segment, TranscriptionResult


# --- windows ---------------------------------------------------------------

def test_plan_windows_keeps_short_pauses_and_splits_on_long_ones():
    speech = [(10.0, 12.0), (12.8, 15.0), (60.0, 61.0)]
    windows = plan_windows(speech, 100.0, WindowPlan(pad=0.3, merge_gap=1.5, max_window=28.0))
    assert windows == [(pytest.approx(9.7), pytest.approx(15.3)), (pytest.approx(59.7), pytest.approx(61.3))]


def test_plan_windows_respects_max_window_and_never_overlaps():
    speech = [(float(i), i + 0.9) for i in range(0, 100)]  # 100 s of chatter, 0.1 s gaps
    windows = plan_windows(speech, 100.0, WindowPlan(max_window=28.0))
    assert all(e - s <= 28.0 + 1e-6 for s, e in windows)
    assert all(a[1] <= b[0] + 1e-9 for a, b in zip(windows, windows[1:]))
    assert windows[0][0] == 0.0 and windows[-1][1] <= 100.0


def test_plan_windows_drops_blips_and_clips_to_duration():
    assert plan_windows([(5.0, 5.1)], 10.0) == []
    assert plan_windows([(9.5, 10.0)], 10.0)[-1][1] == 10.0


def test_expand_and_overlap():
    merged = expand_intervals([(1.0, 2.0), (3.5, 4.0)], 1.0)
    assert merged == [(0.0, 5.0)]
    assert overlap_seconds(1.5, 3.5, [(1.0, 2.0), (3.0, 4.0)]) == pytest.approx(1.0)


# --- rendering ---------------------------------------------------------------

def _result():
    segs = [
        Segment(2.0, 6.0, "Привет, начинаем.", speaker="track_1", confidence=0.95),
        Segment(6.5, 9.0, "Смотри на экран.", speaker="track_1", confidence=0.9),
        Segment(10.0, 14.0, "Это лендинг курса.", speaker="track_2", words=[
            ScoredWord(10.0, 10.5, "Это", 0.9),
            ScoredWord(10.5, 11.5, "лендинг", 0.3),
            ScoredWord(11.5, 12.5, "курса.", 0.95),
        ]),
        Segment(70.0, 72.0, "Не расслышал.", speaker="track_1", confidence=0.4),
    ]
    return TranscriptionResult(segments=segs, language="ru", duration=75.0,
                               speaker_names={"track_1": "Den", "track_2": "ТонкиеМа"})


def _pkg(frames=()):
    return PackageInput(
        title="Встреча 27.11", result=_result(),
        speakers=[SpeakerInfo("track_1", "Денис", "Den", "a.m4a"), SpeakerInfo("track_2", "Роман", "ТонкиеМа", "b.m4a")],
        frames=list(frames), source_summary="Zoom", engine_summary="test",
    )


def test_markdown_lines_have_time_name_and_paragraphs():
    md = render_markdown(_pkg())
    assert md.startswith("# Встреча 27.11\n")
    assert "[00:02] Денис: Привет, начинаем. Смотри на экран." in md
    assert f"[00:10] Роман: Это {UNSURE_OPEN}лендинг{UNSURE_CLOSE} курса." in md
    assert f"[01:10] Денис: {UNSURE_OPEN}Не расслышал.{UNSURE_CLOSE}" in md


def test_markdown_links_frames_before_the_paragraph_they_belong_to():
    frames = [Frame(8.0, "frames/0001_00-08.jpg"), Frame(74.0, "frames/0002_01-14.jpg")]
    md = render_markdown(_pkg(frames))
    first = md.index("![Экран 00:08](frames/0001_00-08.jpg)")
    assert first < md.index("[00:02] Денис:")
    assert md.index("[01:10] Денис:") < md.index("![Экран 01:14]")


def test_json_has_words_speakers_and_timing_source():
    data = render_json(_pkg([Frame(8.0, "frames/0001_00-08.jpg")]))
    assert data["schema"] == "whispered.llm_package.transcript/1"
    assert [s["name"] for s in data["speakers"]] == ["Денис", "Роман"]
    first, third = data["segments"][0], data["segments"][2]
    assert first["word_timing"] == "interpolated" and first["speaker_name"] == "Денис"
    assert [w["text"] for w in first["words"]] == ["Привет,", "начинаем."]
    assert first["words"][-1]["end"] == pytest.approx(6.0)
    assert third["word_timing"] == "model" and third["unsure"] is True
    assert third["words"][1] == {"text": "лендинг", "start": 10.5, "end": 11.5, "confidence": 0.3}
    assert data["segments"][3]["unsure"] is True
    assert data["frames"] == [{"time": 8.0, "file": "frames/0001_00-08.jpg"}]
    json.dumps(data, ensure_ascii=False)


def test_helpers():
    assert format_ts(65.4) == "01:05"
    assert format_ts(3725, with_hours=True) == "1:02:05"
    assert frame_filename(7, 725.0) == "0007_12-05.jpg"
    assert frame_filename(1, 3725.0) == "0001_1-02-05.jpg"
    words = interpolate_words(Segment(0.0, 2.0, "раз два", confidence=0.8))
    assert words[0].end == pytest.approx(words[1].start) and words[1].confidence == 0.8
    assert marked_text(Segment(0, 1, "ok", confidence=None)) == "ok"
    assert parse_speaker_overrides(["ТонкиеМа=Роман", " Den = Денис "]) == {"ТонкиеМа": "Роман", "Den": "Денис"}
    with pytest.raises(ValueError):
        parse_speaker_overrides(["Роман"])


def test_write_package_and_speaker_file(tmp_path):
    from application.llm_package import read_speaker_names, write_package, write_speaker_names

    files = write_package(tmp_path / "pkg", _pkg(), {"engine": {"name": "test"}})
    meta = json.loads(files.meta_json.read_text(encoding="utf-8"))
    assert meta["schema"] == "whispered.llm_package.meta/1"
    assert meta["engine"] == {"name": "test"} and meta["files"]["transcript_md"] == "transcript.md"
    assert json.loads(files.transcript_json.read_text(encoding="utf-8"))["segments"]
    assert "Роман" in files.transcript_md.read_text(encoding="utf-8")
    write_speaker_names(files.root, {"ТонкиеМа": "Роман"})
    assert read_speaker_names(files.root) == {"ТонкиеМа": "Роман"}
    (files.root / "speakers.json").write_text("not json", encoding="utf-8")
    assert read_speaker_names(files.root) == {}


# --- project terms -------------------------------------------------------------

_GLOSSARY = """intro
## Другое
- кот | кошак
## Проекты и сервисы
<!-- comment -->
- Flowlu | флоулу, флоу лу | CRM
- Hermes | гермес, гермеса | сервер
- Madrid | | сервер
"""


def test_whisper_prompt_and_term_fixes():
    from core.asr_terms import fix_terms, project_entries, whisper_prompt

    assert [e.term for e in project_entries(_GLOSSARY)] == ["Flowlu", "Hermes", "Madrid"]
    prompt = whisper_prompt(_GLOSSARY)
    assert prompt is not None and prompt.endswith("Flowlu, Hermes, Madrid.")
    text, n = fix_terms("Положили во Флоу Лу, а гермеса нет. Кошак и гермесовский.", _GLOSSARY)
    assert text == "Положили во Flowlu, а Hermes нет. Кошак и гермесовский."
    assert n == 2
    assert whisper_prompt("## Другое\n- кот") is None


def test_real_glossary_has_project_section():
    from core.asr_terms import project_entries

    terms = {e.term for e in project_entries()}
    assert {"Flowlu", "Эталон", "Hermes", "Clarus", "Creatio", "Madrid", "Kinescope",
            "CrystalFields", "Akadal"} <= terms


# --- frames --------------------------------------------------------------------

def test_frame_selection_uses_change_since_last_kept_frame():
    from core.scene_frames import FrameParams, select_moments

    still = bytes([100] * 100)
    small = bytes([104] * 100)    # 1.6 % change: below threshold each step...
    moved = bytes([108] * 100)    # ...but 3.1 % from the last kept frame
    thumbs = [still, still, small, moved, moved, bytes([200] * 100)]
    params = FrameParams(threshold=0.02, min_gap=0.0)
    assert select_moments(thumbs, 2.0, params) == [0.0, 6.0, 10.0]
    assert select_moments(thumbs, 2.0, FrameParams(threshold=0.02, min_gap=5.0)) == [0.0, 6.0]
    many = [bytes([i * 2 % 256] * 10) for i in range(50)]
    assert len(select_moments(many, 1.0, FrameParams(threshold=0.0, min_gap=0.0, max_frames=7))) == 7


# --- GigaAM tokens → words -------------------------------------------------------

def test_tokens_to_words_joins_bpe_and_punctuation():
    import math

    from core.onnx_speech import tokens_to_words

    tokens = [" Так", ",", " с", "вер", "ху", " Flow", "lu", "."]
    times = [0.0, 0.2, 0.4, 0.5, 0.6, 1.0, 1.1, 1.3]
    logp = [math.log(0.9), 0.0, math.log(0.8), math.log(0.8), math.log(0.8), math.log(0.2), math.log(0.2), 0.0]
    words = tokens_to_words(tokens, times, logp, offset=100.0, window_end=102.0)
    assert [w.text for w in words] == ["Так,", "сверху", "Flowlu."]
    assert words[0].start == pytest.approx(100.0) and words[0].end == pytest.approx(100.4)
    assert words[1].confidence == pytest.approx(0.8)
    assert words[2].confidence == pytest.approx(0.2)
    assert words[2].end <= 102.0


def test_term_fixes_cover_hyphenated_forms_and_word_lists():
    from core.asr_terms import fix_terms
    from recording_pipeline import apply_term_fixes

    assert fix_terms("через бот-гермес", _GLOSSARY)[0] == "через бот-Hermes"
    seg = Segment(1.0, 2.0, "Загрузили на гермес.", words=[
        ScoredWord(1.0, 1.4, "Загрузили", 0.9), ScoredWord(1.4, 1.5, "на", 0.9),
        ScoredWord(1.5, 2.0, "гермес.", 0.2)])
    fixed, n = apply_term_fixes([seg, Segment(3.0, 4.0, "без терминов")])
    assert n == 1
    assert fixed[0].text == "Загрузили на Hermes." and fixed[0].words[2].text == "Hermes."
    assert fixed[1].text == "без терминов"
    # A fully confident GigaAM segment renders its (fixed) text, not its words.
    assert marked_text(Segment(0, 1, "Ок, Hermes.", words=[ScoredWord(0, 1, "гермес", 0.9)])) == "Ок, Hermes."
