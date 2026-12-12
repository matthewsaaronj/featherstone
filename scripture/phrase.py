"""Core phrases: the exact words of a verse you pick to remember it by.

A phrase is picked as a first and last word. It's stored as text and found
again by its words, so a small change in the source's punctuation doesn't lose it.
"""
from __future__ import annotations

import re
from typing import Optional

# A dash ("at the last day--and") ends a word, so either side can be picked.
_TOKEN = re.compile(r"\S+?(?:--|—)(?=\S)|\S+")


def tokens(text: str) -> list[tuple[int, int]]:
    """Where each word starts and ends in the text."""
    return [m.span() for m in _TOKEN.finditer(text or "")]


def cut(text: str, first: int, last: int) -> Optional[str]:
    """The words from first to last (0-based), or None if out of range."""
    toks = tokens(text)
    if not 0 <= first <= last < len(toks):
        return None
    return " ".join(text[toks[first][0]:toks[last][1]].split())


def _norm(word: str) -> str:
    return re.sub(r"[^a-z0-9]", "", word.lower())


def find(text: str, phrase: Optional[str]) -> Optional[tuple[int, int]]:
    """First and last word of the phrase in the text, or None if it isn't there."""
    want = [_norm((phrase or "")[a:b]) for a, b in tokens(phrase or "")]
    have = [_norm((text or "")[a:b]) for a, b in tokens(text or "")]
    if not any(want):
        return None
    for i in range(len(have) - len(want) + 1):
        if have[i:i + len(want)] == want:
            return i, i + len(want) - 1
    return None


def trimmed(phrase: str) -> str:
    """Without the punctuation left hanging where it was cut from the verse."""
    return re.sub(r"[\s,;:—-]+$", "", re.sub(r"^[\s,;:.—-]+", "", phrase))


def marked(text: str, span: Optional[tuple[int, int]]) -> list[list[tuple[str, bool]]]:
    """The verse's paragraphs as (text, is it the core phrase?) pieces."""
    toks = tokens(text)
    lo, hi = (toks[span[0]][0], toks[span[1]][1]) if span else (0, 0)
    out, at = [], 0
    for para in (text or "").split("\n\n"):
        end = at + len(para)
        a, b = min(max(lo, at), end), max(min(hi, end), at)
        pieces = [(para, False)] if b <= a else [
            (text[at:a], False), (text[a:b], True), (text[b:end], False)]
        out.append([p for p in pieces if p[0]])
        at = end + 2
    return out
