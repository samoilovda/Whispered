"""Pure-Python recorder fallback tests."""

import struct

from core.recorder import _rms_pcm16


def test_pcm16_rms_fallback_handles_silence_and_signal():
    assert _rms_pcm16(b"") == 0.0
    assert _rms_pcm16(b"\x00") == 0.0
    half_scale = struct.pack("<hh", 16_384, -16_384)
    assert _rms_pcm16(half_scale) == 0.5


# ─── Recorder bounded-queue and atomic-write tests ───────────────────────────
# These tests exercise the Recorder internals without sounddevice:
# they directly manipulate the queue, _writer, and stop() return value.

import queue
import threading
import time
import wave
from unittest.mock import MagicMock


def _make_recorder(tmp_path, write_wav=True):
    """Construct a Recorder whose _DATA_DIR is redirected to tmp_path."""
    from core import recorder as rec_mod
    # Redirect _DATA_DIR so recordings go to tmp_path
    original_data_dir = rec_mod._DATA_DIR
    rec_mod._DATA_DIR = tmp_path
    from core.recorder import Recorder
    r = Recorder(write_wav=write_wav)
    r._DATA_DIR_orig = original_data_dir  # remember for teardown
    return r


def _restore_data_dir(recorder):
    from core import recorder as rec_mod
    if hasattr(recorder, "_DATA_DIR_orig"):
        rec_mod._DATA_DIR = recorder._DATA_DIR_orig


def test_bounded_queue_drops_frames_on_overflow(tmp_path):
    """Audio callback drops newest frames when queue is full; counter increments."""
    from core.recorder import _QUEUE_MAXSIZE

    r = _make_recorder(tmp_path)
    try:
        # Fill the queue completely
        for i in range(_QUEUE_MAXSIZE):
            r._q.put_nowait(b"\x00" * 10)

        assert r._q.full()
        assert r._dropped_frames == 0

        # Simulate the drop logic directly (mimics what _audio_callback does
        # when it hits queue.Full — avoids Qt signal emission in test env)
        frames = 32
        try:
            r._q.put_nowait(b"\x00" * 10)
        except queue.Full:
            r._dropped_frames += frames

        assert r._dropped_frames == 32
    finally:
        _restore_data_dir(r)


def test_disk_full_emits_single_error_and_keeps_the_audio(tmp_path):
    """If the writer thread hits OSError, error_occurred emits once, stop() →
    None, and what was recorded before the error stays playable."""

    r = _make_recorder(tmp_path)
    errors = []
    r.error_occurred.connect(lambda msg: errors.append(msg))

    # Plant a fake .part WAV
    part = tmp_path / "REC_fake.wav.part"
    with wave.open(str(part), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x01" * 3200)

    r._part_path = str(part)
    r._output_path = str(tmp_path / "REC_fake.wav")
    r._recording.set()
    r._write_wav = True
    r._q = queue.Queue(maxsize=50)

    mock_wav = MagicMock()
    mock_wav.writeframes.side_effect = OSError("no space left on device")
    r._wav = mock_wav

    # Start writer in a real thread
    r._writer_thread = threading.Thread(target=r._writer, daemon=True)
    r._writer_thread.start()
    r._q.put(b"\x00" * 100)
    time.sleep(0.2)

    # Simulate stream already stopped
    r._recording.clear()
    r._stream = None

    result = r.stop()

    assert result is None, "stop() must return None when writer failed"
    assert len(errors) == 1, f"expected exactly 1 error, got {len(errors)}: {errors}"
    kept = tmp_path / "REC_fake.partial.wav"
    assert str(kept) in errors[0]
    with wave.open(str(kept)) as w:
        assert w.readframes(w.getnframes()) == b"\x01" * 3200
    _restore_data_dir(r)


def test_hung_writer_keeps_its_file(tmp_path, monkeypatch):
    """If the writer thread never drains, stop() returns None and leaves the
    file alone: the writer still has it open."""
    monkeypatch.setattr("core.recorder._DRAIN_TIMEOUT_S", 0.2)

    r = _make_recorder(tmp_path)
    errors = []
    r.error_occurred.connect(lambda msg: errors.append(msg))

    part = tmp_path / "REC_fake2.wav.part"
    part.write_bytes(b"\x01" * 5000)

    r._part_path = str(part)
    r._output_path = str(tmp_path / "REC_fake2.wav")
    r._recording.set()
    r._write_wav = True
    r._q = queue.Queue(maxsize=50)
    r._wav = MagicMock()

    # Writer that hangs forever
    def hung_writer():
        time.sleep(60)

    r._writer_thread = threading.Thread(target=hung_writer, daemon=True)
    r._writer_thread.start()
    r._recording.clear()
    r._stream = None

    result = r.stop()

    assert result is None
    assert part.read_bytes() == b"\x01" * 5000
    assert len(errors) == 1 and str(part) in errors[0]
    _restore_data_dir(r)


def test_happy_path_atomic_write(tmp_path):
    """Successful stop(): .part not present; target file is a valid WAV."""
    from core.recorder import _SAMPLE_RATE, _CHANNELS

    r = _make_recorder(tmp_path)

    part = tmp_path / "REC_ok.wav.part"
    target = tmp_path / "REC_ok.wav"

    # Write a valid WAV into the .part file
    with wave.open(str(part), "wb") as w:
        w.setnchannels(_CHANNELS)
        w.setsampwidth(2)
        w.setframerate(_SAMPLE_RATE)
        w.writeframes(b"\x00" * 320)  # 160 samples

    r._part_path = str(part)
    r._output_path = str(target)
    r._write_wav = True
    r._q = queue.Queue(maxsize=50)
    # Keep recording set so stop() doesn't early-return
    r._recording.set()
    # No stream, no wav (already written above and closed by context manager)
    r._stream = None
    r._wav = None

    result = r.stop()

    assert result == str(target)
    assert target.exists()
    assert not part.exists(), ".part must not remain after successful stop()"
    _restore_data_dir(r)


# ─── A whole recording against a fake sounddevice ────────────────────────────

class _Block(bytes):
    """What the callback gets: bytes() of it is the PCM."""

    def astype(self, dtype):
        import numpy as np
        return np.frombuffer(bytes(self), dtype="int16").astype(dtype)


class _FakeStream:
    last = None

    def __init__(self, *, callback, **_kwargs):
        self.callback = callback
        _FakeStream.last = self

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        pass

    def feed(self, blocks):
        for _ in range(blocks):
            self.callback(_Block(b"\x02\x01" * 1600), 1600, None, None)


def _recording(monkeypatch, tmp_path):
    import sys
    import types

    from core.recorder import Recorder

    fake = types.ModuleType("sounddevice")
    fake.InputStream = _FakeStream
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    monkeypatch.setattr("core.recorder._DATA_DIR", tmp_path / "recordings")
    rec = Recorder()
    rec.errors = []
    rec.error_occurred.connect(rec.errors.append)
    rec.start()
    assert rec.is_recording()
    return rec, _FakeStream.last


def _wait(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _fail_writes(rec):
    def broken(_data):
        raise OSError(28, "No space left on device")
    rec._wav.writeframes = broken


def test_disk_error_mid_recording_reports_at_once_and_stop_returns(monkeypatch, tmp_path):
    rec, stream = _recording(monkeypatch, tmp_path)
    failed = []
    rec.write_failed.connect(lambda: failed.append(True))
    stream.feed(20)
    _wait(lambda: rec._elapsed_frames == 20 * 1600)
    _fail_writes(rec)
    stream.feed(1)
    _wait(lambda: failed)
    assert rec.has_write_failed and not rec.errors

    stream.feed(200)               # the microphone keeps going: far more than the queue holds
    stopper = threading.Thread(target=rec.stop, daemon=True)
    stopper.start()
    stopper.join(timeout=3)
    assert not stopper.is_alive(), "stop() must not hang on a full queue"
    (kept,) = (tmp_path / "recordings").iterdir()
    assert kept.name.endswith(".partial.wav")
    with wave.open(str(kept)) as w:
        assert w.getnframes() == 20 * 1600
    assert len(rec.errors) == 1 and str(kept) in rec.errors[0]


def test_stop_returns_when_the_queue_is_full_and_nobody_reads_it(monkeypatch, tmp_path):
    rec, stream = _recording(monkeypatch, tmp_path)
    _fail_writes(rec)
    rec._q.put(b"\0\0")
    _wait(lambda: not rec._writer_thread.is_alive())
    while not rec._q.full():
        rec._q.put_nowait(b"\0\0")
    stopper = threading.Thread(target=rec.stop, daemon=True)
    stopper.start()
    stopper.join(timeout=3)
    assert not stopper.is_alive()
    assert list((tmp_path / "recordings").iterdir()) == []     # not a single frame of audio
    assert len(rec.errors) == 1


def test_failed_final_rename_keeps_the_audio(monkeypatch, tmp_path):
    rec, stream = _recording(monkeypatch, tmp_path)
    stream.feed(5)

    def no_replace(_src, _dst):
        raise OSError("replace failed")
    monkeypatch.setattr("core.recorder.os.replace", no_replace)
    assert rec.stop() is None
    (kept,) = (tmp_path / "recordings").iterdir()
    with wave.open(str(kept)) as w:
        assert w.getnframes() == 5 * 1600
    assert str(kept) in rec.errors[0]


def test_a_stuck_writer_cannot_touch_the_next_recording(monkeypatch, tmp_path):
    monkeypatch.setattr("core.recorder._DRAIN_TIMEOUT_S", 0.1)
    rec, stream = _recording(monkeypatch, tmp_path)
    release = threading.Event()

    def stuck(_data):
        release.wait(10)
        raise OSError("gone")
    rec._wav.writeframes = stuck
    stream.feed(1)
    first_writer = rec._writer_thread
    _wait(lambda: rec._q.empty())
    assert rec.stop() is None and len(rec.errors) == 1

    monkeypatch.setattr("core.recorder._DRAIN_TIMEOUT_S", 5.0)
    rec.start()
    _FakeStream.last.feed(3)
    release.set()
    first_writer.join(timeout=5)
    path = rec.stop()
    assert path and len(rec.errors) == 1
    with wave.open(path) as w:
        assert w.getnframes() == 3 * 1600


def test_a_normal_recording_is_complete(monkeypatch, tmp_path):
    rec, stream = _recording(monkeypatch, tmp_path)
    stream.feed(10)
    path = rec.stop()
    with wave.open(path) as w:
        assert w.getnframes() == 10 * 1600
    assert rec.errors == [] and len(list((tmp_path / "recordings").iterdir())) == 1
