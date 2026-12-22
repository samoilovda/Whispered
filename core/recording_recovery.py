"""Keep and find the audio of recordings that never finished.

Qt-free. ``core.recorder`` writes to ``REC_….wav.part`` and renames it when
the recording stops cleanly. After a disk error, a crash or a power cut the
file that is left still holds everything recorded so far: it must never be
deleted, only made readable (its header may lag behind the data) and
offered to the user.
"""

from __future__ import annotations

import os
import struct
import time
from pathlib import Path
from typing import Optional

from core.logger import get_logger
from core.paths import data_dir

logger = get_logger(__name__)

PART_SUFFIX = ".wav.part"
PARTIAL_SUFFIX = ".partial.wav"

_HEADER_BYTES = 44           # what ``wave`` writes for PCM: RIFF + fmt + data
_BYTES_PER_SECOND = 32_000   # 16 kHz mono int16, the recorder's only format
# A running recording is written ten times a second; a file touched more
# recently than this may belong to another open copy of the app.
_ACTIVE_SECONDS = 5.0


def recordings_dir() -> Path:
    """Where the app's own microphone recordings are kept."""
    return data_dir() / "recordings"


def is_own_recording(path: str | Path) -> bool:
    return Path(path).parent == recordings_dir()


def audio_bytes(path: str | Path) -> int:
    """Bytes of audio after the WAV header (0 if there is none or no file)."""
    try:
        return max(0, os.path.getsize(path) - _HEADER_BYTES)
    except OSError:
        return 0


def audio_seconds(path: str | Path) -> float:
    return audio_bytes(path) / _BYTES_PER_SECOND


def repair_header(path: str | Path) -> None:
    """Make the header describe the audio that is really in the file. Only
    touches the plain PCM header the recorder itself writes."""
    size = audio_bytes(path)
    if size <= 0 or size > 0xFFFFFFFF - 36:
        return
    with open(path, "r+b") as handle:
        header = handle.read(_HEADER_BYTES)
        if header[:4] != b"RIFF" or header[8:12] != b"WAVE" or header[36:40] != b"data":
            return
        size -= size % 2
        if struct.unpack("<L", header[40:44])[0] == size:
            return
        handle.seek(4)
        handle.write(struct.pack("<L", 36 + size))
        handle.seek(40)
        handle.write(struct.pack("<L", size))


def keep_partial(part: str | Path) -> Optional[str]:
    """Turn an unfinished ``.part`` into a playable ``REC_….partial.wav`` and
    return where the audio is now — the ``.part`` itself if it can't be
    renamed. ``None`` only when it holds no audio (such a file is removed)."""
    part = Path(part)
    try:
        size = part.stat().st_size
    except FileNotFoundError:
        return None
    except OSError as exc:
        # The volume is unreachable: the audio may well be there.
        logger.warning("Cannot look at the unfinished recording %s: %s", part, exc)
        return str(part)
    if size <= _HEADER_BYTES:
        try:
            part.unlink()
        except OSError as exc:
            logger.debug("Could not remove the empty %s: %s", part, exc)
        return None
    try:
        repair_header(part)
    except OSError as exc:
        logger.warning("Could not repair the header of %s: %s", part, exc)
    stem = part.name.removesuffix(PART_SUFFIX)
    target = part.with_name(stem + PARTIAL_SUFFIX)
    n = 2
    while target.exists():
        target = part.with_name(f"{stem}-{n}{PARTIAL_SUFFIX}")
        n += 1
    try:
        os.rename(part, target)
    except OSError as exc:
        logger.warning("Could not rename the unfinished recording %s: %s", part, exc)
        return str(part)
    return str(target)


def find_unprocessed(known: "set[str]", dismissed: "set[str]") -> list[Path]:
    """The app's own recordings nobody has dealt with, oldest first: not in
    *known* (source paths of records, queue items and finished work), not
    in *dismissed* (file names), at least a second long. Changes nothing."""
    folder = recordings_dir()
    if not folder.is_dir():
        return []
    found = []
    for path in sorted(folder.iterdir()):
        if not path.name.startswith("REC_") or not path.name.endswith((".wav", PART_SUFFIX)):
            continue
        if str(path) in known or path.name in dismissed or audio_seconds(path) < 1.0:
            continue
        try:
            if time.time() - path.stat().st_mtime < _ACTIVE_SECONDS:
                continue
        except OSError:
            continue
        found.append(path)
    return found
