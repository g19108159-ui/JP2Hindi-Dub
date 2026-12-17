"""Sentence-level translation units.

Whisper cuts speech at pauses, not at sentence ends, so a single spoken sentence
often arrives as three fragments. Translating fragments loses the context the
translator needs (Japanese drops subjects, Hindi needs them), which is where
literal, ungrammatical Hindi comes from. Each unit is translated once and spoken
once, so both the translator and the TTS voice see a whole sentence.
"""

from __future__ import annotations

import re

_SENTENCE_END = re.compile(r"[。！？!?…]\s*$")


def group_indices(
    texts: list[str],
    starts: list[float] | None = None,
    ends: list[float] | None = None,
    speakers: list[str] | None = None,
    max_chars: int = 60,
    max_gap: float = 0.7,
) -> list[list[int]]:
    """Split segment indices into sentence-sized translation units."""
    groups: list[list[int]] = []
    current: list[int] = []
    size = 0
    for index, text in enumerate(texts):
        stripped = (text or "").strip()
        if not stripped:
            continue
        if current and starts and ends:
            gap = starts[index] - ends[current[-1]]
            if gap > max_gap:
                groups.append(current)
                current, size = [], 0
        if current and speakers and speakers[index] != speakers[current[-1]]:
            groups.append(current)
            current, size = [], 0
        if current and size + len(stripped) > max_chars:
            groups.append(current)
            current, size = [], 0
        current.append(index)
        size += len(stripped)
        ends_sentence = bool(_SENTENCE_END.search(stripped))
        if ends_sentence:
            groups.append(current)
            current, size = [], 0
    if current:
        groups.append(current)
    return groups
