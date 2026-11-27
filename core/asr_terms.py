"""Project terms for speech recognition: a whisper prompt and safe fixes.

The terms are the "Проекты и сервисы" section of ``prompts/glossary.md``
(one editable list for the LLM cleaning step and for recognition):

* :func:`whisper_prompt` — a short punctuated sentence naming the terms,
  passed as whisper.cpp's initial prompt. Besides spelling, a punctuated
  prompt keeps whisper from drifting into lowercase text without
  punctuation, which it did on a 2026-11-27 Zoom track without one.
* :func:`fix_terms` — replaces the section's "heard as" forms with the
  term's spelling, whole words only, case-insensitive. Variants there are
  chosen so they are never ordinary words.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import List, Optional, Tuple

from core.glossary import GLOSSARY_PROMPT, GlossaryEntry, parse_glossary
from core.prompts import load_prompt

PROJECT_SECTION = "Проекты и сервисы"
_PROMPT_LEAD = "Рабочая встреча. Обсуждаем проекты и сервисы:"


def project_entries(glossary_text: Optional[str] = None) -> List[GlossaryEntry]:
    """Entries of the project section (empty when the section is missing)."""
    text = load_prompt(GLOSSARY_PROMPT, fallback="") if glossary_text is None else glossary_text
    marker = f"\n## {PROJECT_SECTION}"
    start = ("\n" + text).find(marker)
    if start < 0:
        return []
    section = ("\n" + text)[start + len(marker):]
    end = section.find("\n## ")
    if end >= 0:
        section = section[:end]
    _, entries = parse_glossary("## x\n" + section)
    return entries


def whisper_prompt(glossary_text: Optional[str] = None) -> Optional[str]:
    """``"Рабочая встреча. Обсуждаем проекты и сервисы: Flowlu, Эталон, …."``"""
    terms = [e.term for e in project_entries(glossary_text)]
    if not terms:
        return None
    return f"{_PROMPT_LEAD} {', '.join(terms)}."


@lru_cache(maxsize=8)
def _compiled(glossary_text: str) -> Tuple[Tuple["re.Pattern[str]", str], ...]:
    pairs = []
    for entry in project_entries(glossary_text):
        for variant in sorted(entry.variants, key=len, reverse=True):
            # Hyphen may border a term ("бот-кларус"), letters may not
            # ("гермесовский" stays).
            pattern = r"(?<!\w)" + r"\s+".join(re.escape(w) for w in variant.split()) + r"(?!\w)"
            pairs.append((re.compile(pattern, re.IGNORECASE), entry.term))
    return tuple(pairs)


def fix_terms(text: str, glossary_text: Optional[str] = None) -> Tuple[str, int]:
    """Replace known garbled forms of project terms; returns (text, count)."""
    source = load_prompt(GLOSSARY_PROMPT, fallback="") if glossary_text is None else glossary_text
    count = 0
    for pattern, term in _compiled(source):
        text, n = pattern.subn(term, text)
        count += n
    return text, count
