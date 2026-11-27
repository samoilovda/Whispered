"""Remove the text an ASR engine invents on silence or loops on.

whisper.cpp on a participant's own Zoom track (mostly silence) produces
two kinds of garbage, both seen on the 2026-11-27 recording:

* credit lines from its subtitle training data ("Корректор А.Семкин",
  "Добавил субтитры DimaTorzok" — 27 times on one 25-minute track run
  without VAD, "Продолжение следует...");
* loops: one phrase repeated dozens of times inside a segment or across
  consecutive segments.

VAD and ``no_context`` prevent most of it; this filter is the last line.
It is deliberately conservative: a real "да, да, да" or a repeated short
answer survives, only runs of three or more identical phrases of at least
two words collapse, and a whole segment is dropped only when it is a known
credit line or lies on audio the VAD called silence.

Pure functions, Qt-free.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Sequence, Tuple

from domain.speech_windows import Interval, overlap_seconds
from domain.transcription import Segment

# Credit lines and outros Whisper learned from subtitled video. Matched on
# normalized text; a segment that is nothing but one of these is dropped.
_CREDIT_PATTERNS = (
    r"корректор\w*\s+[а-яa-z]\.?\s*\w+",
    r"редактор\w*\s+субтитр\w*",
    r"субтитр\w*\s+(сделал|создал|подготовил|подогнал|делал)\w*",
    r"субтитр\w*\s+создавал\w*\s+сообществ\w*",
    r"(добавил|сделал|подготовил|перевел)\w*\s+субтитр\w*",
    r"amara\s*org",
    r"dimatorzok",
    r"продолжение\s+следует",
    r"спасибо\s+за\s+просмотр",
    r"подпис\w+\s+на\s+канал",
    r"ставьте\s+лайк\w*",
    r"до\s+новых\s+встреч\w*",
    r"с\s+вами\s+был\w*",
    r"динамичная\s+музыка",
    r"музыкальная\s+заставка",
    r"аплодисменты",
)
_CREDIT_RE = re.compile("|".join(f"(?:{p})" for p in _CREDIT_PATTERNS))
_WORD_RE = re.compile(r"[\w'-]+", re.UNICODE)


def normalize(text: str) -> str:
    """Lowercase, ё→е, punctuation to spaces, collapsed whitespace."""
    text = text.lower().replace("ё", "е")
    return " ".join(_WORD_RE.findall(text))


@dataclass
class FilterReport:
    """What the filter removed, for meta.json and tests."""

    dropped_credit: int = 0
    dropped_silence: int = 0
    dropped_repeat_segments: int = 0
    collapsed_loops: int = 0
    examples: List[str] = field(default_factory=list)

    def note(self, text: str) -> None:
        if len(self.examples) < 10:
            self.examples.append(text.strip()[:120])

    def as_dict(self) -> Dict[str, object]:
        return {
            "dropped_credit_lines": self.dropped_credit,
            "dropped_on_silence": self.dropped_silence,
            "dropped_repeated_segments": self.dropped_repeat_segments,
            "collapsed_loops": self.collapsed_loops,
            "examples": list(self.examples),
        }

    def merge(self, other: "FilterReport") -> None:
        self.dropped_credit += other.dropped_credit
        self.dropped_silence += other.dropped_silence
        self.dropped_repeat_segments += other.dropped_repeat_segments
        self.collapsed_loops += other.collapsed_loops
        for example in other.examples:
            self.note(example)


def is_credit_line(text: str) -> bool:
    """True when the text is (almost) only a known subtitle credit/outro."""
    norm = normalize(text)
    if not norm:
        return False
    stripped = _CREDIT_RE.sub(" ", norm)
    leftover = [w for w in stripped.split() if len(w) > 1]
    return len(leftover) <= 2 and stripped != norm


def collapse_loops(text: str, min_repeats: int = 3, max_ngram: int = 24) -> Tuple[str, int]:
    """Collapse a phrase repeated ``min_repeats``+ times in a row to one copy.

    Works on whitespace tokens so punctuation survives. Single-word repeats
    only collapse at five or more ("да да да" is speech, twenty "да" is not).
    Returns the new text and the number of collapsed runs.
    """
    tokens = text.split()
    if len(tokens) < min_repeats:
        return text, 0
    keys = [normalize(t) for t in tokens]
    collapsed = 0
    out_tokens: List[str] = []
    i = 0
    while i < len(tokens):
        best_n = 0
        best_reps = 0
        for n in range(1, max_ngram + 1):
            if i + n * min_repeats > len(tokens):
                break
            unit = keys[i:i + n]
            if not any(unit):
                continue
            reps = 1
            while keys[i + reps * n: i + (reps + 1) * n] == unit:
                reps += 1
            needed = 5 if n == 1 else min_repeats
            if reps >= needed and reps * n > best_reps * max(best_n, 1):
                best_n, best_reps = n, reps
        if best_n:
            out_tokens.extend(tokens[i:i + best_n])
            i += best_n * best_reps
            collapsed += 1
        else:
            out_tokens.append(tokens[i])
            i += 1
    return " ".join(out_tokens), collapsed


def filter_segments(
    segments: Sequence[Segment],
    speech: Optional[Sequence[Interval]] = None,
    *,
    min_speech_ratio: float = 0.2,
    repeat_window: float = 60.0,
) -> Tuple[List[Segment], FilterReport]:
    """Apply every filter to one speaker's segments (sorted by time).

    ``speech``: VAD speech intervals of the same track, sorted and merged.
    A segment with less than ``min_speech_ratio`` of its span on speech is
    text on silence and is dropped. Pass ``None`` when no VAD ran.

    A segment whose normalized text (3+ words) equals one of the two
    previous kept segments within ``repeat_window`` seconds is a loop across
    segments and is dropped.
    """
    report = FilterReport()
    kept: List[Segment] = []
    for seg in segments:
        text = seg.text.strip()
        if not text:
            continue
        if is_credit_line(text):
            report.dropped_credit += 1
            report.note(text)
            continue
        if speech is not None and seg.end > seg.start:
            covered = overlap_seconds(seg.start, seg.end, speech)
            if covered / (seg.end - seg.start) < min_speech_ratio:
                report.dropped_silence += 1
                report.note(text)
                continue
        new_text, collapsed = collapse_loops(text)
        if collapsed:
            report.collapsed_loops += collapsed
            report.note(text)
            seg = replace(seg, text=new_text, words=[])
        norm = normalize(seg.text)
        if len(norm.split()) >= 3:
            recent = [k for k in kept[-2:] if seg.start - k.end <= repeat_window]
            if any(normalize(k.text) == norm for k in recent):
                report.dropped_repeat_segments += 1
                report.note(seg.text)
                continue
        kept.append(seg)
    return kept, report
