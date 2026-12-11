"""Automatic engine choice: GigaAM v4 for Russian speech, Whisper otherwise."""

from __future__ import annotations

import json
import queue
import sys
import wave

import pytest

from domain.transcription import Segment


def _wav(tmp_path, seconds: float = 3.0):
    import numpy as np

    path = tmp_path / "speech.wav"
    t = np.arange(int(16000 * seconds)) / 16000
    pcm = (0.3 * np.sin(2 * np.pi * 220 * t) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(pcm.tobytes())
    return path


@pytest.fixture
def gigaam_on_disk(monkeypatch):
    """Toggle whether the GigaAM v4 model counts as downloaded."""
    import core.asr_engines as asr

    state = {"present": True}
    real = asr.has_local_model

    def fake(model_name, *, asr_engine=asr.ASR_ENGINE_WHISPER, **kw):
        if asr_engine == asr.ASR_ENGINE_GIGAAM_V4:
            return state["present"]
        return real(model_name, asr_engine=asr_engine, **kw)

    monkeypatch.setattr(asr, "has_local_model", fake)
    return state


class TestSelectBackendAuto:
    def test_explicit_russian_uses_gigaam_when_downloaded(self, gigaam_on_disk):
        from core.asr_engines import select_backend

        assert select_backend("auto", language="ru") == ("gigaam-v4", [])

    def test_explicit_russian_without_model_falls_back_with_notice(self, gigaam_on_disk):
        from core.asr_engines import GIGAAM_AUTO_MODEL_MISSING_MESSAGE, select_backend

        gigaam_on_disk["present"] = False
        assert select_backend("auto", language="ru") == ("whisper.cpp", [GIGAAM_AUTO_MODEL_MISSING_MESSAGE])

    @pytest.mark.parametrize("lang", ["auto", "en", "es", "de"])
    def test_other_languages_and_auto_start_on_whisper_silently(self, gigaam_on_disk, lang):
        from core.asr_engines import select_backend

        assert select_backend("auto", language=lang) == ("whisper.cpp", [])

    def test_translation_stays_on_whisper(self, gigaam_on_disk):
        from core.asr_engines import select_backend

        assert select_backend("auto", language="ru", translate=True) == ("whisper.cpp", [])


@pytest.mark.parametrize(
    ("engine", "lang", "conf", "uncertain", "translate", "expected"),
    [
        ("auto", "ru", 0.9, False, False, True),
        ("auto", "RU", 0.65, False, False, True),
        ("auto", "ru", 0.5, False, False, False),   # below _LANGUAGE_CONFIDENCE_MIN
        ("auto", "ru", 0.9, True, False, False),    # detector unsure
        ("auto", "ru", float("nan"), False, False, False),
        ("auto", "ru", 0.9, False, True, False),    # translation
        ("auto", "en", 0.99, False, False, False),  # English stays on Whisper
        ("whisper", "ru", 0.99, False, False, False),
        ("gigaam-v4", "ru", 0.99, False, False, False),
    ],
)
def test_auto_prefers_gigaam(engine, lang, conf, uncertain, translate, expected):
    from core.asr_engines import auto_prefers_gigaam

    assert auto_prefers_gigaam(engine, lang, conf, uncertain, translate=translate) is expected


class _FakeWhisper:
    name = "whisper.cpp"
    model_id = "large-v3-turbo"
    vad_applied = False

    def __init__(self, detected=("ru", 0.95, False)):
        self.detected = detected

    def detect_language(self, audio_path, *, language_windows=False):
        return self.detected

    def transcribe_slice(self, samples, *, language, **kwargs):
        return [Segment(start=0.5, end=2.0, text=f"whisper {language}")]


class _FakeGigaam:
    name = "gigaam-v4"
    model_id = "gigaam-v4-e2e-rnnt"
    vad_applied = False

    def __init__(self, detected=("ru", 0.95, False)):
        self.detected = detected

    def detect_language(self, audio_path, *, language_windows=False):
        return self.detected

    def transcribe_slice(self, samples, *, language, **kwargs):
        return [Segment(start=0.5, end=2.0, text=f"gigaam {language}")]


def _run(tmp_path, monkeypatch, *, engine, language, whisper, gigaam_factory, translate=False):
    sys.modules.pop("transcriber", None)
    import core.asr_engines as asr
    from transcriber import _run_transcription_process

    monkeypatch.setattr(asr, "create_whisper_cpp_engine", lambda **_kw: whisper)
    monkeypatch.setattr(asr, "create_gigaam_v4_engine", gigaam_factory)
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))
    q: queue.Queue = queue.Queue()
    _run_transcription_process(
        str(_wav(tmp_path)), "large-v3-turbo", language, translate, 2, False, None, q, asr_engine=engine,
    )
    events = list(q.queue)
    errors = [e for e in events if e[0] in ("error", "missing_models")]
    assert not errors, errors
    result = next(e[1] for e in events if e[0] == "result")
    return result, [e[2] for e in events if e[0] == "progress"]


def test_auto_detected_russian_switches_to_gigaam(tmp_path, monkeypatch, gigaam_on_disk):
    import core.asr_engines as asr

    result, progress = _run(
        tmp_path, monkeypatch, engine="auto", language="auto",
        whisper=_FakeWhisper(("ru", 0.97, False)), gigaam_factory=lambda **_kw: _FakeGigaam(),
    )
    assert result.engine == "gigaam-v4"
    assert result.language == "ru"
    assert result.segments[0].text == "gigaam ru"
    assert asr.GIGAAM_AUTO_SELECTED_MESSAGE in progress


def test_auto_detected_spanish_stays_on_whisper(tmp_path, monkeypatch, gigaam_on_disk):
    def no_gigaam(**_kw):
        raise AssertionError("GigaAM must not load for Spanish")

    result, progress = _run(
        tmp_path, monkeypatch, engine="auto", language="auto",
        whisper=_FakeWhisper(("es", 0.97, False)), gigaam_factory=no_gigaam,
    )
    assert result.engine == "whisper.cpp"
    assert result.language == "es"


def test_auto_uncertain_russian_stays_on_whisper(tmp_path, monkeypatch, gigaam_on_disk):
    def no_gigaam(**_kw):
        raise AssertionError("GigaAM must not load on a doubtful detection")

    result, _ = _run(
        tmp_path, monkeypatch, engine="auto", language="auto",
        whisper=_FakeWhisper(("ru", 0.4, True)), gigaam_factory=no_gigaam,
    )
    assert result.engine == "whisper.cpp"


def test_auto_russian_without_model_tells_the_user(tmp_path, monkeypatch, gigaam_on_disk):
    import core.asr_engines as asr

    gigaam_on_disk["present"] = False

    def no_gigaam(**_kw):
        raise AssertionError("GigaAM is not on disk")

    result, progress = _run(
        tmp_path, monkeypatch, engine="auto", language="auto",
        whisper=_FakeWhisper(("ru", 0.97, False)), gigaam_factory=no_gigaam,
    )
    assert result.engine == "whisper.cpp"
    assert asr.GIGAAM_AUTO_MODEL_MISSING_MESSAGE in progress


def test_auto_gigaam_load_failure_falls_back_to_whisper(tmp_path, monkeypatch, gigaam_on_disk):
    import core.asr_engines as asr

    def broken(**_kw):
        raise RuntimeError("onnxruntime missing")

    result, progress = _run(
        tmp_path, monkeypatch, engine="auto", language="auto",
        whisper=_FakeWhisper(("ru", 0.97, False)), gigaam_factory=broken,
    )
    assert result.engine == "whisper.cpp"
    assert asr.GIGAAM_FALLBACK_UNAVAILABLE_MESSAGE in progress


def test_auto_explicit_russian_goes_straight_to_gigaam(tmp_path, monkeypatch, gigaam_on_disk):
    result, _ = _run(
        tmp_path, monkeypatch, engine="auto", language="ru",
        whisper=_FakeWhisper(), gigaam_factory=lambda **_kw: _FakeGigaam(),
    )
    assert result.engine == "gigaam-v4"


def test_auto_translation_stays_on_whisper(tmp_path, monkeypatch, gigaam_on_disk):
    def no_gigaam(**_kw):
        raise AssertionError("GigaAM cannot translate")

    result, _ = _run(
        tmp_path, monkeypatch, engine="auto", language="auto", translate=True,
        whisper=_FakeWhisper(("ru", 0.97, False)), gigaam_factory=no_gigaam,
    )
    assert result.engine == "whisper.cpp"


def test_explicit_gigaam_doubtful_latin_probe_goes_to_whisper(tmp_path, monkeypatch, gigaam_on_disk):
    """Without Whisper weights GigaAM's script probe calls Spanish "en", uncertain."""
    import core.asr_engines as asr

    result, progress = _run(
        tmp_path, monkeypatch, engine="gigaam-v4", language="auto",
        whisper=_FakeWhisper(), gigaam_factory=lambda **_kw: _FakeGigaam(("en", 0.9, True)),
    )
    assert result.engine == "whisper.cpp"
    assert asr.GIGAAM_FALLBACK_LANG_MESSAGE in progress


def test_explicit_gigaam_confident_english_stays_on_gigaam(tmp_path, monkeypatch, gigaam_on_disk):
    result, _ = _run(
        tmp_path, monkeypatch, engine="gigaam-v4", language="auto",
        whisper=_FakeWhisper(), gigaam_factory=lambda **_kw: _FakeGigaam(("en", 0.95, False)),
    )
    assert result.engine == "gigaam-v4"


def test_gigaam_script_probe_marks_latin_text_uncertain():
    from core.asr_engines import _infer_ru_or_en_from_text

    assert _infer_ru_or_en_from_text("Hola, ¿qué tal?")[0] == "en"  # the probe can't tell es from en


@pytest.mark.parametrize(
    ("saved", "expected"),
    [
        ({"asr_engine": "whisper"}, "auto"),                          # pre-auto default migrates
        ({"asr_engine": "whisper", "schema_version": 1}, "auto"),
        ({"asr_engine": "whisper", "schema_version": 2}, "whisper"),  # chosen after auto existed
        ({"asr_engine": "gigaam-v4", "schema_version": 1}, "gigaam-v4"),
        ({"asr_engine": "cohere-t2"}, "cohere-t2"),
        ({}, "auto"),
    ],
)
def test_config_migrates_old_whisper_default_to_auto(tmp_path, monkeypatch, saved, expected):
    import config

    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    (tmp_path / "config.json").write_text(json.dumps(saved), encoding="utf-8")
    cfg = config.Config.load()
    assert cfg.asr_engine == expected
    assert cfg.validate() == []


def test_auto_progress_messages_are_translated():
    from core import asr_engines, i18n
    from ui.transcription_progress import localized_progress

    for lang in ("en", "ru"):
        i18n.load_locale(lang)
        for msg in (asr_engines.GIGAAM_AUTO_MODEL_MISSING_MESSAGE, asr_engines.GIGAAM_AUTO_SELECTED_MESSAGE):
            assert localized_progress(msg) != msg


@pytest.mark.parametrize(
    ("cfg_engine", "language", "present", "expected"),
    [
        ("auto", "ru", True, "gigaam-v4"),
        ("auto", "ru", False, "whisper"),
        ("auto", "en", True, "whisper"),
        ("cohere-t2", "ru", True, "whisper"),
        ("gigaam", "ru", True, "gigaam"),
    ],
)
def test_llm_package_maps_config_engine(gigaam_on_disk, cfg_engine, language, present, expected):
    from tools.llm_package import _engine_from_config

    gigaam_on_disk["present"] = present
    assert _engine_from_config(cfg_engine, language) == expected
