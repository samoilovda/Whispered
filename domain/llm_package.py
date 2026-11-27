"""The "package for LLMs": a transcript laid out for Claude, Codex and the
Creatio/Clarus pipelines rather than for a human reader.

Pure rendering (Qt-free, no IO): ``application/llm_package.py`` writes the
files. The format is described in ``docs/LLM_PACKAGE.md``; bump
``SCHEMA_VERSION`` on any incompatible change.

* ``transcript.md`` — paragraphs "[мм:сс] Имя: текст", unsure passages in
  ``[? … ?]``, screen frames linked inline at their moment;
* ``transcript.json`` — every segment with speaker, timing, confidence and
  words (engine word timings, or interpolated when the engine gives none);
* ``meta.json`` — source, engine, parameters, filters, timings.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from domain.paragraphs import group_paragraphs
from domain.transcription import LOW_CONFIDENCE, ScoredWord, Segment, TranscriptionResult

SCHEMA_VERSION = 1
TRANSCRIPT_SCHEMA = f"whispered.llm_package.transcript/{SCHEMA_VERSION}"
META_SCHEMA = f"whispered.llm_package.meta/{SCHEMA_VERSION}"
# GigaAM word confidences (exp of mean token log-probability) below this
# read as "check this". Chosen so a clean recording marks a few percent of
# words: on 2026-11-27 it marked ~3 % of words, mostly names and mumbles.
LOW_WORD_CONFIDENCE = 0.5
UNSURE_OPEN = "[?"
UNSURE_CLOSE = "?]"


@dataclass(frozen=True)
class Frame:
    """One screen frame saved under ``frames/``."""

    time: float
    file: str  # relative to the package root, e.g. "frames/0003_05-12.jpg"


@dataclass(frozen=True)
class SpeakerInfo:
    id: str
    name: str
    zoom_name: str = ""
    source_file: str = ""


@dataclass
class PackageInput:
    """Everything the renderer needs; built by the caller from a pipeline run."""

    title: str
    result: TranscriptionResult
    speakers: List[SpeakerInfo]
    frames: List[Frame] = field(default_factory=list)
    source_summary: str = ""   # one line for the transcript header
    engine_summary: str = ""   # one line for the transcript header


def format_ts(seconds: float, with_hours: bool = False) -> str:
    """``мм:сс``, or ``ч:мм:сс`` when ``with_hours`` (recordings over an hour)."""
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if with_hours:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{h * 60 + m:02d}:{s:02d}"


def interpolate_words(seg: Segment) -> List[ScoredWord]:
    """Split a segment's text into words with times spread by length.

    For engines that give only segment timing (whisper.cpp in the default
    flow, where word timestamps glue Cyrillic words). Every word carries the
    segment's confidence.
    """
    tokens = seg.text.split()
    if not tokens:
        return []
    weights = [len(t) + 1 for t in tokens]
    total = sum(weights)
    span = max(seg.end - seg.start, 0.0)
    out: List[ScoredWord] = []
    cursor = seg.start
    for tok, w in zip(tokens, weights):
        dur = span * w / total
        out.append(ScoredWord(start=cursor, end=cursor + dur, text=tok, confidence=seg.confidence))
        cursor += dur
    return out


def segment_words(seg: Segment) -> Tuple[List[ScoredWord], str]:
    """Words of a segment and how their timing was obtained."""
    if seg.words and all(isinstance(w, ScoredWord) for w in seg.words):
        return [w for w in seg.words if isinstance(w, ScoredWord)], "model"
    if seg.words:
        return [ScoredWord(w.start, w.end, w.text, seg.confidence) for w in seg.words], "model"
    return interpolate_words(seg), "interpolated"


def is_unsure_segment(seg: Segment) -> bool:
    return seg.confidence is not None and seg.confidence < LOW_CONFIDENCE


def marked_text(seg: Segment) -> str:
    """Segment text with unsure passages wrapped in ``[? … ?]``.

    With per-word confidence (GigaAM) only the unsure words are wrapped,
    runs of them together; otherwise a low-confidence segment is wrapped
    whole.
    """
    text = " ".join(seg.text.split())
    words = seg.words
    scored = bool(words) and all(isinstance(w, ScoredWord) and w.confidence is not None for w in words)
    if scored and any(
        isinstance(w, ScoredWord) and w.confidence is not None and w.confidence < LOW_WORD_CONFIDENCE
        for w in words
    ):
        parts: List[str] = []
        run: List[str] = []
        for w in words:
            assert isinstance(w, ScoredWord)
            conf = w.confidence if w.confidence is not None else 1.0
            if conf < LOW_WORD_CONFIDENCE:
                run.append(w.text)
                continue
            if run:
                parts.append(f"{UNSURE_OPEN}{' '.join(run)}{UNSURE_CLOSE}")
                run = []
            parts.append(w.text)
        if run:
            parts.append(f"{UNSURE_OPEN}{' '.join(run)}{UNSURE_CLOSE}")
        return " ".join(parts)
    if scored:
        return text
    if is_unsure_segment(seg) and text:
        return f"{UNSURE_OPEN}{text}{UNSURE_CLOSE}"
    return text


def render_markdown(pkg: PackageInput) -> str:
    """``transcript.md``: header, then one paragraph per speaker turn."""
    result = pkg.result
    hours = result.duration >= 3600
    names = {s.id: s.name for s in pkg.speakers}
    lines: List[str] = [f"# {pkg.title}", ""]
    if pkg.source_summary:
        lines.append(f"- Источник: {pkg.source_summary}")
    lines.append(f"- Длительность: {format_ts(result.duration, hours)}")
    if pkg.speakers:
        lines.append("- Участники: " + ", ".join(s.name for s in pkg.speakers))
    if pkg.engine_summary:
        lines.append(f"- Распознавание: {pkg.engine_summary}")
    lines.append(
        f"- Пометки: `{UNSURE_OPEN} … {UNSURE_CLOSE}` — распознано неуверенно, сверяйте по аудио"
        + ("; `![Экран мм:сс](frames/…)` — кадр экрана с этого момента" if pkg.frames else "")
    )
    lines.append("- Подробно: `transcript.json` (слова с таймкодами и уверенностью), `meta.json`")
    lines.append("")

    frames = sorted(pkg.frames, key=lambda f: f.time)
    fi = 0
    segments = result.segments
    for para in group_paragraphs(segments):
        while fi < len(frames) and frames[fi].time <= para.end:
            frame = frames[fi]
            lines.append(f"![Экран {format_ts(frame.time, hours)}]({frame.file})")
            lines.append("")
            fi += 1
        speaker = para.speaker
        name = names.get(speaker or "", None) or result.speaker_label(speaker) or "Спикер"
        text = " ".join(marked_text(segments[i]) for i in para.indices).strip()
        if not text:
            continue
        lines.append(f"[{format_ts(para.start, hours)}] {name}: {text}")
        lines.append("")
    for frame in frames[fi:]:
        lines.append(f"![Экран {format_ts(frame.time, hours)}]({frame.file})")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _r(x: Optional[float], nd: int = 3) -> Optional[float]:
    return None if x is None else round(float(x), nd)


def render_json(pkg: PackageInput) -> Dict[str, Any]:
    """``transcript.json`` payload."""
    result = pkg.result
    names = {s.id: s.name for s in pkg.speakers}
    segments: List[Dict[str, Any]] = []
    for i, seg in enumerate(result.segments, start=1):
        words, timing = segment_words(seg)
        segments.append({
            "id": i,
            "start": _r(seg.start),
            "end": _r(seg.end),
            "speaker": seg.speaker,
            "speaker_name": names.get(seg.speaker or "") or result.speaker_label(seg.speaker),
            "text": " ".join(seg.text.split()),
            "confidence": _r(seg.confidence),
            "unsure": is_unsure_segment(seg) or any(
                w.confidence is not None and w.confidence < LOW_WORD_CONFIDENCE for w in words
                if timing == "model"),
            "word_timing": timing,
            "words": [
                {"text": w.text, "start": _r(w.start), "end": _r(w.end), "confidence": _r(w.confidence)}
                for w in words
            ],
        })
    return {
        "schema": TRANSCRIPT_SCHEMA,
        "title": pkg.title,
        "language": result.language,
        "duration": _r(result.duration),
        "speakers": [vars(s) for s in pkg.speakers],
        "segments": segments,
        "frames": [{"time": _r(f.time), "file": f.file} for f in sorted(pkg.frames, key=lambda f: f.time)],
    }




def frame_filename(index: int, time: float) -> str:
    """``0007_12-05.jpg`` — sortable, with the moment in the name."""
    total = max(0, int(time))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    stamp = f"{h}-{m:02d}-{s:02d}" if h else f"{m:02d}-{s:02d}"
    return f"{index:04d}_{stamp}.jpg"


def parse_speaker_overrides(items: Sequence[str]) -> Dict[str, str]:
    """``["ТонкиеМа=Роман", "track_2=Денис"]`` -> mapping; bad items raise."""
    out: Dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"speaker override must be OLD=NEW, got {item!r}")
        old, new = item.split("=", 1)
        if not old.strip() or not new.strip():
            raise ValueError(f"speaker override must be OLD=NEW, got {item!r}")
        out[old.strip()] = new.strip()
    return out
