"""Post-decode repetition/loop detector and single-retry guard.

Catches Whisper repetition loops anywhere in a recording (not only after
silence):

* runs of >= ``min_repeat_segments`` consecutive segments with identical or
  nearly identical normalized text (case, punctuation, whitespace ignored);
* period-2 alternating runs of >= 3 consecutive pairs (A, B, A, B, A, B);
* single segments containing a repeated n-gram loop.

For each detected window, calls ``retry_fn(start_sec, end_sec)`` at most once
so the caller can re-decode that span with ``temperature > 0``. If the retry
still loops (or returns nothing), leaves one instance and removes duplicates.

Pure, Qt-free, IO-free; never retains or logs user transcript text.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, replace
from typing import Callable, List, Optional, Sequence, Tuple

from domain.hallucination import collapse_loops, normalize
from domain.transcription import Segment

DEFAULT_MIN_REPEAT_SEGMENTS = 3
DEFAULT_SIMILARITY_THRESHOLD = 0.88
DEFAULT_MIN_RETRY_SPAN_SECONDS = 0.2
DEFAULT_MAX_GAP_SECONDS = 35.0
_FUZZY_MIN_CHARS = 16
_FUZZY_MIN_WORDS = 3
_MIN_ALTERNATING_PAIRS = 3
_DIGITS_RE = re.compile(r"\d+")


@dataclass
class RepetitionReport:
    """Counters for the repetition guard (no user text stored)."""

    windows_detected: int = 0
    windows_retried: int = 0
    removed_repeats: int = 0


def texts_similar(
    a: str,
    b: str,
    *,
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
) -> bool:
    """True when two segment texts are identical or nearly identical after normalization."""
    na = normalize(a)
    nb = normalize(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if min(len(na), len(nb)) < _FUZZY_MIN_CHARS:
        return False
    if min(len(na.split()), len(nb.split())) < _FUZZY_MIN_WORDS:
        return False
    if _DIGITS_RE.findall(na) != _DIGITS_RE.findall(nb):
        return False
    return difflib.SequenceMatcher(None, na, nb).ratio() >= similarity_threshold


def has_intra_segment_loop(
    text: str,
    *,
    min_repeats: int = 3,
    max_ngram: int = 24,
) -> bool:
    """True when one n-gram repeats enough consecutive times inside a segment."""
    _, collapsed = collapse_loops(text, min_repeats=min_repeats, max_ngram=max_ngram)
    return collapsed > 0


def _match_period1_run(
    segments: Sequence[Segment],
    start: int,
    *,
    min_repeat_segments: int,
    similarity_threshold: float,
    max_gap_sec: float = DEFAULT_MAX_GAP_SECONDS,
) -> int:
    """Return end index of a period-1 repeat run starting at ``start``, or 0."""
    n = len(segments)
    anchor = segments[start].text
    j = start + 1
    while j < n:
        if max_gap_sec > 0.0 and (segments[j].start - segments[j - 1].end) > max_gap_sec:
            break
        if not texts_similar(
            anchor, segments[j].text, similarity_threshold=similarity_threshold
        ):
            break
        j += 1
    # Short replies ("Да.", "Угу.") legitimately follow each other in a
    # dialogue: like collapse_loops, demand five before calling it a loop.
    needed = min_repeat_segments
    if len(normalize(anchor).split()) < _FUZZY_MIN_WORDS:
        needed = max(needed, 5)
    return j if (j - start) >= needed else 0


def _match_period2_run(
    segments: Sequence[Segment],
    start: int,
    *,
    similarity_threshold: float,
    max_gap_sec: float = DEFAULT_MAX_GAP_SECONDS,
) -> int:
    """Return end index of an alternating (A, B)x3+ loop starting at ``start``, or 0."""
    n = len(segments)
    min_len = _MIN_ALTERNATING_PAIRS * 2
    if start + min_len > n:
        return 0
    if max_gap_sec > 0.0 and (segments[start + 1].start - segments[start].end) > max_gap_sec:
        return 0
    first = segments[start].text
    second = segments[start + 1].text
    if texts_similar(first, second, similarity_threshold=similarity_threshold):
        return 0
    pairs = 1
    idx = start + 2
    while idx + 1 < n:
        if max_gap_sec > 0.0 and (
            (segments[idx].start - segments[idx - 1].end) > max_gap_sec
            or (segments[idx + 1].start - segments[idx].end) > max_gap_sec
        ):
            break
        if not (
            texts_similar(first, segments[idx].text, similarity_threshold=similarity_threshold)
            and texts_similar(second, segments[idx + 1].text, similarity_threshold=similarity_threshold)
        ):
            break
        pairs += 1
        idx += 2
    if pairs < _MIN_ALTERNATING_PAIRS:
        return 0
    # Consume a trailing half-pair if it also matches the first item.
    if (
        idx < n
        and (max_gap_sec <= 0.0 or (segments[idx].start - segments[idx - 1].end) <= max_gap_sec)
        and texts_similar(first, segments[idx].text, similarity_threshold=similarity_threshold)
    ):
        idx += 1
    return idx


def find_repetition_windows(
    segments: Sequence[Segment],
    *,
    min_repeat_segments: int = DEFAULT_MIN_REPEAT_SEGMENTS,
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    max_gap_sec: float = DEFAULT_MAX_GAP_SECONDS,
) -> List[Tuple[int, int]]:
    """Return disjoint ``[start_idx, end_idx)`` slices that exhibit repetition loops."""
    windows: List[Tuple[int, int]] = []
    n = len(segments)
    i = 0
    while i < n:
        end1 = _match_period1_run(
            segments,
            i,
            min_repeat_segments=min_repeat_segments,
            similarity_threshold=similarity_threshold,
            max_gap_sec=max_gap_sec,
        )
        if end1:
            windows.append((i, end1))
            i = end1
            continue

        end2 = _match_period2_run(
            segments,
            i,
            similarity_threshold=similarity_threshold,
            max_gap_sec=max_gap_sec,
        )
        if end2:
            windows.append((i, end2))
            i = end2
            continue

        if has_intra_segment_loop(segments[i].text):
            windows.append((i, i + 1))
            i += 1
            continue

        i += 1
    return windows


def _collapse_segment_text(seg: Segment) -> Tuple[Segment, int]:
    """Collapse any intra-segment n-gram loop in ``seg``; return ``(seg, collapsed_runs)``."""
    new_text, collapsed = collapse_loops(seg.text)
    if not collapsed:
        return seg, 0
    return replace(seg, text=new_text, words=[]), collapsed


def deduplicate_window(
    segments: Sequence[Segment],
    *,
    min_repeat_segments: int = DEFAULT_MIN_REPEAT_SEGMENTS,
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    max_gap_sec: float = DEFAULT_MAX_GAP_SECONDS,
) -> Tuple[List[Segment], int]:
    """Keep one instance of each repeated run and collapse intra-segment loops."""
    out: List[Segment] = []
    removed = 0
    n = len(segments)
    i = 0
    while i < n:
        end1 = _match_period1_run(
            segments,
            i,
            min_repeat_segments=min_repeat_segments,
            similarity_threshold=similarity_threshold,
            max_gap_sec=max_gap_sec,
        )
        if end1:
            kept, collapsed = _collapse_segment_text(segments[i])
            out.append(kept)
            removed += (end1 - i - 1) + collapsed
            i = end1
            continue

        end2 = _match_period2_run(
            segments,
            i,
            similarity_threshold=similarity_threshold,
            max_gap_sec=max_gap_sec,
        )
        if end2:
            first, c1 = _collapse_segment_text(segments[i])
            second, c2 = _collapse_segment_text(segments[i + 1])
            out.append(first)
            out.append(second)
            removed += (end2 - i - 2) + c1 + c2
            i = end2
            continue

        kept, collapsed = _collapse_segment_text(segments[i])
        out.append(kept)
        removed += collapsed
        i += 1
    return out, removed


def guard_repetitions(
    segments: Sequence[Segment],
    *,
    retry_fn: Optional[Callable[[float, float], Optional[Sequence[Segment]]]] = None,
    min_repeat_segments: int = DEFAULT_MIN_REPEAT_SEGMENTS,
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    min_retry_span_sec: float = DEFAULT_MIN_RETRY_SPAN_SECONDS,
    max_gap_sec: float = DEFAULT_MAX_GAP_SECONDS,
) -> Tuple[List[Segment], RepetitionReport]:
    """Detect repetition loops, retry each window once, and deduplicate if needed."""
    windows = find_repetition_windows(
        segments,
        min_repeat_segments=min_repeat_segments,
        similarity_threshold=similarity_threshold,
        max_gap_sec=max_gap_sec,
    )
    report = RepetitionReport()
    if not windows:
        return list(segments), report

    out: List[Segment] = []
    cursor = 0
    for start_idx, end_idx in windows:
        if start_idx > cursor:
            out.extend(segments[cursor:start_idx])
        report.windows_detected += 1

        orig_slice = list(segments[start_idx:end_idx])
        win_start = orig_slice[0].start
        win_end = orig_slice[-1].end

        candidate: Optional[List[Segment]] = None
        if retry_fn is not None and (win_end - win_start) >= min_retry_span_sec:
            report.windows_retried += 1
            retried = retry_fn(win_start, win_end)
            if retried:
                candidate = list(retried)

        if candidate:
            still_looping = bool(
                find_repetition_windows(
                    candidate,
                    min_repeat_segments=min_repeat_segments,
                    similarity_threshold=similarity_threshold,
                    max_gap_sec=max_gap_sec,
                )
            )
            if not still_looping:
                out.extend(candidate)
                report.removed_repeats += max(1, len(orig_slice) - len(candidate))
            else:
                deduped, inner_removed = deduplicate_window(
                    candidate,
                    min_repeat_segments=min_repeat_segments,
                    similarity_threshold=similarity_threshold,
                    max_gap_sec=max_gap_sec,
                )
                out.extend(deduped)
                report.removed_repeats += max(inner_removed, len(orig_slice) - len(deduped))
        else:
            deduped, inner_removed = deduplicate_window(
                orig_slice,
                min_repeat_segments=min_repeat_segments,
                similarity_threshold=similarity_threshold,
                max_gap_sec=max_gap_sec,
            )
            out.extend(deduped)
            report.removed_repeats += inner_removed

        cursor = end_idx

    if cursor < len(segments):
        out.extend(segments[cursor:])

    return out, report
