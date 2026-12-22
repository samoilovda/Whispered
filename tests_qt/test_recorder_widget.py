"""The recorder page when the disk gives out mid-recording (real signals
across the writer thread; sounddevice is a stand-in, nothing is captured)."""

from __future__ import annotations

import sys
import time
import types

import pytest

from ui.recorder_widget import RecorderWidget


class _Stream:
    last = None

    def __init__(self, *, callback, **_kwargs):
        self.callback = callback
        _Stream.last = self

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        pass


@pytest.fixture
def widget(monkeypatch, tmp_path, process_events):
    fake = types.ModuleType("sounddevice")
    fake.InputStream = _Stream
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    monkeypatch.setattr("core.recorder._DATA_DIR", tmp_path)
    w = RecorderWidget()
    yield w
    w.shutdown()
    w.deleteLater()
    process_events()


def test_a_write_error_stops_the_recording_and_shows_where_the_audio_is(
        widget, tmp_path, process_events):
    import numpy as np

    errors, ready = [], []
    widget.error.connect(errors.append)
    widget.file_ready.connect(ready.append)
    widget.toggle_recording()
    rec = widget._recorder
    block = np.ones((1600, 1), dtype="int16")
    _Stream.last.callback(block, 1600, None, None)
    deadline = time.monotonic() + 5
    while rec.elapsed_seconds == 0 and time.monotonic() < deadline:
        time.sleep(0.01)

    def broken(_data):
        raise OSError(28, "No space left on device")
    rec._wav.writeframes = broken
    _Stream.last.callback(block, 1600, None, None)
    while not errors and time.monotonic() < deadline:
        process_events()

    assert not widget.is_recording()
    (kept,) = tmp_path.iterdir()
    assert len(errors) == 1 and str(kept) in errors[0]
    assert str(kept) in widget._status_label.text()
    assert ready == []
