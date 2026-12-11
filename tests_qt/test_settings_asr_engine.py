"""Real-Qt tests for ASR engine selection in SettingsDialog."""

from __future__ import annotations

import pytest


@pytest.fixture
def make_dialog(monkeypatch, tmp_path, process_events):
    import config
    from ui.settings_dialog import SettingsDialog

    created: list[SettingsDialog] = []

    def _factory(cfg: config.Config | None = None) -> SettingsDialog:
        monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
        monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
        active = cfg or config.Config()
        monkeypatch.setattr(config, "_config", active)
        dlg = SettingsDialog()
        created.append(dlg)
        return dlg

    yield _factory

    for dlg in created:
        dlg.close()
    process_events()


def test_engine_combo_defaults_and_hint_present(make_dialog):
    from core import i18n

    i18n.load_locale("ru")
    dlg = make_dialog()

    assert dlg._engine_combo.currentData() == "auto"
    assert dlg._engine_combo.findData("gigaam-v4") >= 0
    assert "ru/en" in dlg._engine_hint.text()
    assert not hasattr(dlg, "_mlx_chk")


def test_selecting_gigaam_v4_persists_to_config(make_dialog):
    dlg = make_dialog()

    idx = dlg._engine_combo.findData("gigaam-v4")
    assert idx >= 0
    dlg._engine_combo.setCurrentIndex(idx)
    assert dlg._save_values() is True

    assert dlg._cfg.asr_engine == "gigaam-v4"


def test_load_values_restores_gigaam_v4(make_dialog):
    import config

    dlg = make_dialog(config.Config(asr_engine="gigaam-v4"))

    assert dlg._engine_combo.currentData() == "gigaam-v4"


def test_engine_controls_retranslate_live(make_dialog):
    from core import i18n

    i18n.load_locale("en")
    dlg = make_dialog()
    en_hint = dlg._engine_hint.text()

    i18n.load_locale("ru")
    dlg.retranslate()
    ru_hint = dlg._engine_hint.text()

    assert en_hint != ru_hint
    assert "GigaAM v4" in ru_hint
    assert "ru/en" in ru_hint


def test_cohere_settings_save_variant_and_mode(make_dialog, monkeypatch):
    monkeypatch.setattr("core.asr_engines.cohere_platform_supported", lambda: True)
    dialog = make_dialog()
    dialog._engine_combo.setCurrentIndex(dialog._engine_combo.findData("cohere-t2"))
    dialog._cohere_variant_combo.setCurrentIndex(dialog._cohere_variant_combo.findData("cohere-t2"))
    dialog._cohere_mode_combo.setCurrentIndex(dialog._cohere_mode_combo.findData("verbatim"))

    assert dialog._transcription_form.isRowVisible(dialog._cohere_variant_combo)
    assert dialog._save_values()
    assert dialog._cfg.asr_engine == "cohere-t2"
    assert dialog._cfg.cohere_variant == "cohere-t2"
    assert dialog._cfg.cohere_transcript_mode == "verbatim"


def test_cohere_option_disabled_with_localized_reason(make_dialog, monkeypatch):
    from config import Config
    from core.i18n import tr

    monkeypatch.setattr("core.asr_engines.cohere_platform_supported", lambda: False)
    dialog = make_dialog(Config(asr_engine="cohere-t2"))
    dialog.retranslate()
    index = dialog._engine_combo.findData("cohere-t2")
    assert not dialog._engine_combo.model().item(index).isEnabled()
    assert dialog._engine_combo.itemText(index) == tr("settings_cohere_unavailable")
    assert not dialog._cohere_variant_combo.isEnabled()


def test_auto_engine_is_the_default_and_listed_first(make_dialog):
    dlg = make_dialog()

    assert dlg._engine_combo.itemData(0) == "auto"
    assert dlg._engine_combo.currentData() == "auto"
    assert dlg._save_values() is True
    assert dlg._cfg.asr_engine == "auto"


def test_gigaam_download_button_starts_the_bundle_download(make_dialog, monkeypatch):
    from PyQt6.QtWidgets import QPushButton

    from core.asr_engines import ASR_ENGINE_GIGAAM_V4, required_manifest_keys
    from core.i18n import tr

    started = []

    class FakeDownloader:
        def __init__(self, name, parent=None, manifest_keys=None, **_kw):
            started.append((name, list(manifest_keys or [])))

        def start_download(self):
            pass

        def exec(self):
            return 0

    monkeypatch.setattr("ui.model_downloader.ModelDownloaderDialog", FakeDownloader)
    dlg = make_dialog()
    button = next(b for b in dlg.findChildren(QPushButton) if b.text() == tr("settings_gigaam_download"))
    button.click()
    assert started == [("GigaAM v4", required_manifest_keys("", asr_engine=ASR_ENGINE_GIGAAM_V4))]
