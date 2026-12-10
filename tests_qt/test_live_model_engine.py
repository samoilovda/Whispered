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


@pytest.mark.parametrize("approve", [True, False])
def test_cohere_offers_download_once_and_prepares_whisper_when_needed(window, monkeypatch, approve):
    from PyQt6.QtWidgets import QMessageBox

    from config import get_config
    get_config().asr_engine = "cohere-t2"
    monkeypatch.setattr("core.asr_engines.cohere_preflight_notice", lambda *_args: None)
    monkeypatch.setattr(window, "_check_cohere_bundle", lambda *_args: False)
    prepared = []
    offered = []

    def offer(*_args):
        offered.append(True)
        return QMessageBox.StandardButton.Yes if approve else QMessageBox.StandardButton.No

    def ensure(model, engine, *, cohere_bundle=None):
        if engine == "cohere-t2":
            assert cohere_bundle == ("cohere-t2-nano", "")
        prepared.append((model, engine))
        return True

    monkeypatch.setattr(QMessageBox, "question", offer)
    monkeypatch.setattr(window, "_ensure_asr_model", ensure)
    assert window._ensure_file_asr_models([
        ("tiny", "cohere-t2", "es", False, None),
        ("small", "cohere-t2", "auto", False, None),
    ])
    assert offered == [True]
    assert prepared == [("tiny", "cohere-t2" if approve else "whisper"), ("small", "whisper")]


def test_cohere_worker_forwards_settings_and_cancels(monkeypatch, process_events):
    from threading import Event

    import config
    from domain.cancellation import OperationCancelled
    from transcriber import TranscriptionWorker

    entered = Event()
    options = {}

    def run_transcription(*, on_progress, is_cancelled, **kwargs):
        options.update(kwargs)
        entered.set()
        for _ in range(200):
            if is_cancelled():
                raise OperationCancelled()
            Event().wait(0.01)
        pytest.fail("Worker did not forward cancellation")

    monkeypatch.setattr("transcriber.run_transcription", run_transcription)
    monkeypatch.setattr(config, "_config", config.Config(
        asr_engine="cohere-t2", cohere_variant="cohere-t2", cohere_transcript_mode="verbatim",
    ))
    worker = TranscriptionWorker("test.wav", "tiny", "es", asr_engine="cohere-t2")
    errors = []
    worker.error.connect(errors.append)
    worker.start()
    started = entered.wait(2)
    worker.cancel()
    assert worker.wait(3000)
    process_events()
    assert started
    assert errors == ["Cancelled"]
    assert options["cohere_variant"] == "cohere-t2"
    assert options["cohere_transcript_mode"] == "verbatim"


def test_queue_cohere_uses_snapshot_and_old_item_uses_current_settings(window, monkeypatch, tmp_path, process_events):
    import time

    import config
    from batch_processor import BatchProcessor, BatchStatus

    cfg = config.get_config()
    cfg.asr_engine = "cohere-t2"
    cfg.cohere_variant = "cohere-t2-nano"
    cfg.cohere_transcript_mode = "verbatim"
    cfg.cohere_model_dir = "/synthetic/nano"
    snapshot = window.queue_controller.snapshot_now().transcription
    cfg.cohere_variant = "cohere-t2"
    cfg.cohere_transcript_mode = "clean"
    cfg.cohere_model_dir = "/synthetic/full"

    options = []
    monkeypatch.setattr("transcriber.run_transcription", lambda **kwargs: options.append(kwargs) or object())
    processor = BatchProcessor()
    for index, settings in enumerate([snapshot, {"asr_engine": "cohere-t2"}]):
        path = tmp_path / f"sample{index}.wav"
        path.touch()
        processor.add_file(str(path), transcription=settings)
    try:
        processor.start(model_name="tiny")
        deadline = time.monotonic() + 3
        while processor.is_processing and time.monotonic() < deadline:
            process_events()
        assert [item.status for item in processor.items] == [BatchStatus.COMPLETE] * 2
        keys = ("cohere_variant", "cohere_transcript_mode", "cohere_model_dir")
        assert [tuple(option[key] for key in keys) for option in options] == [
            ("cohere-t2-nano", "verbatim", "/synthetic/nano"),
            ("cohere-t2", "clean", "/synthetic/full"),
        ]
    finally:
        processor.shutdown()


def test_cohere_preflight_checks_changed_bundle_off_gui_thread(window, monkeypatch, tmp_path):
    import hashlib
    from dataclasses import replace
    from threading import get_ident

    from PyQt6.QtWidgets import QMessageBox

    from config import get_config
    from core import asr_engines as asr
    from core import model_repository

    cfg = get_config()
    cfg.asr_engine = "cohere-t2"
    monkeypatch.setattr("utils.get_models_dir", lambda: str(tmp_path))
    monkeypatch.setattr(asr, "cohere_preflight_notice", lambda *_args: None)
    for key in asr.COHERE_BUNDLE_KEYS[cfg.cohere_variant]:
        entry = asr.MANIFEST[key]
        path = tmp_path / entry.filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test")
        monkeypatch.setitem(asr.MANIFEST, key, replace(
            entry, size_bytes=4, sha256=hashlib.sha256(b"test").hexdigest(),
        ))
    (tmp_path / "ggml-tiny.bin").write_bytes(b"ggml")
    checks = []
    original_hash = model_repository._sha256_file

    def hash_file(path, **kwargs):
        checks.append(get_ident())
        return original_hash(path, **kwargs)

    monkeypatch.setattr(model_repository, "_sha256_file", hash_file)
    offers = []

    def decline(*_args):
        offers.append(True)
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", decline)
    request = [("tiny", "cohere-t2", "es", False, None)]
    assert window._ensure_file_asr_models(request)
    assert not offers
    bundle = tmp_path / asr.cohere_dir_name(cfg.cohere_variant)
    (bundle / "config.json").write_bytes(b"fail")
    assert window._ensure_file_asr_models(request)
    assert offers == [True]
    assert checks and get_ident() not in checks
