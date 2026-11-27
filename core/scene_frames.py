"""Key frames of a recording's video: what was on screen, and when.

ffmpeg's scene score compares each frame with the previous one, so slow
scrolling through a shared page never crosses a threshold (8 frames in
25 minutes on the 2026-11-27 screen share). Instead every ``sample_every``
seconds a small grayscale thumbnail is decoded, and a frame is kept when it
differs from the *last kept* frame by more than ``threshold`` (mean absolute
difference, 0..1): accumulated change counts, a scroll triggers once it has
moved the page far enough. Kept moments are then saved at full size.

Qt-free; runs ffmpeg as a subprocess, blocking (call it off the UI thread).
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from core.external_tools import resolve_tool
from core.logger import get_logger
from domain.llm_package import Frame, frame_filename

logger = get_logger(__name__)

_THUMB_W, _THUMB_H = 160, 90


@dataclass(frozen=True)
class FrameParams:
    sample_every: float = 2.0   # seconds between compared thumbnails
    threshold: float = 0.02     # mean abs difference vs the last kept frame
    min_gap: float = 12.0       # never keep two frames closer than this
    max_frames: int = 200
    width: int = 1280           # saved JPEG width
    quality: int = 4            # ffmpeg -q:v (2 best .. 31 worst)


def _ffmpeg() -> str:
    exe = resolve_tool("ffmpeg")
    if not exe:
        raise RuntimeError("ffmpeg not found")
    return exe


def select_moments(
    thumbs: List[bytes], step: float, params: FrameParams
) -> List[float]:
    """Pure selection over equally spaced grayscale thumbnails."""
    kept: List[float] = []
    last: Optional[bytes] = None
    for i, thumb in enumerate(thumbs):
        t = i * step
        if last is None:
            kept.append(t)
            last = thumb
            continue
        if kept and t - kept[-1] < params.min_gap:
            continue
        n = min(len(thumb), len(last))
        if n == 0:
            continue
        diff = sum(abs(a - b) for a, b in zip(thumb[:n], last[:n])) / (255.0 * n)
        if diff >= params.threshold:
            kept.append(t)
            last = thumb
    if len(kept) > params.max_frames:
        stride = len(kept) / params.max_frames
        kept = [kept[int(i * stride)] for i in range(params.max_frames)]
    return kept


def _thumbnails(video: Path, params: FrameParams, timeout: Optional[float]) -> List[bytes]:
    cmd = [
        _ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(video),
        "-an", "-vf", f"fps=1/{params.sample_every},scale={_THUMB_W}:{_THUMB_H},format=gray",
        "-f", "rawvideo", "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed on {video.name}: {proc.stderr.decode(errors='replace')[-300:]}")
    size = _THUMB_W * _THUMB_H
    data = proc.stdout
    return [data[i:i + size] for i in range(0, len(data) - size + 1, size)]


def extract_frames(
    video: Path,
    out_dir: Path,
    params: FrameParams = FrameParams(),
    *,
    rel_prefix: str = "frames",
    timeout: Optional[float] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> List[Frame]:
    """Save key frames of ``video`` into ``out_dir``; return them in time order."""
    thumbs = _thumbnails(video, params, timeout)
    moments = select_moments(thumbs, params.sample_every, params)
    out_dir.mkdir(parents=True, exist_ok=True)
    frames: List[Frame] = []
    for index, t in enumerate(moments, start=1):
        if is_cancelled is not None and is_cancelled():
            break
        name = frame_filename(index, t)
        target = out_dir / name
        cmd = [
            _ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
            "-vf", f"scale={params.width}:-2", "-q:v", str(params.quality), str(target),
        ]
        result = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
        if result.returncode == 0 and target.is_file():
            frames.append(Frame(time=t, file=f"{rel_prefix}/{name}"))
        else:
            logger.warning("Frame at %.1fs not saved: %s", t, result.stderr.decode(errors="replace")[-200:])
    return frames
