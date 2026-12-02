"""Unit tests for ui/option_labels.py's model-download state (B10, see
docs/IMPROVEMENT_PLAN_2026-08.ru.md).
"""

from __future__ import annotations

from core.i18n import load_locale, tr
from ui.option_labels import (
    model_state_suffix,
    whisper_model_options_with_state,
    whisper_model_options,
)
from utils import WHISPER_MODELS


def test_no_downloaded_models_reports_every_key_as_not_downloaded(tmp_path, monkeypatch):
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))

    result = whisper_model_options_with_state()

    assert [key for key, _label, _downloaded in result] == [k for k, _ in WHISPER_MODELS]
    assert all(downloaded is False for _key, _label, downloaded in result)


def test_a_present_file_of_the_expected_size_is_reported_downloaded(tmp_path, monkeypatch):
    from core.model_manifest import MANIFEST

    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))
    entry = MANIFEST["whisper-tiny"]
    (tmp_path / "ggml-tiny.bin").write_bytes(b"\0" * entry.size_bytes)

    result = dict((key, downloaded) for key, _label, downloaded in whisper_model_options_with_state())

    assert result["tiny"] is True
    assert result["base"] is False


def test_a_present_file_of_the_wrong_size_is_not_reported_downloaded(tmp_path, monkeypatch):
    """A partial/corrupt download must not read as ready."""
    from core.model_manifest import MANIFEST

    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))
    entry = MANIFEST["whisper-tiny"]
    (tmp_path / "ggml-tiny.bin").write_bytes(b"\0" * (entry.size_bytes - 1))

    result = dict((key, downloaded) for key, _label, downloaded in whisper_model_options_with_state())

    assert result["tiny"] is False


def test_a_model_with_no_manifest_entry_falls_back_to_existence_only(tmp_path, monkeypatch):
    """A model the manifest doesn't list: any file at the expected path
    counts (every offered model has an entry today)."""
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))
    monkeypatch.setattr("core.model_manifest.whisper_entry", lambda key: None)
    (tmp_path / "ggml-large-v3-turbo-q5_0.bin").write_bytes(b"\0" * 123)

    result = dict((key, downloaded) for key, _label, downloaded in whisper_model_options_with_state())

    assert result["large-v3-turbo-q5_0"] is True


def test_labels_match_whisper_model_options(tmp_path, monkeypatch):
    """The state-aware variant must not diverge from the plain one's
    labels — only the extra downloaded flag is new."""
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))

    plain = whisper_model_options()
    with_state = whisper_model_options_with_state()

    assert [(k, label) for k, label in plain] == [(k, label) for k, label, _ in with_state]


def test_model_state_suffix_is_a_distinct_text_for_each_state():
    load_locale("en")
    downloaded = model_state_suffix(True)
    not_downloaded = model_state_suffix(False)
    assert downloaded != not_downloaded
    assert downloaded == tr("model_state_downloaded")
    assert not_downloaded == tr("model_state_not_downloaded")


def test_model_labels_take_one_size_from_the_manifest():
    """Audit 2026-11-04 W10: "Turbo Q5 (~547 MB) … (~574 MB)"."""
    from core.model_manifest import whisper_entry
    from ui.option_labels import size_label, whisper_model_label

    load_locale("en")
    entry = whisper_entry("large-v3-turbo-q5_0")
    assert size_label(entry.size_bytes) == "574 MB"
    label = whisper_model_label("large-v3-turbo-q5_0")
    assert label.startswith("Turbo Q5 (~574 MB)") and "Smallest" not in label
    assert size_label(3_095_033_483) == "3.1 GB"
    load_locale("ru")
    assert size_label(3_095_033_483) == "3,1 ГБ"
    assert "547" not in whisper_model_label("large-v3-turbo-q5_0")
    load_locale("en")


def _write_gigaam_bundle(models_dir):
    from core.model_manifest import gigaam_v4_entries

    for entry in gigaam_v4_entries():
        target = models_dir / entry.filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\0")


def test_gigaam_engine_reports_the_gigaam_bundle_state_not_ggml(tmp_path, monkeypatch):
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))
    monkeypatch.setattr("core.onnx_speech._snapshots", lambda _repo: [])
    (tmp_path / "ggml-tiny.bin").write_bytes(b"\0")

    missing = whisper_model_options_with_state(asr_engine="gigaam-v4")
    assert all(downloaded is False for _k, _l, downloaded in missing)

    _write_gigaam_bundle(tmp_path)
    present = whisper_model_options_with_state(asr_engine="gigaam-v4")
    assert all(downloaded is True for _k, _l, downloaded in present)

    # Whisper state is untouched by the GigaAM bundle.
    whisper = dict((k, d) for k, _l, d in whisper_model_options_with_state(asr_engine="whisper"))
    assert whisper["base"] is False


def test_default_engine_follows_config(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))
    monkeypatch.setattr("core.onnx_speech._snapshots", lambda _repo: [])
    _write_gigaam_bundle(tmp_path)
    monkeypatch.setattr(config, "_config", config.Config(asr_engine="gigaam-v4"))

    assert all(d for _k, _l, d in whisper_model_options_with_state())


def test_state_suffix_names_gigaam_for_that_engine():
    load_locale("en")
    assert "GigaAM" in model_state_suffix(True, asr_engine="gigaam-v4")
    assert "GigaAM" in model_state_suffix(False, asr_engine="gigaam-v4")
    assert model_state_suffix(True) == tr("model_state_downloaded")
