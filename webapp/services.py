"""App operations: settings, adding verses, intake from Backlog, daily catch-up,
recording reviews. Routes stay thin and call into here."""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

from flask import current_app
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from scripture import ai, choices, clues, hints, refs, schedule, texts, topics
from scripture.settings import DEFAULTS, from_agent_config, merged

from .models import KeyValue, Principle, Review, Verse, VersePrinciple, db

STAGE_TITLES = {"backlog": "Backlog", "daily": "Daily", "weekly": "Weekly",
                "monthly": "Monthly", "mastered": "Mastered"}


# ---------------- key/value + settings ----------------

def kv_get(key: str) -> Optional[str]:
    row = db.session.get(KeyValue, key)
    return row.value if row else None


def kv_set(key: str, value: Optional[str]) -> None:
    # Atomic upsert: two first requests at once must not both INSERT.
    stmt = sqlite_insert(KeyValue).values(key=key, value=value)
    db.session.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={"value": value}))


def get_settings() -> dict:
    raw = kv_get("settings")
    if raw is None:
        seed_path = current_app.config.get("AGENT_CONFIG_PATH")
        cfg = from_agent_config(seed_path) if seed_path and os.path.exists(seed_path) else merged({})
        # Insert only if still missing; a simultaneous request may have seeded it.
        stmt = sqlite_insert(KeyValue).values(key="settings", value=json.dumps(cfg))
        db.session.execute(stmt.on_conflict_do_nothing(index_elements=["key"]))
        db.session.commit()
        return merged(json.loads(kv_get("settings")))
    return merged(json.loads(raw))


# ---------------- connections (personal parameters, set in Settings) ----------------

def openai_key() -> Optional[str]:
    """The OpenAI key from Settings, else OPENAI_API_KEY from .env/the environment."""
    return (kv_get("secret.openai_api_key") or os.environ.get("OPENAI_API_KEY", "")).strip() or None


def openai_key_source() -> Optional[str]:
    if kv_get("secret.openai_api_key"):
        return "settings"
    return "env" if os.environ.get("OPENAI_API_KEY", "").strip() else None


def push_contact() -> str:
    """Contact sent to phone push services with each notification. They require
    one but don't check it; the default placeholder works (VAPID_SUBJECT)."""
    return current_app.config["VAPID_SUBJECT"]


def save_settings(cfg: dict) -> None:
    kv_set("settings", json.dumps(merged(cfg)))
    db.session.commit()


# ---------------- adding verses ----------------

def find_overlap(r: refs.Ref, exclude_id: Optional[str] = None) -> Optional[Verse]:
    for v in Verse.query.filter(Verse.book == r.book, Verse.chapter == r.chapter).all():
        if v.id != exclude_id and refs.overlaps(r, v.ref):
            return v
    return None


@dataclass
class AddResult:
    verse: Optional[Verse] = None
    error: Optional[str] = None
    warnings: list[str] = field(default_factory=list)


def add_verse(reference: str, *, origin: str = "manual", text: Optional[str] = None) -> AddResult:
    """Add a verse to the end of the Backlog, fetching its text."""
    r = refs.parse(reference)
    if r is None:
        return AddResult(error="That doesn't look like a reference. Try “Alma 34:14–15”.")
    clash = find_overlap(r)
    if clash:
        where = STAGE_TITLES.get(clash.stage, clash.stage)
        return AddResult(error=f"{r.display} overlaps {clash.display_ref}, already in {where}.")

    v = Verse(id=str(uuid.uuid4()), reference=str(r), ref_key=r.key, book=r.book,
              chapter=r.chapter, verse_start=r.start, verse_end=r.end, stage="backlog",
              origin=origin, created_at=datetime.now())
    res = AddResult(verse=v)
    if text:
        set_text(v, text, "manual", manual=True)
    else:
        fetched = texts.fetch(str(r))
        if fetched:
            set_text(v, *fetched)
        else:
            res.warnings.append("Couldn't find the text online. You can paste it on the verse page.")

    last = db.session.query(db.func.max(Verse.backlog_pos)).scalar() or 0
    v.backlog_pos = last + 1
    db.session.add(v)
    db.session.commit()
    return res


@dataclass
class Suggestion:
    ref: Optional[refs.Ref] = None
    seen: list[str] = field(default_factory=list)   # every reference suggested this round
    error: Optional[str] = None


def suggest_verse(topic: Optional[str], seen: list[str], tries: int = 3) -> Suggestion:
    """Ask the AI for a verse that isn't in the program and wasn't already
    suggested this round ("Suggest another"). Retries when it repeats itself."""
    out = Suggestion(seen=[s for s in seen if refs.parse(s)])
    program = [x.reference for x in Verse.query.all()]
    started = time.monotonic()
    for attempt in range(tries):
        if attempt and time.monotonic() - started > 25:
            break  # don't keep the page waiting; "Try again" is quicker
        raw = ai.suggest(topic, program + out.seen, api_key=openai_key())
        r = refs.parse(raw or "")
        if r is None:
            continue
        repeat = any(refs.overlaps(r, refs.parse(s)) for s in out.seen)
        if str(r) not in out.seen:
            out.seen.append(str(r))
        if repeat or find_overlap(r):
            continue
        out.ref = r
        return out
    out.error = ("Couldn't find a new verse for that theme just now. "
                 "Try again, or try a different theme.")
    return out


def set_text(v: Verse, text: str, source: str, manual: bool = False) -> None:
    v.text = text.strip()
    v.text_sha = texts.sha1(v.text)
    v.text_source = source
    v.manual_override = manual


def start_verse(v: Verse, on: date) -> None:
    """Move a Backlog verse into Daily, with `on` as its start date."""
    v.apply(schedule.start(on))
    v.start_date = on
    v.backlog_pos = None
    v.retry_date = None


# ---------------- daily upkeep ----------------

def catch_up_all(on: date, cfg: dict) -> int:
    """Close reviews whose grace window has passed. Returns how many were lost."""
    total = 0
    for v in Verse.query.filter(Verse.stage.in_(schedule.ACTIVE_STAGES)).all():
        s = v.sched()
        if s is None:
            continue
        before = s
        s, missed = schedule.catch_up(s, on, cfg)
        for i, d in enumerate(missed):
            db.session.add(Review(verse_id=v.id, slot_date=d, stage=before.stage,
                                  position=before.done, mode="auto", result="skipped",
                                  counted=False, reviewed_at=datetime.now()))
        if missed:
            v.apply(s)
            v.retry_date = None
            total += len(missed)
    return total


def _intake_allowed(on: date, cfg: dict) -> bool:
    n = int(cfg["auto_add"].get("every_n_days", 0))
    if n <= 0:
        return False
    limit = int(cfg["auto_add"].get("daily_limit", 0) or 0)
    if limit and Verse.query.filter_by(stage="daily").count() >= limit:
        return False  # Daily is full; try again on a later day
    last = kv_get("last_auto_added")
    if not last:
        return True
    return (on - date.fromisoformat(last[:10])).days >= n


def intake(on: date, cfg: dict, force: bool = False) -> Optional[Verse]:
    """Bring one verse into Daily: next in Backlog, else ChatGPT if allowed.

    Gated by auto_add.every_n_days unless force=True (the "Start now" button).
    """
    if not force and not _intake_allowed(on, cfg):
        return None
    nxt = up_next()
    if nxt is None and cfg["auto_add"].get("chatgpt_fallback") and ai.available(openai_key()):
        exclusions = [v.reference for v in Verse.query.all()]
        suggestion = ai.suggest(cfg["auto_add"].get("topic_default"), exclusions, api_key=openai_key())
        if suggestion:
            res = add_verse(suggestion, origin="ai")
            nxt = res.verse
    if nxt is None:
        return None
    start_verse(nxt, on)
    kv_set("last_auto_added", on.isoformat())
    db.session.commit()
    return nxt


def _claim_day(key: str, on: date) -> bool:
    """Atomically mark `key` as done for `on`. True only for the one caller that
    changed it, so simultaneous requests can't both run the daily upkeep."""
    day = on.isoformat()
    stmt = sqlite_insert(KeyValue).values(key=key, value=day)
    stmt = stmt.on_conflict_do_update(index_elements=["key"], set_={"value": day},
                                      where=(KeyValue.value != day))
    claimed = db.session.execute(stmt).rowcount == 1
    db.session.commit()
    return claimed


def daily_upkeep(on: date) -> None:
    """Run once per day on first page load: catch up missed slots, then intake."""
    if kv_get("last_upkeep") == on.isoformat() or not _claim_day("last_upkeep", on):
        return
    cfg = get_settings()
    catch_up_all(on, cfg)
    db.session.commit()
    intake(on, cfg)


# ---------------- reviews ----------------

def _stamp(on: date) -> datetime:
    """Review timestamp on the app's day `on` (matters when TODAY_OVERRIDE is set)."""
    return datetime.combine(on, datetime.now().time())


def is_practice(v: Verse, on: date) -> bool:
    """Practice never counts: the verse has no open review, or it was already
    tried today and missed (it comes back tomorrow, while its window is open)."""
    s = v.sched()
    return s is None or not schedule.is_due(s, on) or bool(v.retry_date and v.retry_date > on)


def record_review(v: Verse, result: str, mode: str, on: date, answer: Optional[str] = None,
                  ref_grade: Optional[str] = None, random: bool = False) -> None:
    """Record a quiz result. Got it / Shaky on an open review counts and moves on.
    Missed leaves the review open and brings the verse back tomorrow; if its
    window closes first, catch-up counts it missed (see schedule.catch_up)."""
    cfg = get_settings()
    s = v.sched()
    if s is None:
        return
    practice = is_practice(v, on)
    counted = result in ("got", "shaky")
    db.session.add(Review(verse_id=v.id, slot_date=None if practice else s.due, stage=s.stage,
                          position=s.done, mode=mode, result=result,
                          counted=counted and not practice, practice=practice,
                          answer=answer, ref_grade=ref_grade, random=random and practice,
                          reviewed_at=_stamp(on)))
    if practice:
        if counted and v.retry_date and v.retry_date <= on:
            v.retry_date = None  # an old practice retry, now done
    else:
        if counted:
            v.apply(schedule.record(s, counted=True, cfg=cfg))
            v.retry_date = None
            v.hint_salt = 0
        else:
            v.retry_date = on + timedelta(days=1)
    db.session.commit()


# ---------------- views ----------------

@dataclass
class Item:
    verse: Verse
    label: str
    due: Optional[date]
    overdue: bool = False
    practice: bool = False
    # Progress marker: "dots" (Daily/Weekly: one per review) or
    # "bar" (Monthly: too many reviews for dots).
    marker: Optional[str] = None
    dots: list[str] = field(default_factory=list)   # CSS classes: d-done | d-todo
    done: int = 0
    total: int = 0
    struggling: bool = False
    needs_work: bool = False
    urgent: bool = False                # do it today or the stage gets longer (again)
    open_until: Optional[date] = None   # last day a late review still counts

    @property
    def pct(self) -> int:
        return round(100 * self.done / self.total) if self.total else 0


def _item(v: Verse, on: date, cfg: dict, practice: bool = False) -> Item:
    s = v.sched()
    if s is None:
        return Item(v, STAGE_TITLES.get(v.stage, v.stage), None)
    it = Item(v, schedule.label(s, cfg), s.due, overdue=schedule.is_overdue(s, on),
              practice=practice, struggling=struggling(v), open_until=schedule.window_end(s, cfg))
    it.needs_work = not it.struggling and needs_work(v)
    total = s.required(cfg)
    if total is None:  # Mastered: no fixed length
        return it
    it.done, it.total = s.done, total
    line = _timeline(v, s)
    if schedule.is_due(s, on) and not practice:
        if s.stage == "daily":
            # Missed yesterday: do it today so it doesn't slip a second day.
            it.urgent = bool(line) and line[-1][1] == "d-miss" and line[-1][0] >= on - timedelta(days=1)
        else:
            # Late, and today is the last day it still counts.
            it.urgent = it.overdue and schedule.window_end(s, cfg) <= on
    if s.stage in ("daily", "weekly"):
        # One dot per review the stage now takes, in date order: blue for a good
        # review, red for a missed one (each made the stage one longer), then gray to go.
        it.marker = "dots"
        it.dots = _dot_order(line, s.done, s.extra) + ["d-todo"] * (total - s.done)
    else:
        it.marker = "bar"
    return it


def _timeline(v: Verse, s: schedule.Schedule) -> list[tuple[date, str]]:
    """This stage's closed review slots, oldest first: (slot date, "d-done" | "d-miss").
    A slot is done if a counted review landed on it, missed if it was lost or
    failed and never made good. The open slot (s.due) isn't settled yet."""
    slots: dict[date, str] = {}
    for r in v.reviews:  # newest first
        if r.mode == "manual":
            break  # moved by hand: what came before belongs to another run
        if r.stage != s.stage or r.practice or r.slot_date is None or r.slot_date >= s.due:
            continue
        if r.counted:
            slots[r.slot_date] = "d-done"
        elif r.result in ("skipped", "missed"):
            slots.setdefault(r.slot_date, "d-miss")
    return sorted(slots.items())


def _dot_order(line: list[tuple[date, str]], done: int, extra: int) -> list[str]:
    """Dots for the reviews so far, in the order they happened. The counts are
    the truth; history fills in the order. Reviews older than the history (from
    before it was kept) go first."""
    seq = [kind for _, kind in line]
    for kind, want in (("d-done", done), ("d-miss", extra)):
        while seq.count(kind) > want:
            seq.remove(kind)  # drops the oldest
    return (["d-done"] * (done - seq.count("d-done")) +
            ["d-miss"] * (extra - seq.count("d-miss")) + seq)


# ---------------- verse of the day ----------------
# The notecard in your pocket: the newest verse in Daily, until the next one
# starts. Pinning another verse holds until a newer Daily verse starts.

def memorize_verse() -> Optional[Verse]:
    newest = (Verse.query.filter_by(stage="daily")
              .order_by(Verse.start_date.desc(), Verse.done, Verse.created_at.desc()).first())
    pin = (kv_get("memorize_pin") or "").split("|")
    if len(pin) == 2:
        v = db.session.get(Verse, pin[0])
        pinned_on = date.fromisoformat(pin[1])
        if v is not None and v.is_active and not (
                newest and newest.start_date and newest.start_date > pinned_on):
            return v
    return newest


def pin_memorize(v: Optional[Verse], on: date) -> None:
    kv_set("memorize_pin", f"{v.id}|{on.isoformat()}" if v else None)


_WORD = re.compile(r"[A-Za-z][A-Za-z’']*")


def first_letters(text: str) -> str:
    """'And now, my brethren' -> 'A n, m b'. Punctuation and line breaks stay."""
    out = _WORD.sub(lambda m: m.group(0)[0], text or "")
    return re.sub(r"[ \t]{2,}", " ", out)


def today_view(on: date) -> dict:
    cfg = get_settings()
    active = Verse.query.filter(Verse.stage.in_(schedule.ACTIVE_STAGES)).all()
    overdue, due_by_stage, practice = [], {k: [] for k in schedule.ACTIVE_STAGES}, []
    for v in active:
        s = v.sched()
        if s is None:
            continue
        if v.retry_date and v.retry_date > on:
            continue  # missed today; back tomorrow
        if schedule.is_overdue(s, on):
            overdue.append(_item(v, on, cfg))
        elif schedule.is_due(s, on):
            due_by_stage[s.stage].append(_item(v, on, cfg))
        elif v.retry_date and v.retry_date <= on:
            practice.append(_item(v, on, cfg, practice=True))
    # Urgent first (last chance before the stage gets longer), most missed first.
    overdue.sort(key=lambda i: (not i.urgent, i.due))
    for lst in due_by_stage.values():
        lst.sort(key=lambda i: (not i.urgent, -i.verse.extra, i.verse.reference))
    n_due = len(overdue) + sum(len(l) for l in due_by_stage.values())
    return {"overdue": overdue, "due_by_stage": due_by_stage, "practice": practice,
            "memorize": (m := memorize_verse()), "also_carry": also_carry(m, on), "n_due": n_due, "n_overdue": len(overdue), "counts": stage_counts()}


def stage_counts() -> dict[str, int]:
    rows = db.session.query(Verse.stage, db.func.count()).group_by(Verse.stage).all()
    out = {k: 0 for k in schedule.STAGES}
    out.update({k: n for k, n in rows})
    return out


# Ways to sort a stage list. "order" is the stage's own order: the queue for
# Backlog, next review date for the rest.
SORTS = {"order": "Due", "book": "Book order", "added": "Newest"}


def _book_key(v: Verse):
    i = refs.BOOKS.index(v.book) if v.book in refs.BOOKS else len(refs.BOOKS)
    return (i, v.chapter or 0, v.verse_start or 0)


def stage_view(stage: str, on: date, sort: str = "order") -> list[Item]:
    cfg = get_settings()
    q = Verse.query.filter_by(stage=stage)
    if stage == "backlog":
        items = [_item(v, on, cfg) for v in _backlog_order(q).all()]
    else:
        items = [_item(v, on, cfg) for v in q.all()]
        items.sort(key=lambda i: (i.due or date.max, i.verse.reference))
    if sort == "book":
        items.sort(key=lambda i: _book_key(i.verse))
    elif sort == "added":
        items.sort(key=lambda i: i.verse.created_at or datetime.min, reverse=True)
    return items


def change_reference(v: Verse, reference: str) -> AddResult:
    """Widen or narrow a Backlog verse ("Alma 32:21" → "Alma 32:21–23"). It keeps
    its ID, place in line and history; the text is fetched for the new verses and
    its principles are linked again on the next scheduled run."""
    if v.stage != "backlog":
        return AddResult(error="Only Backlog verses can be changed. Move it back to Backlog first.")
    r = refs.parse(reference)
    if r is None:
        return AddResult(error="That doesn't look like a reference. Try “Alma 34:14–15”.")
    if r.key == v.ref_key:
        return AddResult(verse=v)
    clash = find_overlap(r, exclude_id=v.id)
    if clash:
        where = STAGE_TITLES.get(clash.stage, clash.stage)
        return AddResult(error=f"{r.display} overlaps {clash.display_ref}, already in {where}.")
    fetched = texts.fetch(str(r))
    if not fetched:
        return AddResult(error=f"Couldn't find the text for {r.display}, so nothing changed. Try again in a moment.")
    v.reference, v.ref_key, v.book, v.chapter = str(r), r.key, r.book, r.chapter
    v.verse_start, v.verse_end = r.start, r.end
    set_text(v, *fetched)
    v.pending_text, v.text_checked_at, v.hint_salt = None, None, (v.hint_salt or 0) + 1
    # The old principles were for the old verses.
    for l in list(v.links):
        v.links.remove(l)
    v.principles_at = None
    _sync_topics(v)
    db.session.flush()
    db.session.expire_all()     # so the principles don't still hold the removed links
    _drop_empty_principles()
    db.session.commit()
    return AddResult(verse=v)


def progress(v: Verse, cfg: dict) -> list[dict]:
    """Per-stage progress bars for the verse page."""
    cad = cfg["cadence"]
    order = ["daily", "weekly", "monthly"]
    base = {"daily": cad["daily_repeats"], "weekly": cad["weekly_repeats"],
            "monthly": cad["monthly_repeats"]}
    out = []
    cur = order.index(v.stage) if v.stage in order else (3 if v.stage == "mastered" else -1)
    for i, st in enumerate(order):
        if i < cur:
            out.append({"name": STAGE_TITLES[st], "done": base[st], "total": base[st], "pct": 100, "state": "done"})
        elif i == cur:
            total = base[st]
            out.append({"name": STAGE_TITLES[st], "done": v.done, "total": total, "extra": v.extra,
                        "pct": round(100 * v.done / total) if total else 0, "state": "current"})
        else:
            out.append({"name": STAGE_TITLES[st], "done": 0, "total": base[st], "pct": 0, "state": "todo"})
    out.append({"name": "Mastered", "done": v.done if v.stage == "mastered" else 0, "total": None,
                "pct": 100 if v.stage == "mastered" else 0,
                "state": "current" if v.stage == "mastered" else "todo"})
    return out


def rhythm(v: Verse) -> Optional[str]:
    if v.stage == "daily":
        return "Every day"
    if v.stage == "weekly" and v.anchor_weekday is not None:
        return ["Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays",
                "Saturdays", "Sundays"][v.anchor_weekday]
    if v.stage in ("monthly", "mastered") and v.anchor_day:
        d = v.anchor_day
        suffix = "th" if 11 <= d <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(d % 10, "th")
        return f"The {d}{suffix} monthly" if v.stage == "monthly" else f"On the {d}{suffix}"
    return None


def _backlog_order(q):
    return q.order_by(Verse.backlog_pos.is_(None), Verse.backlog_pos, Verse.created_at)


def up_next() -> Optional[Verse]:
    """The Backlog verse the next automatic add will start."""
    return _backlog_order(Verse.query.filter_by(stage="backlog")).first()


def put_up_next(v: Verse) -> None:
    """Move a Backlog verse to the top of the queue."""
    first = db.session.query(db.func.min(Verse.backlog_pos)).scalar()
    v.backlog_pos = (1 if first is None else first) - 1


def move_verse(v: Verse, stage: str, on: date, done: int = 0) -> None:
    """Move a verse to any stage by hand, logged in its review history.

    Backlog: clears its schedule and puts it at the front of the Backlog, so it
    is the next verse to start. Other stages keep the verse's weekday and
    day-of-month rhythm (today's, if it never had one) and start the stage at
    `done` reviews.
    """
    cfg = get_settings()
    before = v.stage
    if stage == "backlog":
        v.stage, v.done, v.extra, v.due_date, v.retry_date = "backlog", 0, 0, None, None
        put_up_next(v)
    else:
        wd = v.anchor_weekday if v.anchor_weekday is not None else on.weekday()
        day = v.anchor_day or on.day
        v.apply(schedule.place(stage, on, wd, day, cfg, done=done))
        v.retry_date = None
        v.backlog_pos = None
        if v.start_date is None:
            v.start_date = on
    db.session.add(Review(verse_id=v.id, stage=stage, position=v.done, mode="manual",
                          result="moved", counted=False, answer=before,
                          reviewed_at=datetime.now()))
    db.session.commit()


QUIZ_MODES = ("both", "text_to_ref", "ref_to_text")


def review_queue(on: date) -> list[Verse]:
    """Verses to quiz now, in Today's order: overdue, due by stage, then practice retries."""
    view = today_view(on)
    items = list(view["overdue"])
    for st in schedule.ACTIVE_STAGES:
        items += view["due_by_stage"][st]
    items += view["practice"]
    return [i.verse for i in items]


def _seed(v: Verse, on: date, what: str) -> int:
    return int(texts.sha1(f"{v.id}|{on.isoformat()}|{what}")[:8], 16)


@dataclass
class ReviewPlan:
    """What a two-step review shows: the clue for "Which verse is this?", then
    the help on offer for "Now say the whole verse"."""
    clue_kind: str          # full | sentence | phrase | principle
    clue: str
    support: str            # full | letters | blanks | none
    tokens: list            # words with blanks, for support == "blanks"
    note: str = ""          # principle: what this verse adds


def _other_words(v: Verse) -> dict[str, int]:
    """Word counts across every other verse, so a clue picks words that set
    this verse apart."""
    texts = [t for (vid, t) in db.session.query(Verse.id, Verse.text) if vid != v.id and t]
    return clues.doc_freq(texts)


PRINCIPLE_CLUE_PCT = 35   # Monthly/Mastered reviews that ask by principle, when fair


def review_plan(v: Verse, on: date, cfg: dict) -> ReviewPlan:
    pos = v.done or 0
    text = v.text or ""
    kind = clues.clue_kind(v.stage, pos, _seed(v, on, "cluekind"))
    clue = clues.clue(text, kind, _seed(v, on, "clue"), _other_words(v)) if text and kind != "full" else ""
    if kind != "full" and " ".join(clue.split()) == " ".join(text.split()):
        kind = "full"  # a short verse: the "sentence" is the whole thing
    note = ""
    if v.stage in ("monthly", "mastered") and kind != "full":
        # Sometimes ask by principle: only fair when no other verse you know teaches it.
        roll = _seed(v, on, "principle") % 100
        link = unique_principle(v) if roll < PRINCIPLE_CLUE_PCT else None
        if link is not None:
            kind, clue, note = "principle", link.principle.statement, link.note or ""
    support = "none"
    if text and cfg["obfuscation"].get("enabled", True):
        support = clues.support_kind(v.stage, pos, _seed(v, on, "support"))
    tokens = []
    if support == "blanks":
        ratio = min(hints.visible_ratio(v.stage, pos, cfg), 0.7)
        ratio = max(ratio, 0.1)
        tokens = hints.tokenize(text, ratio, hints.seed_for(v.id, v.stage, pos, v.hint_salt),
                                int(cfg["obfuscation"].get("min_word_len", 3)))
    return ReviewPlan(kind if text else "full", clue or text, support, tokens, note)


ANSWER_STYLES = ("type", "choice", "mix")


def answer_style(v: Verse, on: date, cfg: dict) -> str:
    """How to answer "Which verse is this?": "type" or "choice" (multiple choice).
    With the "mix" setting it alternates by a stable per-verse, per-day coin flip."""
    if not choices_allowed(v, cfg):
        return "type"
    quiz = cfg.get("quiz", {})
    style = quiz.get("answer_style", "mix")
    if style in ("type", "choice"):
        return style
    share = float(quiz.get("choice_share", {}).get(v.stage, 0.5))
    roll = int(texts.sha1(f"{v.id}|{on.isoformat()}|style")[:4], 16) / 0x10000
    return "choice" if roll < share else "type"


def choices_allowed(v: Verse, cfg: Optional[dict] = None) -> bool:
    """Mastered verses are always typed: no multiple choice to lean on. In Daily,
    choices stop after the first few days (quiz.choice_days_daily)."""
    if v.stage == "mastered" or v.ref is None:
        return False
    if v.stage == "daily":
        days = int((cfg or get_settings()).get("quiz", {}).get("choice_days_daily", 5))
        return (v.done or 0) < days
    return True


# A verse is "struggling" after this many misses in its last few quiz reviews
# (counting only reviews since it was last moved by hand).
STRUGGLE_MISSES, STRUGGLE_WINDOW = 3, 5
MOVE_BACK = {"daily": "daily", "weekly": "daily", "monthly": "weekly", "mastered": "monthly"}


def struggling(v: Verse) -> bool:
    if v.stage not in MOVE_BACK:
        return False
    recent = []
    for r in v.reviews:  # newest first
        if r.mode == "manual":
            break
        if r.mode in QUIZ_MODES and not r.practice:
            recent.append(r)
            if len(recent) == STRUGGLE_WINDOW:
                break
    return sum(r.result == "missed" for r in recent) >= STRUGGLE_MISSES


# A verse "needs work" when NEEDS_WORK of its last NEEDS_WORK_WINDOW quiz
# reviews were Shaky or Missed. Softer than struggling: no move is suggested.
NEEDS_WORK, NEEDS_WORK_WINDOW = 2, 4


def shaky_count(v: Verse) -> int:
    """Shaky or Missed among the last few quiz reviews (since the last manual move).
    Random practice and the principle round count here too: they're cold
    checks, so a miss there is a good sign the verse needs carrying."""
    recent = []
    for r in v.reviews:  # newest first
        if r.mode == "manual":
            break
        if (r.mode in QUIZ_MODES and (not r.practice or r.random)) or r.mode == "principle":
            recent.append(r)
            if len(recent) == NEEDS_WORK_WINDOW:
                break
    return sum(r.result in ("shaky", "missed") for r in recent)


def needs_work(v: Verse) -> bool:
    return v.is_active and shaky_count(v) >= NEEDS_WORK


CARRY_MAX = 3


@dataclass
class Carry:
    verse: Verse
    reason: str                    # missed | needs_work
    shaky: int = 0                 # needs_work: shaky or missed in the last 4
    until: Optional[date] = None   # missed: last day the open review still counts


def also_carry(exclude: Optional[Verse], on: Optional[date] = None) -> list[Carry]:
    """Up to CARRY_MAX verses worth carrying besides the verse of the day.
    First, Weekly/Monthly/Mastered reviews you missed that are still open (the
    soonest deadline first): get one before its window closes and it counts.
    Then the verses that need the most work."""
    on = on or date.today()
    cfg = get_settings()
    missed, weak = [], []
    for v in Verse.query.filter(Verse.stage.in_(schedule.ACTIVE_STAGES)).all():
        if exclude is not None and v.id == exclude.id:
            continue
        s = v.sched()
        if (v.stage != "daily" and s is not None and v.retry_date is not None
                and schedule.is_due(s, on)):
            missed.append(Carry(v, "missed", until=schedule.window_end(s, cfg)))
            continue
        n = shaky_count(v)
        if n >= NEEDS_WORK:
            weak.append(((n, -schedule.ACTIVE_STAGES.index(v.stage), v.extra), Carry(v, "needs_work", shaky=n)))
    missed.sort(key=lambda c: (c.until, c.verse.reference))
    weak.sort(key=lambda kc: kc[0], reverse=True)
    return (missed + [c for _, c in weak])[:CARRY_MAX]


def carry_practice_ids(on: date) -> list[str]:
    """The verse of the day and the ones to carry with it, shuffled."""
    import random as _random
    m = memorize_verse()
    ids = ([m.id] if m else []) + [c.verse.id for c in also_carry(m, on)]
    _random.shuffle(ids)
    return ids


def choice_options(v: Verse, on: date) -> list[refs.Ref]:
    program = [x.ref for x in Verse.query.filter(Verse.id != v.id).all() if x.ref]
    seed = int(texts.sha1(f"{v.id}|{on.isoformat()}|choices")[:8], 16)
    return choices.options(v.ref, program, seed)


def hint_tokens(v: Verse, cfg: dict):
    """Partly hidden verse for the reference → text quiz. Empty means no hint
    (hints turned off, or a stage that shows none, like Mastered)."""
    if not v.text or not v.is_active or not cfg["obfuscation"].get("enabled", True):
        return []
    ratio = hints.visible_ratio(v.stage, v.done, cfg)
    if ratio <= 0.0:
        return []
    seed = hints.seed_for(v.id, v.stage, v.done, v.hint_salt)
    return hints.tokenize(v.text, ratio, seed, int(cfg["obfuscation"].get("min_word_len", 3)))


# ---------------- topics ----------------
# Each verse carries a few doctrine tags (scripture/topics.py). They feed the
# coverage page and the weekly topic recall: "Name the verses you know on prayer."

def _ref_order(v: Verse):
    return (refs.BOOKS.index(v.book) if v.book in refs.BOOKS else 999,
            v.chapter or 0, v.verse_start or 0)


def topic_verses(slug: str, stages=None) -> list[Verse]:
    """Verses tagged `slug` (active stages by default), in canon order."""
    stages = stages or schedule.ACTIVE_STAGES
    out = [v for v in Verse.query.filter(Verse.stage.in_(stages), Verse.topics.isnot(None)).all()
           if slug in v.topic_list]
    return sorted(out, key=_ref_order)


def coverage() -> dict:
    """What you know (verses in Daily through Mastered) by standard work, book and topic."""
    active = Verse.query.filter(Verse.stage.in_(schedule.ACTIVE_STAGES)).all()
    backlog = Verse.query.filter_by(stage="backlog").all()
    works = {w: {"n": 0, "books": {}} for w in topics.WORKS}
    for v in active:
        w = topics.work_of(v.book)
        if w:
            works[w]["n"] += 1
            works[w]["books"][v.book] = works[w]["books"].get(v.book, 0) + 1
    for w in works.values():
        w["books"] = sorted(w["books"].items(), key=lambda kv: refs.BOOKS.index(kv[0]))
    by_topic = []
    for slug, name in topics.TOPICS:
        by_topic.append({"slug": slug, "name": name,
                         "n": sum(slug in v.topic_list for v in active),
                         "queued": sum(slug in v.topic_list for v in backlog)})
    by_topic.sort(key=lambda t: -t["n"])
    return {"total": len(active), "works": works,
            "most": max([w["n"] for w in works.values()] + [1]),
            "covered": [t for t in by_topic if t["n"]],
            "gaps": [t for t in by_topic if not t["n"]],
            "untagged": sum(v.principles_at is None for v in active + backlog)}


# ---------------- principles ----------------
# A principle is a truth several verses can teach ("The Holy Ghost sanctifies
# those who are baptized"). Each verse links to 1-3 of them, main teaching
# first, with a note on what that verse adds. The AI builds and tidies the
# list; the weekly round asks "Which verses teach that…?"

def _topic_slug(name: str) -> Optional[str]:
    found = topics.from_names(name or "", most=1)
    return found[0] if found else None


def _sync_topics(v: Verse) -> None:
    """A verse's topics are its principles' topics."""
    v.topics = topics.dump([l.principle.topic for l in v.links if l.principle and l.principle.topic])


def link_verse(v: Verse) -> bool:
    """Ask the AI which principles the verse teaches and link them (replacing
    earlier AI links; links you made by hand stay). False if the AI failed."""
    if not v.text or not ai.available(openai_key()):
        return False
    catalog = [(p.id, p.statement) for p in Principle.query.order_by(Principle.id).all()]
    got = ai.link_principles(v.display_ref, v.text, catalog, [n for _, n in topics.TOPICS],
                             api_key=openai_key())
    if got is None:
        return False
    keep = [l for l in v.links if l.source != "ai"]
    for l in list(v.links):
        if l.source == "ai":
            v.links.remove(l)
    have = {l.principle_id for l in keep}
    for rank, g in enumerate(got):
        pr = db.session.get(Principle, g["id"]) if g["id"] is not None else None
        if pr is None:
            if not g["statement"]:
                continue
            pr = Principle(statement=g["statement"], topic=_topic_slug(g["topic"]))
            db.session.add(pr)
            db.session.flush()
        if pr.id in have:
            continue
        have.add(pr.id)
        v.links.append(VersePrinciple(principle=pr, note=g["note"], rank=rank, source="ai"))
    v.principles_at = datetime.now()
    _sync_topics(v)
    _drop_empty_principles()
    db.session.commit()
    return True


def _drop_empty_principles() -> None:
    db.session.flush()
    used = {pid for (pid,) in db.session.query(VersePrinciple.principle_id).distinct()}
    for pr in Principle.query.all():
        if pr.id not in used:
            db.session.delete(pr)
    db.session.flush()
    db.session.expire_all()


def link_unlinked(limit: int = 5) -> int:
    """Link a few verses that haven't been linked yet (the scheduled job)."""
    if not ai.available(openai_key()):
        return 0
    n = 0
    for v in (Verse.query.filter(Verse.principles_at.is_(None), Verse.text.isnot(None))
              .order_by(Verse.created_at).limit(limit).all()):
        if not link_verse(v):
            break
        n += 1
    return n


BROAD = 5   # a principle with more verses than this is probably a topic


def tidy_principles(only: Optional[list] = None) -> Optional[dict]:
    """One AI pass over the list (or just `only`): merge duplicates, split topics,
    reword. Then each principle still holding more than BROAD verses gets a
    focused pass of its own to split it. Returns what changed, or None if the AI failed."""
    prs = only if only is not None else Principle.query.order_by(Principle.id).all()
    if not prs or not ai.available(openai_key()):
        return None
    catalog = [{"id": p.id, "statement": p.statement,
                "verses": [l.verse.display_ref for l in p.links]} for p in prs]
    ops = ai.tidy_principles(catalog, api_key=openai_key())
    if ops is None:
        return None
    done = {"merged": 0, "split": 0, "reworded": 0}
    by_id = {p.id: p for p in prs}
    for m in ops.get("merge") or []:
        keep = by_id.get(m.get("keep"))
        if keep is None:
            continue
        for did in m.get("drop") or []:
            drop = by_id.get(did)
            if drop is None or drop is keep:
                continue
            have = {l.verse_id for l in keep.links}
            for l in list(drop.links):
                if l.verse_id in have:
                    drop.links.remove(l)
                else:
                    l.principle = keep
            by_id.pop(did, None)
            db.session.flush()
            db.session.delete(drop)
            done["merged"] += 1
        if m.get("statement"):
            keep.statement = m["statement"].strip()
    for sp in ops.get("split") or []:
        old = by_id.get(sp.get("id"))
        if old is None or not sp.get("into"):
            continue
        links = {l.verse.display_ref: l for l in old.links}
        links.update({str(l.verse.reference): l for l in old.links})
        for part in sp["into"]:
            if not part.get("statement"):
                continue
            new = Principle(statement=part["statement"].strip(), topic=old.topic)
            db.session.add(new)
            for ref in part.get("passages") or []:
                l = links.get(ref) or links.get(str(refs.parse(ref) or ""))
                if l is not None and l.principle is old:
                    l.principle = new
        done["split"] += 1
    for rw in ops.get("reword") or []:
        pr = by_id.get(rw.get("id"))
        if pr is not None and rw.get("statement"):
            pr.statement = rw["statement"].strip()
            done["reworded"] += 1
    _drop_empty_principles()
    for v in Verse.query.filter(Verse.principles_at.isnot(None)).all():
        _sync_topics(v)
    db.session.commit()
    if only is None:
        for pr in [p for p in Principle.query.all() if len(p.links) > BROAD]:
            more = tidy_principles(only=[pr])
            if more:
                for k in done:
                    done[k] += more[k]
    return done


KNOWN = schedule.ACTIVE_STAGES


def principle_verses(pr: Principle, stages=None) -> list[tuple[Verse, VersePrinciple]]:
    stages = stages or KNOWN
    out = [(l.verse, l) for l in pr.links if l.verse and l.verse.stage in stages]
    return sorted(out, key=lambda vl: _ref_order(vl[0]))


def check_other_verse(pr: Principle, reference: str) -> dict:
    """In a round you named a verse that isn't linked: ask the AI whether it
    teaches the principle. If it's one of your verses and it does, link it."""
    r = refs.parse(reference or "")
    if r is None:
        return {"ok": False, "message": "That doesn't look like a reference."}
    mine = find_overlap(r)
    text = mine.text if mine else (texts.fetch(str(r)) or (None,))[0]
    if not text:
        return {"ok": False, "message": f"Couldn't load {r.display} to check it."}
    if mine and any(l.principle_id == pr.id for l in mine.links):
        return {"ok": True, "teaches": True, "mine": True, "vid": mine.id,
                "message": f"{mine.display_ref} is already one of the verses for this."}
    verdict = ai.judge(pr.statement, r.display, text, api_key=openai_key())
    if verdict is None:
        return {"ok": False, "message": "Couldn't check just now. Try again in a moment."}
    if not verdict["teaches"]:
        return {"ok": True, "teaches": False,
                "message": f"Not quite: {r.display} doesn't clearly teach this."}
    if mine:
        mine.links.append(VersePrinciple(principle=pr, note=verdict["note"],
                                         rank=len(mine.links), source="check"))
        _sync_topics(mine)
        db.session.commit()
        return {"ok": True, "teaches": True, "mine": True, "vid": mine.id,
                "message": f"Yes. {mine.display_ref} teaches it too; it's now linked. {verdict['note']}"}
    return {"ok": True, "teaches": True, "mine": False,
            "message": f"Yes, {r.display} teaches it ({verdict['note']}), but it isn't one of your verses yet."}


def match_answers(pr: Principle, answers: list[str]) -> dict:
    """Grade typed references for "Which verses teach that…?". Each answer that
    overlaps a verse you know for this principle is named; any other reference
    goes to the AI check (and is linked if it's yours and it teaches it)."""
    known = principle_verses(pr)
    named, others, bad = set(), [], []
    for raw in answers:
        r = refs.parse(raw or "")
        if r is None:
            if (raw or "").strip():
                bad.append(raw.strip())
            continue
        hit = [v for v, _ in known if refs.overlaps(r, v.ref)]
        if hit:
            named.update(v.id for v in hit)
            continue
        res = check_other_verse(pr, str(r)) if ai.available(openai_key()) else {
            "ok": False, "message": f"{r.display} isn't one of the verses linked to this."}
        others.append({"ref": r.display, **res})
    return {"named": sorted(named), "others": others, "bad": bad}


# ----- the weekly principle round -----
ROUND_EVERY_DAYS = 7
ROUND_SIZE = 5


def _round_state() -> dict:
    st = json.loads(kv_get("principle_round") or "{}")
    st.setdefault("asked", {})
    return st


def _save_round_state(st: dict) -> None:
    kv_set("principle_round", json.dumps(st))
    db.session.commit()


def round_candidates() -> list[Principle]:
    """Principles with at least one verse past Daily (a real test of recall).
    Daily verses that teach it still count when you name them."""
    out = []
    for pr in Principle.query.all():
        if any(l.verse and l.verse.stage in ("weekly", "monthly", "mastered") for l in pr.links):
            out.append(pr)
    return out


def weekly_round(on: date) -> Optional[list[Principle]]:
    """This week's principles to recall, or None if done this week or none qualify.
    Ones you missed last time come back first, then never-asked ones, then the
    longest ago; one per verse where possible."""
    import random as _random
    st = _round_state()
    if st.get("done") and (on - date.fromisoformat(st["done"])).days < ROUND_EVERY_DAYS:
        return None
    cur = st.get("current")
    if cur:
        prs = [p for p in (db.session.get(Principle, i) for i in cur) if p is not None]
        if prs:
            return prs
    cands = round_candidates()
    if not cands:
        return None
    rnd = _random.Random(on.toordinal())
    rnd.shuffle(cands)
    missed = st.get("missed", {})
    # Missed last time, then never asked (""); among equals, principles several
    # of your verses teach.
    cands.sort(key=lambda p: (str(p.id) not in missed, st["asked"].get(str(p.id), ""),
                              -min(len(principle_verses(p)), 3)))
    picked, used = [], set()
    for pr in cands:                       # spread across verses
        vids = {l.verse_id for l in pr.links}
        if vids & used:
            continue
        picked.append(pr)
        used |= vids
        if len(picked) == ROUND_SIZE:
            break
    for pr in cands:                       # top up if needed
        if len(picked) == ROUND_SIZE:
            break
        if pr not in picked:
            picked.append(pr)
    st["current"] = [p.id for p in picked]
    _save_round_state(st)
    return picked


def record_round(results: dict[int, dict[str, bool]], on: date) -> tuple[int, int]:
    """results: {principle_id: {verse_id: named?}}. A principle is answered when
    you name at least one verse that teaches it; the rest of the verses that
    teach it are there to learn from, not counted against you. Each verse you
    named is logged as a practice review ("principle"). A principle you miss
    comes back next week. Returns (answered, asked)."""
    st = _round_state()
    missed = st.setdefault("missed", {})
    answered = 0
    for pid, verses in results.items():
        st["asked"][str(pid)] = on.isoformat()
        hit = False
        for vid, ok in verses.items():
            v = db.session.get(Verse, vid)
            if not ok or v is None or not v.is_active:
                continue
            hit = True
            db.session.add(Review(verse_id=v.id, stage=v.stage, position=v.done, mode="principle",
                                  result="got", counted=False, practice=True,
                                  answer=str(pid), reviewed_at=_stamp(on)))
        answered += hit
        if hit:
            missed.pop(str(pid), None)
        else:
            missed[str(pid)] = on.isoformat()
    st.setdefault("log", []).append({"d": on.isoformat(), "asked": len(results), "answered": answered})
    st["log"] = st["log"][-60:]
    if st.get("current") is None or set(st["current"]) <= {int(k) for k in results}:
        st["done"], st["current"] = on.isoformat(), None   # this week's round is done
    _save_round_state(st)
    return answered, len(results)


def single_witness() -> list[tuple[Principle, Verse]]:
    """Principles you know only one verse for: room for a second witness."""
    out = []
    for pr in Principle.query.all():
        known = principle_verses(pr)
        if len(known) == 1:
            out.append((pr, known[0][0]))
    return sorted(out, key=lambda pv: pv[0].statement)


def unique_principle(v: Verse) -> Optional[VersePrinciple]:
    """The verse's main principle that no other verse you know teaches, if any:
    only then is "Which verse teaches this?" a fair question with one answer."""
    for l in v.links:
        others = [x for x in l.principle.links if x.verse_id != v.id and x.verse and x.verse.stage in KNOWN]
        if not others:
            return l
    return None


# ---------------- load forecast ----------------
# Roughly how many reviews a day you'll have over the next two years at a given
# auto-add pace, from the verses you have now plus one new verse every n days.
# Assumes every review is done on time; misses add a little.

FORECAST_DAYS = 730
_MONTH = 30.44


def _review_offsets(stage: str, done: int, start: float, cfg: dict, end: float) -> list[float]:
    cad, m = cfg["cadence"], cfg["mastered"]
    steps = []  # (gap before this review, in days); the first one is `start` itself
    plan = [("daily", int(cad["daily_repeats"]), 1.0),
            ("weekly", int(cad["weekly_repeats"]), 7.0),
            ("monthly", int(cad["monthly_repeats"]), _MONTH)]
    order = [p[0] for p in plan]
    if stage in order:
        for st, n, gap in plan[order.index(stage):]:
            left = n - done if st == stage else n
            steps += [gap] * max(left, 0)
        mastered_from = 0
    else:
        mastered_from = done
    out, t, first = [], start, True
    for gap in steps:
        t = t if first else t + gap
        first = False
        if t >= end:
            return out
        out.append(t)
    months = list(m.get("review_months") or [3, 6, 12])[mastered_from:]
    yearly = float(m.get("yearly_interval", 12))
    i = 0
    while True:
        gap = (months[i] if i < len(months) else yearly) * _MONTH
        t = t if first else t + gap
        first = False
        if t >= end:
            return out
        out.append(t)
        i += 1


def forecast(on: date, cfg: dict, every_n: int) -> dict:
    end, buckets = float(FORECAST_DAYS), 24
    counts = [0] * buckets
    width = FORECAST_DAYS / buckets

    def add(offsets):
        for t in offsets:
            if t >= 0:
                counts[min(int(t // width), buckets - 1)] += 1

    for v in Verse.query.filter(Verse.stage.in_(schedule.ACTIVE_STAGES)).all():
        start = max(float((v.due_date - on).days), 0.0) if v.due_date else 0.0
        add(_review_offsets(v.stage, v.done or 0, start, cfg, end))
    added = 0
    if every_n > 0:
        last = kv_get("last_auto_added")
        t = float(every_n)
        if last:
            t = max(float((date.fromisoformat(last[:10]) - on).days + every_n), 1.0)
        while t < end:
            add(_review_offsets("daily", 0, t, cfg, end))
            added += 1
            t += every_n
    per_day = [round(c / width, 1) for c in counts]
    return {"months": per_day, "now": round(per_day[0]), "y1": round(per_day[11]),
            "y2": round(per_day[23]), "added": added}


def forecasts(on: date, cfg: dict, most: int = 14) -> dict[int, dict]:
    """Forecasts for every auto-add interval 0..most, so the Settings page can
    update as you change the number."""
    return {n: forecast(on, cfg, n) for n in range(0, most + 1)}


# ---------------- random practice ----------------

RANDOM_PICK = 5


def random_practice_ids(on: date, seed: Optional[int] = None, n: int = RANDOM_PICK) -> list[str]:
    """Up to n verses you know that aren't due today, picked at random: a cold
    check. Verses not yet quizzed today come first, so a second round gets new ones."""
    import random as _random
    due = {v.id for v in review_queue(on)}
    pool = [v for v in Verse.query.filter(Verse.stage.in_(schedule.ACTIVE_STAGES)).all()
            if v.id not in due and v.sched() is not None]
    rnd = _random.Random(seed)
    rnd.shuffle(pool)
    seen_today = {r.verse_id for r in Review.query.filter(Review.mode.in_(QUIZ_MODES)).all()
                  if r.reviewed_at and r.reviewed_at.date() == on}
    pool.sort(key=lambda v: v.id in seen_today)   # stable: still random within each group
    return [v.id for v in pool[:n]]


# ---------------- progress ----------------

def _ref_grade(r: Review) -> Optional[str]:
    """The reference grade for a review that asked "Which verse is this?".
    Older reviews didn't store it, so it's worked out from the answer."""
    if r.ref_grade:
        return r.ref_grade
    if r.mode not in ("both", "text_to_ref") or r.verse is None or r.verse.ref is None:
        return None
    return refs.grade(r.answer, r.verse.ref)[0] if r.answer else "wrong"


def _known_since(v: Verse) -> Optional[date]:
    days = [d for d in (v.start_date,) if d]
    days += [r.reviewed_at.date() for r in v.reviews if r.reviewed_at]
    return min(days) if days else (v.created_at.date() if v.created_at else None)


def _past_daily_on(v: Verse) -> Optional[date]:
    """When the verse first got past Daily (its first review in a later stage)."""
    if v.stage in ("daily", "backlog"):
        return None
    later = [r.reviewed_at.date() for r in v.reviews
             if r.stage in ("weekly", "monthly", "mastered") and r.reviewed_at]
    return min(later) if later else _known_since(v)


def _pct(n: int, d: int) -> Optional[int]:
    return round(100 * n / d) if d else None


def progress_report(on: date) -> dict:
    active = Verse.query.filter(Verse.stage.in_(schedule.ACTIVE_STAGES)).all()
    counts = stage_counts()

    # Verses over time, one point a week.
    since = [d for d in (_known_since(v) for v in active) if d]
    past = [d for d in (_past_daily_on(v) for v in active) if d]
    series = []
    if since:
        start = min(since) - timedelta(days=min(since).weekday())
        d = start
        while d <= on + timedelta(days=6):
            end = min(d + timedelta(days=6), on)
            series.append({"date": end, "known": sum(x <= end for x in since),
                           "past": sum(x <= end for x in past)})
            d += timedelta(days=7)

    reviews = (Review.query.filter(Review.mode.in_(QUIZ_MODES + ("auto",)))
               .order_by(Review.reviewed_at).all())
    def window(days: Optional[int]):
        lo = on - timedelta(days=days) if days else date.min
        rs = [r for r in reviews if r.reviewed_at and r.reviewed_at.date() > lo]
        quiz = [r for r in rs if r.mode in QUIZ_MODES]
        due = [r for r in quiz if not r.practice]
        refs_ = [g for g in (_ref_grade(r) for r in quiz) if g]
        lost = sum(r.result == "skipped" for r in rs)
        res = {k: sum(r.result == k for r in quiz) for k in ("got", "shaky", "missed")}
        return {"n": len(quiz), "results": res,
                "got_pct": _pct(res["got"], len(quiz)),
                "ref_pct": _pct(sum(g == "exact" for g in refs_), len(refs_)), "ref_n": len(refs_),
                "on_time_pct": _pct(len(due), len(due) + lost), "lost": lost,
                "random": sum(r.random for r in quiz)}

    # Accuracy by stage (all time).
    by_stage = []
    for st in schedule.ACTIVE_STAGES:
        rs = [r for r in reviews if r.mode in QUIZ_MODES and r.stage == st]
        if rs:
            by_stage.append({"stage": st, "n": len(rs),
                             "got": _pct(sum(r.result == "got" for r in rs), len(rs)),
                             "missed": _pct(sum(r.result == "missed" for r in rs), len(rs))})

    # Weekly "got it" rate, the last 8 weeks.
    weeks = []
    for i in range(7, -1, -1):
        end = on - timedelta(days=7 * i)
        rs = [r for r in reviews if r.mode in QUIZ_MODES and r.reviewed_at
              and end - timedelta(days=7) < r.reviewed_at.date() <= end]
        weeks.append({"end": end, "n": len(rs), "got": _pct(sum(r.result == "got" for r in rs), len(rs))})

    since = (on - timedelta(days=30)).isoformat()
    log = [x for x in _round_state().get("log", []) if x["d"] > since]
    recall = {"rounds": len(log), "answered": sum(x["answered"] for x in log),
              "asked": sum(x["asked"] for x in log)}
    recall["pct"] = _pct(recall["answered"], recall["asked"])

    weakest = sorted((v for v in active if shaky_count(v) >= NEEDS_WORK), key=lambda v: -shaky_count(v))[:5]
    return {"known": len(active), "past_daily": len([v for v in active if v.stage != "daily"]),
            "mastered": counts["mastered"], "series": series,
            "last30": window(30), "all": window(None), "by_stage": by_stage, "weeks": weeks,
            "recall": recall, "weakest": [(v, shaky_count(v)) for v in weakest]}
