"""Plan the audio windows an ASR engine sees, from VAD speech intervals.

Pure timeline arithmetic (no audio, no Qt) shared by the Zoom multitrack
pipeline and its benchmark. A participant's own Zoom track is mostly
silence; whisper.cpp invents text on long silence (loops such as
"Корректор А.Семкин"), so only speech plus a little context is sent.

The opposite failure is cutting too tight: whisper and GigaAM both lose
words at hard cuts and when natural pauses between phrases disappear
(habr.com/ru/articles/1042574 measured +6-8 WER points for VAD-cut audio).
So short pauses stay inside a window as real audio, every window gets
context padding, and a window grows up to ``max_window`` seconds before a
new one starts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Sequence, Tuple

Interval = Tuple[float, float]


@dataclass(frozen=True)
class WindowPlan:
    """How to cut one track into ASR windows."""

    pad: float = 0.3          # context added before and after each speech run
    merge_gap: float = 1.5    # pauses shorter than this stay inside one window
    max_window: float = 28.0  # GigaAM accepts up to ~25-30 s; whisper is fine with any
    min_speech: float = 0.25  # drop VAD blips shorter than this


def normalize_intervals(intervals: Iterable[Interval]) -> List[Interval]:
    """Sort, clip negatives and merge overlapping intervals."""
    out: List[Interval] = []
    for start, end in sorted((max(0.0, s), max(0.0, e)) for s, e in intervals):
        if end <= start:
            continue
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def plan_windows(
    speech: Sequence[Interval],
    duration: float,
    plan: WindowPlan = WindowPlan(),
) -> List[Interval]:
    """Group speech intervals into padded windows on the track's timeline.

    A speech run longer than ``max_window`` is split into equal parts so no
    window exceeds the limit. Windows never overlap and stay inside
    ``[0, duration]``.
    """
    runs = [(s, e) for s, e in normalize_intervals(speech) if e - s >= plan.min_speech]
    windows: List[Interval] = []
    cur_start = cur_end = None
    for start, end in runs:
        if cur_start is not None and cur_end is not None:
            if start - cur_end < plan.merge_gap and end - cur_start <= plan.max_window - 2 * plan.pad:
                cur_end = end
                continue
            windows.extend(_split(cur_start, cur_end, plan))
        cur_start, cur_end = start, end
    if cur_start is not None and cur_end is not None:
        windows.extend(_split(cur_start, cur_end, plan))

    padded: List[Interval] = []
    for start, end in windows:
        s = max(0.0, start - plan.pad)
        e = min(duration, end + plan.pad) if duration > 0 else end + plan.pad
        if padded and s < padded[-1][1]:
            # Share the gap between neighbours instead of overlapping:
            # overlapping audio would be transcribed twice.
            mid = (padded[-1][1] + s) / 2
            mid = max(mid, padded[-1][0])
            padded[-1] = (padded[-1][0], mid)
            s = mid
        if e > s:
            padded.append((s, e))
    return padded


def _split(start: float, end: float, plan: WindowPlan) -> List[Interval]:
    limit = max(1.0, plan.max_window - 2 * plan.pad)
    length = end - start
    if length <= limit:
        return [(start, end)]
    parts = int(length // limit) + 1
    step = length / parts
    return [(start + i * step, start + (i + 1) * step) for i in range(parts)]


def expand_intervals(intervals: Sequence[Interval], margin: float) -> List[Interval]:
    """Widen every interval by ``margin`` on both sides and merge."""
    return normalize_intervals((s - margin, e + margin) for s, e in intervals)


def overlap_seconds(start: float, end: float, intervals: Sequence[Interval]) -> float:
    """Seconds of ``[start, end]`` covered by sorted, non-overlapping intervals."""
    total = 0.0
    for s, e in intervals:
        if e <= start:
            continue
        if s >= end:
            break
        total += min(e, end) - max(s, start)
    return total
