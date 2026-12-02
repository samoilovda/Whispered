"""Tests for unified ASR engine contract, selection, fallbacks, shared guards,
history provenance, and model manifest entries (no real models, all stubbed).
"""

from __future__ import annotations

import hashlib
import queue
import sys
import wave
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from domain.transcription import Segment, TranscriptionResult, Word


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_speech_noise(
    rng: np.random.Generator, seconds: float, rate: int = 16_000, rms_dbfs: float = -18.0
) -> np.ndarray:
    n = int(round(seconds * rate))
    raw = rng.standard_normal(n).astype(np.float64)
    t = np.arange(n, dtype=np.float64) / rate
    envelope = 0.55 + 0.45 * np.sin(2.0 * np.pi * 3.0 * t)
    sig = raw * envelope
    target_rms = 10.0 ** (rms_dbfs / 20.0)
    current_rms = float(np.sqrt(np.mean(sig * sig))) or 1.0
    sig = np.clip(sig * (target_rms / current_rms), -0.99, 0.99)
    return (sig * 32767.0).astype(np.int16)


def _write_wav_int16(path: Path, samples: np.ndarray, rate: int = 16_000) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples.astype("<i2").tobytes())


def _make_pause_wav(tmp_path: Path, name: str = "with_pause.wav") -> Path:
    rng = np.random.default_rng(2026)
    signal = np.concatenate([
        _make_speech_noise(rng, 12.0),
        np.zeros(30 * 16_000, dtype=np.int16),
        _make_speech_noise(rng, 12.0),
    ])
    wav_path = tmp_path / name
    _write_wav_int16(wav_path, signal)
    return wav_path


def _make_continuous_wav(tmp_path: Path, name: str = "cont.wav", seconds: float = 12.0) -> Path:
    rng = np.random.default_rng(77)
    wav_path = tmp_path / name
    _write_wav_int16(wav_path, _make_speech_noise(rng, seconds))
    return wav_path


def _install_fake_whisper_cpp(monkeypatch, model_factory):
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


# ---------------------------------------------------------------------------
# 1. Engine selection by setting and platform
# ---------------------------------------------------------------------------


class TestEngineSelection:
    def test_whisper_engine_always_uses_whisper_cpp(self):
        from core.asr_engines import select_backend

        backend, notices = select_backend("whisper", language="ru", translate=False)
        assert backend == "whisper.cpp"
        assert notices == []

    @pytest.mark.parametrize("lang", ["ru", "en", "auto"])
    def test_gigaam_v4_selected_for_supported_languages(self, lang):
        from core.asr_engines import select_backend

        backend, notices = select_backend("gigaam-v4", language=lang, translate=False)
        assert backend == "gigaam-v4"
        assert notices == []

    @pytest.mark.parametrize("lang", ["de", "fr"])
    def test_gigaam_v4_non_ru_en_falls_back_to_whisper_with_notice(self, lang):
        from core.asr_engines import GIGAAM_FALLBACK_LANG_MESSAGE, select_backend

        backend, notices = select_backend("gigaam-v4", language=lang, translate=False)
        assert backend == "whisper.cpp"
        assert GIGAAM_FALLBACK_LANG_MESSAGE in notices

    def test_gigaam_v4_translate_falls_back_to_whisper_with_notice(self):
        from core.asr_engines import GIGAAM_FALLBACK_TRANSLATE_MESSAGE, select_backend

        backend, notices = select_backend("gigaam-v4", language="ru", translate=True)
        assert backend == "whisper.cpp"
        assert GIGAAM_FALLBACK_TRANSLATE_MESSAGE in notices


# ---------------------------------------------------------------------------
# 2. Fallback paths in _run_transcription_process
# ---------------------------------------------------------------------------


def test_gigaam_auto_detect_non_ru_en_switches_to_whisper_with_notice(
    tmp_path, monkeypatch
):
    sys.modules.pop("transcriber", None)
    import core.asr_engines as asr_engines
    from transcriber import _run_transcription_process

    wav_path = _make_continuous_wav(tmp_path)

    class FakeGigaamEngine:
        name = "gigaam-v4"
        model_id = "gigaam-v4-e2e-rnnt"
        vad_applied = False

        def detect_language(self, audio_path, *, language_windows=False):
            return ("de", 0.95, False)

        def transcribe_slice(self, *args, **kwargs):
            raise AssertionError("GigaAM must not transcribe German audio")

    class FakeWhisperEngine:
        name = "whisper.cpp"
        model_id = "large-v3-turbo"
        vad_applied = False

        def detect_language(self, audio_path, *, language_windows=False):
            return ("de", 0.95, False)

        def transcribe_slice(self, samples, *, language, **kwargs):
            assert language == "de"
            return [Segment(start=0.5, end=2.0, text="Guten Tag.")]

    monkeypatch.setattr(asr_engines, "create_gigaam_v4_engine", lambda **_kw: FakeGigaamEngine())
    monkeypatch.setattr(asr_engines, "create_whisper_cpp_engine", lambda **_kw: FakeWhisperEngine())
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))

    messages: queue.Queue = queue.Queue()
    _run_transcription_process(
        str(wav_path), "large-v3-turbo", "auto", False, 2, False, None, messages,
        asr_engine="gigaam-v4",
    )

    events = list(messages.queue)
    result = next(msg[1] for msg in events if msg[0] == "result")
    progress_msgs = [msg[2] for msg in events if msg[0] == "progress"]

    assert result.engine == "whisper.cpp"
    assert result.language == "de"
    assert [s.text for s in result.segments] == ["Guten Tag."]
    assert asr_engines.GIGAAM_FALLBACK_LANG_MESSAGE in progress_msgs


def test_gigaam_explicit_non_ru_en_and_translate_fallback_to_whisper(tmp_path, monkeypatch):
    sys.modules.pop("transcriber", None)
    import core.asr_engines as asr_engines
    from transcriber import _run_transcription_process

    wav_path = _make_continuous_wav(tmp_path)

    def fail_if_gigaam_loaded(**_kw):
        raise AssertionError("GigaAM should not be loaded for unsupported language or translate")

    class FakeWhisperEngine:
        name = "whisper.cpp"
        model_id = "large-v3-turbo"
        vad_applied = False

        def transcribe_slice(self, samples, *, language, translate=False, **kwargs):
            return [Segment(start=0.5, end=2.0, text=f"lang={language} tr={translate}")]

    monkeypatch.setattr(asr_engines, "create_gigaam_v4_engine", fail_if_gigaam_loaded)
    monkeypatch.setattr(asr_engines, "create_whisper_cpp_engine", lambda **_kw: FakeWhisperEngine())
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))

    # Non-ru/en explicit language
    q1: queue.Queue = queue.Queue()
    _run_transcription_process(
        str(wav_path), "large-v3-turbo", "es", False, 2, False, None, q1,
        asr_engine="gigaam-v4",
    )
    events1 = list(q1.queue)
    res1 = next(m[1] for m in events1 if m[0] == "result")
    assert res1.engine == "whisper.cpp"
    assert asr_engines.GIGAAM_FALLBACK_LANG_MESSAGE in [m[2] for m in events1 if m[0] == "progress"]

    # Translate=True with ru
    q2: queue.Queue = queue.Queue()
    _run_transcription_process(
        str(wav_path), "large-v3-turbo", "ru", True, 2, False, None, q2,
        asr_engine="gigaam-v4",
    )
    events2 = list(q2.queue)
    res2 = next(m[1] for m in events2 if m[0] == "result")
    assert res2.engine == "whisper.cpp"
    assert "tr=True" in res2.segments[0].text
    assert asr_engines.GIGAAM_FALLBACK_TRANSLATE_MESSAGE in [m[2] for m in events2 if m[0] == "progress"]


# ---------------------------------------------------------------------------
# 3. Shared pipeline guards across BOTH engines:
#    long-pause splitting, repetition guard (retry on SAME engine),
#    subtitle credit filtering, timestamp shifting for segments & words,
#    recording engine/model in TranscriptionResult.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("backend_id", "asr_engine"),
    [
        ("whisper.cpp", "whisper"),
        ("gigaam-v4", "gigaam-v4"),
    ],
)
def test_all_engines_get_pause_split_repetition_retry_credits_and_shift(
    tmp_path, monkeypatch, backend_id, asr_engine
):
    sys.modules.pop("transcriber", None)
    import core.asr_engines as asr_engines
    from transcriber import _run_transcription_process

    wav_path = _make_pause_wav(tmp_path)
    calls: list[dict] = []

    class RecordingEngine:
        name = backend_id
        model_id = "gigaam-v4-e2e-rnnt" if backend_id == "gigaam-v4" else "large-v3-turbo"
        vad_applied = False

        def transcribe_slice(
            self,
            samples,
            *,
            language,
            translate=False,
            initial_prompt=None,
            word_timestamps=False,
            retry_temperature=None,
            on_segment_end=None,
            audio_path=None,
        ):
            idx = len(calls)
            calls.append({
                "engine": self.name,
                "n_samples": len(samples),
                "retry_temperature": retry_temperature,
                "word_timestamps": word_timestamps,
            })
            if retry_temperature is not None:
                # Retry of the looping window succeeds with clean speech.
                return [Segment(start=0.2, end=1.8, text="Исправленная фраза.")]
            if idx == 0:
                # First speech chunk: 10 identical segments (triggers loop retry) + subtitle credit.
                return [
                    *[
                        Segment(start=0.5 + i * 0.8, end=1.2 + i * 0.8, text="Зацикленная строка.")
                        for i in range(10)
                    ],
                    Segment(start=9.0, end=10.0, text="Субтитры создавал DimaTorzok"),
                ]
            # Second speech chunk (after 30s pause): clean speech with word timings.
            return [
                Segment(
                    start=1.0,
                    end=3.0,
                    text="Второй фрагмент.",
                    words=[
                        Word(start=1.0, end=1.8, text="Второй"),
                        Word(start=1.9, end=3.0, text=" фрагмент."),
                    ],
                )
            ]

    monkeypatch.setattr(asr_engines, "create_whisper_cpp_engine", lambda **_kw: RecordingEngine())
    monkeypatch.setattr(asr_engines, "create_gigaam_v4_engine", lambda **_kw: RecordingEngine())
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))

    messages: queue.Queue = queue.Queue()
    _run_transcription_process(
        str(wav_path), "large-v3-turbo", "ru", False, 2, False, None, messages,
        word_timestamps=True,
        asr_engine=asr_engine,
    )

    result: TranscriptionResult = next(m[1] for m in messages.queue if m[0] == "result")

    # 2 speech chunks around the 30s pause + 1 retry of the looped window on the SAME engine.
    assert len(calls) == 3
    assert [c["engine"] for c in calls] == [backend_id, backend_id, backend_id]
    assert calls[0]["retry_temperature"] is None
    assert calls[1]["retry_temperature"] is None
    assert calls[2]["retry_temperature"] is not None and calls[2]["retry_temperature"] > 0.0

    # Subtitle credit dropped; loop retried and replaced.
    texts = [s.text for s in result.segments]
    assert "Субтитры создавал DimaTorzok" not in texts
    assert "Исправленная фраза." in texts
    assert "Второй фрагмент." in texts

    # Second chunk starts around 41.5s (12s speech + 30s pause - 0.5s padding);
    # both segment AND word timestamps must be shifted by chunk offset!
    second = next(s for s in result.segments if s.text == "Второй фрагмент.")
    assert second.start >= 41.5
    assert len(second.words) == 2
    assert second.words[0].start == pytest.approx(second.start, abs=0.05)
    assert second.words[1].end == pytest.approx(second.end, abs=0.05)

    # Engine and model recorded in TranscriptionResult.
    assert result.engine == backend_id
    assert result.model == ("gigaam-v4-e2e-rnnt" if backend_id == "gigaam-v4" else "large-v3-turbo")


def test_word_timestamps_failure_falls_back_to_whisper_cpp(tmp_path, monkeypatch):
    sys.modules.pop("transcriber", None)
    import core.asr_engines as asr_engines
    from transcriber import _run_transcription_process

    wav_path = _make_continuous_wav(tmp_path)

    class FailingCutGigaamEngine:
        name = "gigaam-v4"
        model_id = "large-v3-turbo"
        vad_applied = False

        def transcribe_slice(self, samples, *, word_timestamps=False, **kwargs):
            if word_timestamps:
                raise RuntimeError("word_timestamps failed on GigaAM")
            return [Segment(start=0.0, end=2.0, text="ok")]

    class FallbackCppEngine:
        name = "whisper.cpp"
        model_id = "large-v3-turbo"
        vad_applied = False

        def transcribe_slice(self, samples, *, word_timestamps=False, **kwargs):
            return [
                Segment(
                    start=0.5, end=2.0, text="Cut phrase.",
                    words=[Word(start=0.5, end=1.0, text="Cut"), Word(start=1.1, end=2.0, text=" phrase.")],
                )
            ]

    monkeypatch.setattr(asr_engines, "create_gigaam_v4_engine", lambda **_kw: FailingCutGigaamEngine())
    monkeypatch.setattr(asr_engines, "create_whisper_cpp_engine", lambda **_kw: FallbackCppEngine())
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))

    messages: queue.Queue = queue.Queue()
    _run_transcription_process(
        str(wav_path), "large-v3-turbo", "en", False, 2, False, None, messages,
        word_timestamps=True, asr_engine="gigaam-v4",
    )

    events = list(messages.queue)
    result = next(m[1] for m in events if m[0] == "result")
    progress_msgs = [m[2] for m in events if m[0] == "progress"]

    assert result.engine == "whisper.cpp"
    assert len(result.segments) == 1
    assert len(result.segments[0].words) == 2
    assert asr_engines.CUT_FALLBACK_WHISPER_CPP_MESSAGE in progress_msgs


# ---------------------------------------------------------------------------
# 4. Model manifest entries (GigaAM v4 ONNX + Silero VAD ONNX)
# ---------------------------------------------------------------------------


def test_new_model_manifest_entries_have_pinned_urls_size_and_sha256():
    from core.model_manifest import (
        MANIFEST,
        gigaam_v4_entries,
    )
    from utils import WHISPER_MODELS

    from core.model_manifest import whisper_entry

    # Every Whisper model in the UI keeps its pinned GGML entry; no MLX entries remain.
    for model_key, _label in WHISPER_MODELS:
        assert whisper_entry(model_key) is not None, model_key
    assert not [k for k in MANIFEST if "mlx" in k.lower()]

    # GigaAM v4 ONNX bundle has encoder, decoder, joint, vocab, config (+ Silero VAD).
    gigaam_entries = gigaam_v4_entries()
    assert len(gigaam_entries) >= 5
    names = {Path(e.filename).name for e in gigaam_entries}
    assert "config.json" in names
    assert "v4_rnnt_e2e_vocab.txt" in names
    assert any("encoder" in n and n.endswith(".onnx") for n in names)
    assert any("decoder" in n and n.endswith(".onnx") for n in names)
    assert any("joint" in n and n.endswith(".onnx") for n in names)
    for entry in gigaam_entries:
        assert entry.key in MANIFEST
        assert entry.size_bytes > 0
        assert len(entry.sha256) == 64
        assert "/resolve/main/" not in entry.url
        assert entry.license


def test_model_repository_ensure_bundle_downloads_nested_files(tmp_path):
    from core.model_manifest import ModelEntry
    from core.model_repository import ModelRepository

    c1 = b'{"model_type": "whisper"}'
    c2 = b"fake-weights-bytes"
    e1 = ModelEntry(
        key="bundle-cfg",
        url="http://example.com/rev1/config.json",
        size_bytes=len(c1),
        sha256=hashlib.sha256(c1).hexdigest(),
        license="MIT",
        filename="model-bundle-test/config.json",
    )
    e2 = ModelEntry(
        key="bundle-w",
        url="http://example.com/rev1/weights.npz",
        size_bytes=len(c2),
        sha256=hashlib.sha256(c2).hexdigest(),
        license="MIT",
        filename="model-bundle-test/weights.npz",
    )

    def fake_get(url, **kwargs):
        data = c1 if url.endswith("config.json") else c2
        resp = MagicMock()
        resp.headers = {"content-length": str(len(data))}
        resp.iter_content.return_value = [data]
        resp.raise_for_status.return_value = None
        return resp

    repo = ModelRepository(models_dir=tmp_path)
    progress_calls: list[tuple[int, int]] = []
    with patch("core.model_repository.requests.get", side_effect=fake_get):
        with patch.dict("core.model_repository.MANIFEST", {"bundle-cfg": e1, "bundle-w": e2}):
            paths = repo.ensure_bundle(
                ["bundle-cfg", "bundle-w"],
                progress=lambda d, t: progress_calls.append((d, t)),
            )

    assert len(paths) == 2
    assert (tmp_path / "model-bundle-test" / "config.json").read_bytes() == c1
    assert (tmp_path / "model-bundle-test" / "weights.npz").read_bytes() == c2
    assert progress_calls[-1] == (len(c1) + len(c2), len(c1) + len(c2))


# ---------------------------------------------------------------------------
# 5. Config, History, Export, and recording_pipeline integration
# ---------------------------------------------------------------------------


def test_config_asr_engine_defaults_and_validation():
    from config import Config

    cfg = Config()
    assert cfg.asr_engine == "whisper"
    assert not hasattr(cfg, "whisper_use_mlx")
    assert cfg.validate() == []

    cfg_g = Config(asr_engine="gigaam-v4")
    assert cfg_g.validate() == []

    bad = Config(asr_engine="unknown-engine")
    warnings = bad.validate()
    assert any("asr_engine" in w for w in warnings)


def test_history_stores_and_reads_engine_without_breaking_old_records(tmp_path):
    from core.history import HistoryStore

    db = tmp_path / "history.db"
    store = HistoryStore(db_path=db)
    res = TranscriptionResult(
        segments=[Segment(0.0, 2.0, "Привет мир.")],
        language="ru",
        duration=2.0,
        engine="gigaam-v4",
        model="gigaam-v4-e2e-rnnt",
    )
    rid = store.add(res, source_path="/tmp/test.wav", model="gigaam-v4-e2e-rnnt")
    record = store.get_record(rid)
    assert record is not None
    assert record["engine"] == "gigaam-v4"
    assert record["model"] == "gigaam-v4-e2e-rnnt"
    assert record["payload"]["engine"] == "gigaam-v4"
    listed = store.list()
    assert listed[0].engine == "gigaam-v4"


def test_recording_pipeline_supports_gigaam_v4_engine():
    import recording_pipeline

    assert "whisper" in recording_pipeline.ENGINES
    assert "gigaam" in recording_pipeline.ENGINES
    assert "gigaam-v4" in recording_pipeline.ENGINES


def test_localized_progress_translates_engine_fallback_messages():
    from core import asr_engines, i18n
    from ui.transcription_progress import localized_progress

    for lang in ("en", "ru"):
        i18n.load_locale(lang)
        for msg in (
            asr_engines.GIGAAM_FALLBACK_LANG_MESSAGE,
            asr_engines.GIGAAM_FALLBACK_TRANSLATE_MESSAGE,
            asr_engines.GIGAAM_FALLBACK_UNAVAILABLE_MESSAGE,
            asr_engines.CUT_FALLBACK_WHISPER_CPP_MESSAGE,
        ):
            translated = localized_progress(msg)
            assert translated and translated != msg


def test_old_config_json_with_removed_mlx_key_still_loads(tmp_path, monkeypatch):
    import json

    import config

    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    (tmp_path / "config.json").write_text(
        json.dumps({"asr_engine": "gigaam-v4", "whisper_use_mlx": True, "default_model": "small"}),
        encoding="utf-8",
    )

    cfg = config.Config.load()

    assert cfg.asr_engine == "gigaam-v4"
    assert cfg.default_model == "small"
    assert not hasattr(cfg, "whisper_use_mlx")
