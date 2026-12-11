"""Real-Qt tests for the GigaAM v4 download offer in auto engine mode."""

from __future__ import annotations

import pytest

import config

pytestmark = pytest.mark.gigaam_offer


@pytest.fixture
def window(monkeypatch, tmp_path, process_events):
    from core.history import HistoryStore
    from core.i18n import load_locale
    from ui.main_window import MainWindow

    load_locale("en")
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(config, "_config", config.Config())
    store = HistoryStore(db_path=tmp_path / "history.sqlite3")
    monkeypatch.setattr("core.history.get_history_store", lambda: store)
    win = MainWindow()
    yield win
    win.close()
    process_events()


@pytest.fixture
def offer(monkeypatch):
    """Record QMessageBox.question calls and GigaAM downloads; answer with *reply*."""
    from PyQt6.QtWidgets import QMessageBox

    state = {"asked": 0, "reply": QMessageBox.StandardButton.No, "downloads": [], "present": False}

    def question(*_a, **_kw):
        state["asked"] += 1
        return state["reply"]

    monkeypatch.setattr(QMessageBox, "question", question)
    monkeypatch.setattr(
        "transcriber.Transcriber.prepare_models",
        staticmethod(lambda model, enable_diarization=False, *, asr_engine="whisper": state["present"]),
    )
    return state


def _req(engine="auto", language="auto", translate=False):
    return [("tiny", engine, language, translate, None)]


def test_declining_is_remembered(window, offer, monkeypatch):
    monkeypatch.setattr(window, "_ensure_asr_model", lambda *a, **k: offer["downloads"].append(a) or True)
    window._offer_gigaam_for_auto(_req())
    assert offer["asked"] == 1
    assert config.get_config().gigaam_auto_offer_declined is True
    window._offer_gigaam_for_auto(_req())
    assert offer["asked"] == 1
    assert offer["downloads"] == []


def test_accepting_downloads_gigaam(window, offer, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    offer["reply"] = QMessageBox.StandardButton.Yes
    monkeypatch.setattr(window, "_ensure_asr_model", lambda *a, **k: offer["downloads"].append(a) or True)
    window._offer_gigaam_for_auto(_req(language="ru"))
    assert offer["downloads"] == [("", "gigaam-v4")]
    assert config.get_config().gigaam_auto_offer_declined is False


@pytest.mark.parametrize(
    "requests",
    [
        _req(engine="whisper"),
        _req(language="es"),
        _req(translate=True),
    ],
)
def test_no_offer_when_gigaam_would_not_be_used(window, offer, requests):
    window._offer_gigaam_for_auto(requests)
    assert offer["asked"] == 0


def test_no_offer_when_gigaam_is_downloaded(window, offer):
    offer["present"] = True
    window._offer_gigaam_for_auto(_req())
    assert offer["asked"] == 0
