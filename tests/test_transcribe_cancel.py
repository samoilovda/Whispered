"""Cancelling a desktop transcription leaves no copy of the audio behind and
no FFmpeg running. Real child process, fake ffmpeg, no model."""

from __future__ import annotations

import os
import sys
import tempfile
import time

import pytest

from core.transcribe_pipeline import run_transcription
from domain.cancellation import OperationCancelled

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="shell-script ffmpeg")


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_cancel_during_conversion_removes_the_audio_and_stops_ffmpeg(monkeypatch, tmp_path):
    temp, bin_dir, pid_file = tmp_path / "tmp", tmp_path / "bin", tmp_path / "pid"
    temp.mkdir()
    bin_dir.mkdir()
    ffmpeg = bin_dir / "ffmpeg"
    ffmpeg.write_text(
        "#!/bin/sh\nfor out; do :; done\nhead -c 100000 /dev/zero > \"$out\"\n"
        f"echo $$ > {pid_file}.new && mv {pid_file}.new {pid_file}\nexec sleep 60\n")
    ffmpeg.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("TMPDIR", str(temp))
    monkeypatch.setattr(tempfile, "tempdir", None)
    source = tmp_path / "meeting.m4a"
    source.write_bytes(b"\0" * 64)

    deadline = time.monotonic() + 60
    with pytest.raises(OperationCancelled):
        run_transcription(
            on_progress=lambda *_a: None,
            is_cancelled=lambda: pid_file.exists() or time.monotonic() > deadline,
            filepath=str(source), model_name="tiny", language="en", translate=False,
            n_threads=1, enable_diarization=False, num_speakers=None,
        )
    assert pid_file.exists(), "the fake ffmpeg never ran"
    assert list(temp.iterdir()) == []
    pid = int(pid_file.read_text())
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(pid)
