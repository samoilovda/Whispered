"""Unit tests for tools/bench_asr_engines.py normalization, metrics, configs and manifest.

All tests are offline and model-free: importing tools.bench_asr_engines must
never pull heavy ASR runtimes (torch, mlx, transformers, onnx_asr, jiwer).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from tools import bench_asr_engines as bench


def test_import_is_lazy_no_heavy_deps():
    """Importing bench_asr_engines must not eagerly import heavy ML runtimes."""
    # Only check modules that weren't already imported by another test.
    for mod in ("mlx_whisper", "mlx_audio", "onnx_asr"):
        assert mod not in sys.modules


def test_normalize_text_russian_default_and_explicit():
    raw = "Привет, [музыка] э-э, (смех) Ёлка — это мм... тест! Хм."
    assert bench.normalize_text(raw) == "привет елка это тест"
    assert bench.normalize_text(raw, language="ru") == "привет елка это тест"


def test_normalize_text_english_basic_or_whisper():
    out = bench.normalize_text("Hello, [laughter] World! (pause) Don't stop.", language="en")
    assert "hello" in out
    assert "world" in out
    assert "laughter" not in out
    assert "pause" not in out
    # Russian filler stripping must not corrupt English words.
    assert bench.normalize_text("um hmm test", language="en") != ""
    assert bench.english_normalizer_name() in ("EnglishTextNormalizer", "BasicTextNormalizer")


def test_normalize_text_english_fallback_without_normalizer(monkeypatch):
    monkeypatch.setattr(bench, "_get_english_normalizer", lambda: None)
    assert bench.english_normalizer_name() == "BasicTextNormalizer"
    assert bench.normalize_text("Hello, [noise] World! 100%", language="en") == "hello world 100"


def test_detect_punctuation_and_case():
    cased = bench.detect_punctuation_and_case(["Привет, мир! Как дела?", "Всё хорошо."])
    assert cased["has_punctuation"] is True
    assert cased["has_casing"] is True

    plain = bench.detect_punctuation_and_case(["привет мир как дела", "все хорошо"])
    assert plain["has_punctuation"] is False
    assert plain["has_casing"] is False

    all_caps = bench.detect_punctuation_and_case(["HELLO WORLD", "TEST PHRASE"])
    assert all_caps["has_punctuation"] is False
    assert all_caps["has_casing"] is False


def test_silence_hallucination_metrics_segments_and_repeats():
    segments = [
        (0.0, 58.0, "Начало речи до паузы."),
        (70.0, 75.0, "Субтитры создавал DimaTorzok"),
        (80.0, 85.0, "Субтитры создавал DimaTorzok"),
        (90.0, 95.0, "Субтитры создавал DimaTorzok"),
        (361.0, 419.0, "Продолжение речи после паузы."),
    ]
    res = bench.silence_hallucination_metrics(segments, silence_start=60.0, silence_end=360.0, language="ru")
    assert res["segments_in_silence"] == 3
    assert res["words_in_silence"] == 9
    assert res["max_consecutive_repeat"] == 3
    assert res["repeated_line"] == "субтитры создавал dimatorzok"


def test_silence_hallucination_metrics_clean_pause():
    segments = [
        (0.0, 59.5, "Первая часть речи."),
        (360.2, 419.0, "Вторая часть речи."),
    ]
    res = bench.silence_hallucination_metrics(segments, silence_start=60.0, silence_end=360.0, language="ru")
    assert res["segments_in_silence"] == 0
    assert res["words_in_silence"] == 0
    assert res["max_consecutive_repeat"] == 1


def test_silence_hallucination_metrics_fallback_text_repeat():
    # Models that return only full_text (no per-segment timestamps) still get repeat scan.
    text = "Hello world. Thank you. Thank you. Thank you. Thank you. Goodbye."
    res = bench.silence_hallucination_metrics([], silence_start=60.0, silence_end=360.0, full_text=text, language="en")
    assert res["segments_in_silence"] is None
    assert res["max_consecutive_repeat"] >= 4
    # Single untimed whole-file segment (e.g. Qwen3-ASR) is treated the same way.
    res2 = bench.silence_hallucination_metrics(
        [(0.0, 420.0, text)], silence_start=60.0, silence_end=360.0, full_text=text, language="en"
    )
    assert res2["segments_in_silence"] is None
    assert res2["max_consecutive_repeat"] >= 4


def test_select_subset_indices_deterministic_and_bounded():
    a = bench.select_subset_indices(1000, 200, seed=42)
    b = bench.select_subset_indices(1000, 200, seed=42)
    c = bench.select_subset_indices(1000, 200, seed=99)
    assert a == b
    assert len(a) == 200
    assert len(set(a)) == 200
    assert a != c
    assert all(0 <= i < 1000 for i in a)
    # Count larger than total returns all indices deterministically.
    assert sorted(bench.select_subset_indices(5, 20, seed=42)) == [0, 1, 2, 3, 4]


def test_manifest_roundtrip(tmp_path: Path):
    manifest = bench.build_public_manifest(
        seed=20261202,
        datasets={
            "fleurs_ru": {
                "source": "google/fleurs",
                "config": "ru_ru",
                "split": "test",
                "language": "ru",
                "kind": "short",
                "license": "CC-BY-4.0",
                "ids": ["10", "25", "42"],
            },
        },
    )
    path = tmp_path / "manifest.json"
    bench.save_manifest(path, manifest)
    loaded = bench.load_manifest(path)
    assert loaded["seed"] == 20261202
    assert loaded["datasets"]["fleurs_ru"]["ids"] == ["10", "25", "42"]
    # Ensure valid UTF-8 JSON on disk.
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw == loaded


def test_configs_preserve_legacy_and_register_new():
    legacy = {
        "whisper-large-v3",
        "whisper-large-v3-turbo",
        "whisper-large-v3-turbo+prompt",
        "whisper-large-v3-turbo-q5_0+prompt",
        "whisper-large-v3-turbo-gated",
        "gigaam-v3-e2e-rnnt",
    }
    added = {
        "gigaam-v4",
        "qwen3-asr-1.7b",
        "qwen3-asr-0.6b",
        "cohere-transcribe",
        "whisper-mlx-large-v3",
        "whisper-mlx-turbo",
    }
    assert legacy <= set(bench.CONFIGS)
    assert added <= set(bench.CONFIGS)


def test_config_language_support():
    assert bench.config_supports_language("gigaam-v3-e2e-rnnt", "ru") is True
    assert bench.config_supports_language("gigaam-v3-e2e-rnnt", "en") is False
    assert bench.config_supports_language("gigaam-v4", "ru") is True
    assert bench.config_supports_language("gigaam-v4", "en") is True
    assert bench.config_supports_language("cohere-transcribe", "en") is True
    assert bench.config_supports_language("cohere-transcribe", "ru") is False
    assert bench.config_supports_language("qwen3-asr-1.7b", "ru") is True
    assert bench.config_supports_language("qwen3-asr-1.7b", "en") is True
    assert bench.config_supports_language("whisper-mlx-turbo", "ru") is True
    assert bench.config_supports_language("whisper-mlx-turbo", "en") is True


def test_mlx_whisper_decode_kwargs_match_transcriber():
    kw = bench.mlx_whisper_decode_kwargs("ru")
    assert kw["language"] == "ru"
    assert kw["condition_on_previous_text"] is False
    assert kw["no_speech_threshold"] == pytest.approx(0.6)
    assert kw["temperature"] == pytest.approx(0.0)
    assert kw["word_timestamps"] is False


def test_score_pair_handles_empty_and_normal_text():
    pytest.importorskip("jiwer")
    s = bench.score_pair("Привет, мир!", "привет мир", language="ru")
    assert s["ref_words"] == 2
    assert s["sub"] == 0 and s["del"] == 0 and s["ins"] == 0
    empty = bench.score_pair("", "лишнее слово", language="ru")
    assert empty["ref_words"] == 0
    assert empty["ins"] == 2
