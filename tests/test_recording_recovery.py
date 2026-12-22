"""Finding and repairing recordings that never finished (synthetic audio)."""

from __future__ import annotations

import os
import struct
import wave

import pytest

from core import recording_recovery as rr


@pytest.fixture
def folder(monkeypatch, tmp_path):
    monkeypatch.setattr(rr, "data_dir", lambda: tmp_path)
    made = tmp_path / "recordings"
    made.mkdir()
    return made


def _wav(path, seconds=2.0, age=3600):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16_000)
        w.writeframes(b"\x01\x02" * int(16_000 * seconds))
    stamp = path.stat().st_mtime - age
    os.utime(path, (stamp, stamp))
    return path


def test_finds_only_what_nobody_dealt_with(folder):
    part = _wav(folder / "REC_1.wav.part")
    loose = _wav(folder / "REC_2.wav")
    done = _wav(folder / "REC_3.wav")
    _wav(folder / "REC_4.wav")                      # declined
    _wav(folder / "REC_5.wav.part", seconds=0.2)    # a mis-click
    _wav(folder / "REC_6.wav.part", age=0)          # being written right now
    _wav(folder / "other.wav")
    assert rr.find_unprocessed({str(done)}, {"REC_4.wav"}) == [part, loose]
    assert len(list(folder.iterdir())) == 7         # looking changes nothing


def test_no_folder_yet(monkeypatch, tmp_path):
    monkeypatch.setattr(rr, "data_dir", lambda: tmp_path)
    assert rr.find_unprocessed(set(), set()) == []


def test_a_header_that_lags_behind_the_data_is_repaired(folder):
    part = _wav(folder / "REC_1.wav.part", seconds=2.0)
    with open(part, "r+b") as handle:               # as after a power cut
        handle.seek(40)
        handle.write(struct.pack("<L", 3200))
    kept = rr.keep_partial(part)
    assert kept == str(folder / "REC_1.partial.wav") and not part.exists()
    with wave.open(kept) as w:
        assert w.getnframes() == 32_000


def test_keep_partial_never_replaces_or_loses_a_file(folder, monkeypatch):
    first = _wav(folder / "REC_1.partial.wav", seconds=1.0)
    part = _wav(folder / "REC_1.wav.part", seconds=2.0)
    assert rr.keep_partial(part) == str(folder / "REC_1-2.partial.wav")
    assert rr.audio_seconds(first) == 1.0

    stuck = _wav(folder / "REC_2.wav.part")

    def no_rename(_a, _b):
        raise OSError("read-only")
    monkeypatch.setattr(rr.os, "rename", no_rename)
    assert rr.keep_partial(stuck) == str(stuck) and stuck.exists()
