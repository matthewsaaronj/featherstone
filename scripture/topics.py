"""Doctrine topics for tagging verses, and the standard works for coverage.

A short fixed list keeps tags consistent: the same idea always gets the same
tag, so "What do you know on prayer?" finds every prayer verse.
"""
from __future__ import annotations

import re
from typing import Optional

from . import refs

# (slug, name). Order is the order they're listed in when editing a verse.
TOPICS: list[tuple[str, str]] = [
    ("godhead", "The Godhead"),
    ("jesus-christ", "Jesus Christ"),
    ("atonement", "Atonement"),
    ("plan-of-salvation", "Plan of salvation"),
    ("creation", "Creation"),
    ("fall", "The Fall"),
    ("agency", "Agency"),
    ("faith", "Faith"),
    ("repentance", "Repentance"),
    ("baptism", "Baptism"),
    ("holy-ghost", "Holy Ghost"),
    ("grace", "Grace"),
    ("prayer", "Prayer"),
    ("scriptures", "Scriptures"),
    ("revelation", "Revelation"),
    ("prophets", "Prophets"),
    ("priesthood", "Priesthood"),
    ("covenants", "Covenants"),
    ("temples", "Temples"),
    ("obedience", "Obedience"),
    ("charity", "Charity and love"),
    ("humility", "Humility"),
    ("service", "Service"),
    ("missionary-work", "Missionary work"),
    ("adversity", "Trials and adversity"),
    ("forgiveness", "Forgiveness"),
    ("resurrection", "Resurrection"),
    ("judgment", "Judgment"),
    ("gathering", "Gathering of Israel"),
    ("second-coming", "Second Coming"),
    ("sabbath", "Sabbath"),
    ("family", "Family"),
]
NAMES = dict(TOPICS)
_BY_NAME = {re.sub(r"[^a-z]", "", name.lower()): slug for slug, name in TOPICS}
_BY_NAME.update({re.sub(r"[^a-z]", "", slug): slug for slug, _ in TOPICS})


def name(slug: str) -> str:
    return NAMES.get(slug, slug)


def parse(raw: Optional[str]) -> list[str]:
    """Stored tags ("faith,prayer") to a list of known slugs, in list order."""
    have = {s.strip() for s in (raw or "").split(",")}
    return [slug for slug, _ in TOPICS if slug in have]


def dump(slugs) -> str:
    return ",".join(parse(",".join(slugs)))


def from_names(text: str, most: int = 3) -> list[str]:
    """Match an AI reply ("Faith, Prayer") to known slugs, keeping its order."""
    out = []
    for part in re.split(r"[,\n;]+", text or ""):
        slug = _BY_NAME.get(re.sub(r"[^a-z]", "", part.lower()))
        if slug and slug not in out:
            out.append(slug)
    return out[:most]


# ---------------- standard works ----------------

WORKS = ["Old Testament", "New Testament", "Book of Mormon",
         "Doctrine and Covenants", "Pearl of Great Price"]


def work_of(book: Optional[str]) -> Optional[str]:
    if not book or book not in refs.BOOKS:
        return None
    i = refs.BOOKS.index(book)
    if i < refs.BOOKS.index("Matthew"):
        return "Old Testament"
    if i < refs.BOOKS.index("1 Nephi"):
        return "New Testament"
    if i < refs.BOOKS.index("Doctrine and Covenants"):
        return "Book of Mormon"
    if book == "Doctrine and Covenants":
        return "Doctrine and Covenants"
    return "Pearl of Great Price"
