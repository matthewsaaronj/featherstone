"""The standard works, for the coverage page."""
from __future__ import annotations

from typing import Optional

from . import refs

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
