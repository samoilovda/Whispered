"""Cohere selection, offline bundles and file decoding without importing real MLX."""

from __future__ import annotations

import json
import queue
import re
import sys
import wave
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from core import asr_engines as asr
from core.model_manifest import COHERE_BUNDLE_KEYS, MANIFEST, cohere_dir_name
from core.transcribe_pipeline import _run_transcription_process
from domain.transcription import Segment, TranscriptionResult, Word

NANO = "cohere-t2-nano"
FULL = "cohere-t2"


@pytest.fixture
def runtime(monkeypatch):
    calls = Mock()
    mlx = ModuleType("mlx")
    mlx.__path__ = []
    mx = ModuleType("mlx.core")
    mx.set_cache_limit = calls.set_cache_limit
    audio = ModuleType("mlx_audio")
    audio.__path__ = []
    stt = ModuleType("mlx_audio.stt")
    stt.load = calls.load
    for module in (mlx, mx, audio, stt):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(asr, "cohere_platform_supported", lambda: True)
    return calls


@pytest.fixture
def local_bundle(monkeypatch, tmp_path):
    for key in COHERE_BUNDLE_KEYS[NANO]:
        entry = MANIFEST[key]
        path = tmp_path / entry.filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test")
        monkeypatch.setitem(MANIFEST, key, replace(entry, size_bytes=4))
    return tmp_path / cohere_dir_name(NANO)


@pytest.mark.parametrize(
    ("language", "translate", "supported", "installed", "notice"),
    [
        ("ru", False, True, True, asr.COHERE_FALLBACK_LANG_MESSAGE),
        ("es", False, True, True, None),
        ("es", True, True, True, asr.COHERE_FALLBACK_TRANSLATE_MESSAGE),
        ("es", False, True, False, asr.COHERE_FALLBACK_MODEL_MESSAGE),
        ("es", False, False, True, asr.COHERE_FALLBACK_PLATFORM_MESSAGE),
    ],
)
def test_selection(runtime, local_bundle, monkeypatch, language, translate, supported, installed, notice):
    monkeypatch.setattr(asr, "cohere_platform_supported", lambda: supported)
    if not installed:
        (local_bundle / "alignment_tokenizer/tokenizer.json").unlink()
    backend, notices = asr.select_backend(
        asr.ASR_ENGINE_COHERE, language=language, translate=translate, models_dir=local_bundle.parent,
    )
    assert (backend, notices) == (
        (asr.BACKEND_WHISPER_CPP, [notice]) if notice else (asr.BACKEND_COHERE_MLX, [])
    )
    runtime.load.assert_not_called()


def test_selection_falls_back_if_runtime_import_fails(runtime, local_bundle, monkeypatch):
    monkeypatch.delitem(sys.modules, "mlx_audio.stt")
    assert asr.select_backend(asr.ASR_ENGINE_COHERE, language="es", models_dir=local_bundle.parent) == (
        asr.BACKEND_WHISPER_CPP, [asr.COHERE_FALLBACK_RUNTIME_MESSAGE],
    )


def test_model_load_and_phrase_timestamps(runtime, local_bundle):
    runtime.load.return_value.generate.return_value = SimpleNamespace(segments=[
        {"start": 0.0, "end": 35.0, "text": "Hola mundo. Otra frase.", "words": [
            {"word": "Hola", "start": -0.1, "end": 0.2},
            {"word": "mundo.", "start": 0.3, "end": 0.9},
            {"word": "Otra", "start": 1.1, "end": 1.3},
            {"word": "frase.", "start": 1.5, "end": 35.1},
        ]},
    ])
    engine = asr.CohereMlxEngine(str(local_bundle.parent), transcript_mode="verbatim")
    assert isinstance(engine, asr.ASREngine)
    assert engine.model_id == NANO
    assert not engine.vad_applied
    assert [(call[0], call.args) for call in runtime.mock_calls] == [
        ("set_cache_limit", (512 * 1024 * 1024,)), ("load", (local_bundle.resolve(),)),
    ]
    assert runtime.load.call_args.kwargs == {"model_type": "cohere_asr_v2"}
    audio = np.zeros(2 * asr.SAMPLE_RATE, dtype=np.float32)
    segments = engine.transcribe_slice(audio, language="es", initial_prompt="ignored")

    assert [segment.text for segment in segments] == ["Hola mundo.", "Otra frase."]
    assert segments[0].words == [Word(0.0, 0.2, " Hola"), Word(0.3, 0.9, " mundo.")]
    assert segments[1].end == segments[1].words[-1].end == 2.0
    args, kwargs = runtime.load.return_value.generate.call_args
    assert args[0] is audio
    assert kwargs == {"language": "es", "transcript_mode": "verbatim", "word_timestamps": True}


def _wav(tmp_path, seconds=2):
    path = tmp_path / "test.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, asr.SAMPLE_RATE, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x00\x10" * asr.SAMPLE_RATE * seconds)
    return path


@pytest.mark.parametrize("detected", ["ru", "es"])
def test_auto_detect_uses_whisper_before_loading_cohere(runtime, local_bundle, monkeypatch, tmp_path, detected):
    (tmp_path / "ggml-tiny.bin").write_bytes(b"ggml")
    wav = _wav(tmp_path)
    # Use the real WhisperCppEngine detection adapter and its window-voting hook.
    fake_whisper = ModuleType("pywhispercpp.model")
    fake_whisper.Model = Mock()
    detector = fake_whisper.Model.return_value
    detector.auto_detect_language.return_value = (detected, 0.97), []
    detector.transcribe.return_value = [SimpleNamespace(t0=0, t1=100, text="Проверка.")]
    monkeypatch.setitem(sys.modules, "pywhispercpp.model", fake_whisper)
    monkeypatch.setattr(
        asr, "_vote_language_windows", lambda _path, detect: (*detect(np.zeros(asr.SAMPLE_RATE)), False),
    )

    def load(*_args, **_kwargs):
        detector.auto_detect_language.assert_called_once()
        return SimpleNamespace(generate=generate)

    generate = Mock(return_value=SimpleNamespace(segments=[
        {"start": 0.0, "end": 1.0, "text": "Prueba.",
         "words": [{"word": "Prueba.", "start": 0.0, "end": 1.0}]},
    ]))
    runtime.load.side_effect = load

    events = queue.Queue()
    _run_transcription_process(
        str(wav), "tiny", "auto", False, 2, False, None, events,
        asr_engine=asr.ASR_ENGINE_COHERE, language_windows=True, local_models_dir=str(tmp_path),
    )
    messages = list(events.queue)
    result = next(event[1] for event in messages if event[0] == "result")
    assert result.language == detected
    assert fake_whisper.Model.call_args.args == (str(tmp_path / "ggml-tiny.bin"),)
    if detected == "ru":
        assert result.engine == asr.BACKEND_WHISPER_CPP
        assert ("progress", 16, asr.COHERE_FALLBACK_LANG_MESSAGE) in messages
        runtime.load.assert_not_called()
    else:
        assert (result.engine, result.model) == (asr.BACKEND_COHERE_MLX, NANO)
        generate.assert_called_once()
        assert generate.call_args.kwargs["language"] == detected
        detector.transcribe.assert_not_called()


def test_shared_pause_credit_and_repetition_guards(runtime, local_bundle, monkeypatch, tmp_path):
    wav = _wav(tmp_path, seconds=52)
    monkeypatch.setattr("core.long_pause.detect_long_pauses_wav", lambda *_a, **_kw: [(12.0, 42.0)])
    repeated = [
        {"word": "Repetición.", "start": i * 0.8, "end": i * 0.8 + 0.6}
        for i in range(10)
    ]
    words = [*repeated, {"word": "Субтитры создавал DimaTorzok", "start": 9.0, "end": 10.0}]
    generate = runtime.load.return_value.generate
    generate.side_effect = [
        SimpleNamespace(segments=[{"start": 0, "end": 12, "text": "", "words": words}]),
        SimpleNamespace(segments=[{"start": 0, "end": 10, "text": "",
                                   "words": [{"word": "Final.", "start": 1, "end": 2}]}]),
    ]
    events = queue.Queue()
    _run_transcription_process(
        str(wav), "tiny", "es", False, 2, False, None, events,
        asr_engine=asr.ASR_ENGINE_COHERE, local_models_dir=str(tmp_path),
    )
    result = next(event[1] for event in events.queue if event[0] == "result")
    assert generate.call_count == 2  # Speech chunks only, with no greedy retry.
    assert result.removed_repeats > 0
    assert "DimaTorzok" not in result.full_text
    last = result.segments[-1]
    assert last.text == "Final."
    assert last.start == last.words[0].start == 42.5
    assert last.end == last.words[0].end == 43.5


def test_manifest_revisions_sizes_and_subfolders():
    revisions = {
        NANO: ("a672c2ff33b580749bd81473b4526a1a0b021e9f", 564_756_357),
        FULL: ("062c60e1cbad7fdb2591235b569fb8ba6b709f8b", 2_567_665_059),
    }
    for variant, (revision, weights_size) in revisions.items():
        keys = asr.required_manifest_keys("tiny", asr_engine=asr.ASR_ENGINE_COHERE, cohere_variant=variant)
        assert len(keys) == 11
        for key in keys:
            entry = MANIFEST[key]
            relpath = Path(entry.filename).relative_to(cohere_dir_name(variant)).as_posix()
            assert entry.url.endswith(f"/resolve/{revision}/{relpath}")
            assert entry.extra["revision"] == revision
            assert re.fullmatch("[0-9a-f]{64}", entry.sha256)
            assert entry.size_bytes > 0 and entry.license == "Apache-2.0"
        assert MANIFEST[f"{variant}/model.safetensors"].size_bytes == weights_size
        assert f"{variant}/alignment_tokenizer/tokenizer.json" in keys


def test_discovery_uses_selected_variant_and_explicit_directory(runtime, local_bundle, tmp_path):
    custom = tmp_path / "custom-path"
    local_bundle.rename(custom)
    opts = {"asr_engine": asr.ASR_ENGINE_COHERE, "models_dir": tmp_path, "cohere_model_dir": str(custom)}
    assert asr.has_local_model("tiny", **opts)
    assert not asr.has_local_model("tiny", cohere_variant=FULL, **opts)
    (custom / "tokenizer.json").write_bytes(b"shortened")
    assert not asr.has_local_model("tiny", **opts)


def test_config_load_and_validation(monkeypatch, tmp_path):
    import config

    path = tmp_path / "config.json"
    monkeypatch.setattr(config, "CONFIG_FILE", path)
    path.write_text('{"unknown_field": true}')
    default = config.Config.load()
    assert (default.asr_engine, default.cohere_variant, default.cohere_transcript_mode) == ("whisper", NANO, "clean")
    assert default.cohere_model_dir == "" and not hasattr(default, "unknown_field")
    valid = config.Config(asr_engine=asr.ASR_ENGINE_COHERE, cohere_variant=FULL, cohere_transcript_mode="verbatim")
    assert valid.validate() == []
    invalid = config.Config(cohere_variant="unknown", cohere_transcript_mode="raw")
    assert {warning.split("=")[0] for warning in invalid.validate()} == {"cohere_variant", "cohere_transcript_mode"}


def test_history_and_exports_keep_actual_cohere_variant(monkeypatch, tmp_path):
    import config
    from application.records import save_new_record
    from core.history import HistoryStore
    from exporters import export_json, export_md

    store = HistoryStore(db_path=tmp_path / "history.db")
    monkeypatch.setattr("core.history.get_history_store", lambda: store)
    monkeypatch.setattr(config, "_config", config.Config(history_enabled=True))
    result = TranscriptionResult(
        segments=[Segment(0.0, 1.0, "Prueba.")], language="es", duration=1.0,
        engine=asr.BACKEND_COHERE_MLX, model=FULL,
    )
    record_id = save_new_record(result, source_path="test.wav", model="tiny")
    record = store.get_record(record_id)
    assert (record["engine"], record["model"]) == (asr.BACKEND_COHERE_MLX, FULL)
    assert record["payload"]["engine"] == result.engine
    output = tmp_path / "result.json"
    export_json(result, str(output))
    payload = json.loads(output.read_text())
    assert (payload["engine"], payload["model"]) == (result.engine, result.model)
    output = tmp_path / "result.md"
    export_md(result, str(output))
    assert f"engine: {result.engine}\nmodel: {result.model}\n" in output.read_text()


@pytest.mark.parametrize(
    ("language", "download", "expected_models"),
    [
        ("es", False, ["whisper"]),
        ("es", True, ["cohere-t2"]),
        ("auto", True, ["whisper", "cohere-t2"]),
        ("ru", True, ["whisper"]),
    ],
)
def test_cli_prepares_cohere_only_on_request(runtime, monkeypatch, tmp_path, language, download, expected_models):
    import whispered_cli as cli
    from config import Config

    monkeypatch.setattr("core.paths.models_dir", lambda: tmp_path)
    prepare = Mock()
    run = Mock()
    monkeypatch.setattr(cli, "_prepare_models", prepare)
    monkeypatch.setattr(cli, "run_transcription", run)
    argv = ["transcribe", "test.wav", "--engine", "cohere-t2", "--language", language]
    if download:
        argv.append("--download")
    args = cli._parser().parse_args(argv)
    cfg = Config(cohere_variant=FULL, cohere_transcript_mode="verbatim")
    cli._transcribe(args, cfg, Mock(), lambda: False)
    assert [call.args[1] for call in prepare.call_args_list] == expected_models
    assert run.call_args.kwargs["asr_engine"] == asr.ASR_ENGINE_COHERE
    assert run.call_args.kwargs["cohere_variant"] == FULL
    assert run.call_args.kwargs["cohere_transcript_mode"] == "verbatim"
