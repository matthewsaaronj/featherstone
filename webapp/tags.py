"""What you write about a verse: a summary in your own words, its core phrase,
and tags. Reviews ask with the summary and phrase; tags connect verses, and one
tag question opens the daily review ("Name a verse you tagged Parting the veil").

Nothing here uses AI: it's all what you wrote."""
from __future__ import annotations

import json
import random
import re
from datetime import date, timedelta
from typing import Optional

from scripture import phrase, refs, schedule

from . import services as svc
from .models import Tag, Verse, db

MAX_NAME = 60
PAST_DAILY = ("weekly", "monthly", "mastered")


# ---------------- writing ----------------

def clean(name: str) -> str:
    return re.sub(r"\s+", " ", name or "").strip()[:MAX_NAME].strip()


def find(name: str) -> Optional[Tag]:
    """A tag by name, whatever the capitals."""
    key = clean(name).casefold()
    return next((t for t in Tag.query.all() if t.name.casefold() == key), None) if key else None


def set_tags(v: Verse, names: list[str]) -> None:
    out: list[Tag] = []
    for n in names:
        if not clean(n):
            continue
        t = find(n)
        if t is None:
            t = Tag(name=clean(n))
            db.session.add(t)
            db.session.flush()
        if t not in out:
            out.append(t)
    v.tags = out
    drop_unused()


def drop_unused() -> None:
    db.session.flush()
    for t in Tag.query.filter(~Tag.verses.any()).all():
        db.session.delete(t)


def save_notes(v: Verse, summary: str, first: Optional[int], last: Optional[int],
               names: list[str]) -> None:
    v.summary = (summary or "").strip() or None
    v.core_phrase = (phrase.cut(v.text or "", first, last)
                     if first is not None and last is not None else None)
    set_tags(v, names)
    db.session.commit()


def rename(t: Tag, name: str) -> Tag:
    """Rename a tag. If another tag already has that name, the two become one."""
    name = clean(name)
    if not name:
        return t
    other = find(name)
    if other is not None and other is not t:
        for v in list(t.verses):
            if other not in v.tags:
                v.tags.append(other)
            v.tags.remove(t)
        db.session.flush()
        db.session.delete(t)
        t = other
    else:
        t.name = name
    db.session.commit()
    return t


# ---------------- browsing ----------------

def verses_of(t: Tag, stages=schedule.ACTIVE_STAGES) -> list[Verse]:
    return sorted((v for v in t.verses if v.stage in stages), key=svc._book_key)


def without(t: Tag) -> list[Verse]:
    """Verses that could still get this tag: the ones you know, then Backlog."""
    left = [v for v in Verse.query.all() if t not in v.tags]
    return sorted(left, key=lambda v: (v.stage == "backlog", svc._book_key(v)))


def add_verses(t: Tag, ids: list[str]) -> list[Verse]:
    """Tag verses you already have. Returns the ones that didn't have it yet."""
    added = [v for v in without(t) if v.id in ids]
    for v in added:
        v.tags.append(t)
    db.session.commit()
    return added


def all_tags() -> list[Tag]:
    return sorted((t for t in Tag.query.all() if t.verses), key=lambda t: t.name.casefold())


def names() -> list[str]:
    return [t.name for t in all_tags()]


def to_write(on: date) -> Optional[dict]:
    """The next verse to write about, for the "Make it yours" row: the ones you're
    working on first, and verses you haven't started before half-finished ones.
    None once every verse you know is done."""
    active = Verse.query.filter(Verse.stage.in_(schedule.ACTIVE_STAGES), Verse.text.isnot(None)).all()
    left = [v for v in active if not v.notes_done]
    if not left:
        return None
    m = svc.memorize_verse()
    first = ([m] if m else []) + [c.verse for c in svc.also_carry(m, on)] + svc.review_queue(on)
    rank = {}
    for v in first:
        rank.setdefault(v.id, len(rank))
    left.sort(key=lambda v: (v.has_notes, rank.get(v.id, len(rank)),
                             schedule.ACTIVE_STAGES.index(v.stage), svc._book_key(v)))
    return {"verse": left[0], "done": len(active) - len(left), "total": len(active)}


# ---------------- the tag question ----------------
# One a day at most, before the verses can give it away. It never touches a
# verse's schedule or history; only the tag remembers how it went.

REST_DAYS = 7     # a tag you answered isn't asked again for this long


def _state() -> dict:
    st = json.loads(svc.kv_get("tag_question") or "{}")
    for k, empty in (("asked", {}), ("missed", {}), ("log", [])):
        st.setdefault(k, empty)
    return st


def _save(st: dict) -> None:
    st["log"] = st["log"][-400:]
    svc.kv_set("tag_question", json.dumps(st))
    db.session.commit()


def question(on: date) -> Optional[Tag]:
    """Today's tag, or None if it's been asked or none is ready. A tag needs a
    verse past Daily. Ones you missed come first, then never asked, then oldest;
    among equals, the one with the fewest verses in today's review."""
    st = _state()
    if st.get("day") == on.isoformat():
        return None
    rested = (on - timedelta(days=REST_DAYS)).isoformat()
    ready = [t for t in all_tags() if verses_of(t, PAST_DAILY)
             and (str(t.id) in st["missed"] or st["asked"].get(str(t.id), "") <= rested)]
    if not ready:
        return None
    random.Random(on.toordinal()).shuffle(ready)
    due = {v.id for v in svc.review_queue(on)}
    return min(ready, key=lambda t: (str(t.id) not in st["missed"], st["asked"].get(str(t.id), ""),
                                     sum(v.id in due for v in t.verses)))


def skip(on: date) -> None:
    st = _state()
    st["day"] = on.isoformat()
    _save(st)


def grade(t: Tag, answer: str) -> dict:
    """Typed references, separated by commas, against the tag's verses."""
    named, extra, bad = [], [], []
    for raw in re.split(r"[,;\n]+", answer or ""):
        raw = raw.strip()
        if not raw:
            continue
        r = refs.parse(raw)
        hits = [v for v in t.verses if r and v.ref and refs.overlaps(r, v.ref)]
        other = svc.find_overlap(r) if r and not hits else None
        if hits:
            named += [v.id for v in hits if v.id not in named]
        elif other is not None:
            if other.id not in extra:
                extra.append(other.id)
        else:
            bad.append(r.display if r else raw[:60])
    return {"named": named, "extra": extra, "bad": bad}


def record(t: Tag, ok: bool, on: date) -> None:
    st, day, tid = _state(), on.isoformat(), str(t.id)
    if st.get("day") == day:       # the same page sent twice
        return
    st["day"] = st["asked"][tid] = day
    st["missed"].pop(tid, None)
    if not ok:
        st["missed"][tid] = day
    st["log"].append({"d": day, "tag": t.id, "ok": ok})
    _save(st)


def add_named(t: Tag, v: Verse) -> None:
    """You named a verse without the tag and say it belongs: tag it, and count it."""
    if t not in v.tags:
        v.tags.append(t)
    st = _state()
    st["missed"].pop(str(t.id), None)
    if st["log"] and st["log"][-1]["tag"] == t.id:
        st["log"][-1]["ok"] = True
    _save(st)


def recall(on: date) -> dict:
    """The last 30 days of tag questions, for Progress."""
    since = (on - timedelta(days=30)).isoformat()
    log = [x for x in _state()["log"] if x["d"] > since]
    ok = sum(x["ok"] for x in log)
    return {"asked": len(log), "answered": ok, "pct": round(100 * ok / len(log)) if log else None}
