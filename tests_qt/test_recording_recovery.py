"""Lost recordings come back as an offer, and closing the window during a
recording asks first."""

from __future__ import annotations

import os
import wave

import pytest
from PyQt6.QtWidgets import QMessageBox

from core import recording_recovery as rr


@pytest.fixture
def make(monkeypatch, tmp_path, process_events):
    import config
    from core.history import HistoryStore
    from ui.main_window import MainWindow

    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(config, "_config", config.Config())
    store = HistoryStore(db_path=tmp_path / "history.sqlite3")
    monkeypatch.setattr("core.history.get_history_store", lambda: store)
    monkeypatch.setattr(rr, "data_dir", lambda: tmp_path)
    (tmp_path / "recordings").mkdir()
    windows = []

    def build():
        win = MainWindow()
        windows.append(win)
        process_events()
        return win

    yield build
    for win in windows:
        win.close()
    process_events()


def _recording(tmp_path, name):
    path = tmp_path / "recordings" / name
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16_000)
        w.writeframes(b"\x01\x02" * 32_000)
    os.utime(path, (1_700_000_000, 1_700_000_000))
    return path


def _press(window, label):
    box = window.recording_recovery.dialog
    next(b for b in box.buttons() if b.text() == label).click()


def test_nothing_to_recover_shows_nothing(make):
    assert make().recording_recovery.dialog is None


def test_a_crashed_recording_is_offered_and_queued(make, tmp_path, process_events):
    from core.i18n import tr

    part, loose = _recording(tmp_path, "REC_1.wav.part"), _recording(tmp_path, "REC_2.wav")
    window = make()
    text = window.recording_recovery.dialog.informativeText()
    assert part.name in text and loose.name in text
    _press(window, tr("recovery_add"))
    process_events()
    queued = [i.filepath for i in window.batch_panel.processor.items]
    assert queued == [str(tmp_path / "recordings" / "REC_1.partial.wav"), str(loose)]
    assert not window.batch_panel.processor.is_processing
    window.close()
    assert make().recording_recovery.dialog is None         # both are in the stored queue


def test_later_asks_again_and_dont_offer_does_not(make, tmp_path, process_events):
    from core.i18n import tr

    path = _recording(tmp_path, "REC_1.wav")
    _press(make(), tr("recording_offer_later"))
    window = make()
    _press(window, tr("recording_offer_dismiss"))
    process_events()
    assert make().recording_recovery.dialog is None
    assert path.exists()


def test_closing_during_a_recording_asks_and_keeps_it(make, monkeypatch, tmp_path):
    from PyQt6.QtGui import QCloseEvent

    window = make()
    path = _recording(tmp_path, "REC_9.wav")
    state = {"recording": True}
    monkeypatch.setattr(window.recorder_widget, "is_recording", lambda: state["recording"])

    def finish():
        state["recording"] = False
        return str(path)
    monkeypatch.setattr(window.recorder_widget, "finish_recording", finish)

    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: answers.pop(0))
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and state["recording"]

    event = QCloseEvent()
    window.closeEvent(event)
    assert event.isAccepted()
    from application import queue_store
    assert [i.source_path for i in queue_store.load_items()] == [str(path)]
