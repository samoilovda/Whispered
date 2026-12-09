"""Live always decodes with whisper.cpp: starting it must ensure the GGML
Whisper model even when Config.asr_engine is GigaAM v4."""

from __future__ import annotations

import pytest


class _Stop(Exception):
    pass


@pytest.fixture
def window(monkeypatch, tmp_path, process_events):
    import config
    from ui.main_window import MainWindow

    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(config, "_config", config.Config(asr_engine="gigaam-v4"))

    win = MainWindow()
    yield win
    win.close()
    process_events()


def test_live_start_checks_ggml_whisper_not_gigaam_bundle(window, monkeypatch):
    import ui.model_downloader as downloader
    from transcriber import Transcriber

    checked: list[str] = []

    def fake_prepare(model, enable_diarization=False, *, asr_engine="whisper", **_kw):
        checked.append(asr_engine)
        return asr_engine == "whisper"

    monkeypatch.setattr(Transcriber, "prepare_models", staticmethod(fake_prepare))
    monkeypatch.setattr(
        downloader, "ModelDownloaderDialog",
        lambda *a, **k: pytest.fail("GigaAM download offered for Live"),
    )
    monkeypatch.setattr(window.live_view, "selected_target", lambda: object())

    def stop(*_a, **_k):
        raise _Stop

    monkeypatch.setattr(window.live_view, "reset_session", stop)

    with pytest.raises(_Stop):
        window.live_session.start()

    assert checked == ["whisper"]


def test_file_transcription_still_checks_the_selected_engine(window, monkeypatch):
    from transcriber import Transcriber

    checked: list[str] = []

    def fake_prepare(model, enable_diarization=False, *, asr_engine="whisper", **_kw):
        checked.append(asr_engine)
        return True

    monkeypatch.setattr(Transcriber, "prepare_models", staticmethod(fake_prepare))

    assert window._ensure_whisper_model("small") is True
    assert checked == ["gigaam-v4"]


def test_start_screen_and_options_show_gigaam_bundle_state(window, monkeypatch, tmp_path):
    from core.model_manifest import gigaam_v4_entries

    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))
    monkeypatch.setattr("core.onnx_speech._snapshots", lambda _repo: [])
    (tmp_path / "ggml-small.bin").write_bytes(b"\0")

    label, downloaded = window.start_view._model_state("small")
    assert (label, downloaded) == ("GigaAM v4", False)

    window.transcribe_options.refresh_model_state()
    assert "GigaAM v4" in window.transcribe_options.model_combo.itemText(0)

    for entry in gigaam_v4_entries():
        target = tmp_path / entry.filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\0")

    assert window.start_view._model_state("small") == ("GigaAM v4", True)
    # Live keeps showing the GGML state, not the GigaAM bundle.
    window.live_view.setup.refresh_model_state()
    assert "GigaAM" not in window.live_view.setup.model_combo.itemText(0)
