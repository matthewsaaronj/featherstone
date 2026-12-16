from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from typing import Optional

from flask import (Blueprint, abort, current_app, flash, redirect, render_template,
                   request, session, url_for)

from scripture import ai, clues, phrase, refs, schedule, texts

from . import automation
from . import services as svc
from . import tags
from .models import PushSubscription, Tag, Verse, db

bp = Blueprint("main", __name__)


def today() -> date:
    override = current_app.config.get("TODAY_OVERRIDE")
    return date.fromisoformat(override) if override else date.today()


@bp.before_app_request
def _upkeep():
    if request.endpoint and request.endpoint != "static":
        svc.daily_upkeep(today())


THEMES = ("system", "light", "dark")


@bp.app_context_processor
def _globals():
    theme = svc.get_settings().get("appearance", {}).get("theme", "system")
    return {"today": today(), "STAGE_TITLES": svc.STAGE_TITLES, "first_letters": svc.first_letters,
            "clue_display": clues.display,
            "theme": theme if theme in THEMES else "system"}


@bp.get("/")
def index():
    view = svc.today_view(today())
    return render_template("today.html", tab="today", to_write=tags.to_write(today()), **view)


@bp.get("/progress")
def progress():
    return render_template("progress.html", tab="verses", p=svc.progress_report(today()),
                           recall=tags.recall(today()))


@bp.get("/coverage")
def coverage():
    return render_template("coverage.html", tab="verses", cov=svc.coverage(),
                           tags=[(t, len(tags.verses_of(t))) for t in tags.all_tags()])


@bp.route("/tags/<int:tid>", methods=["GET", "POST"])
def tag(tid: int):
    """Every verse you gave this tag, with what you wrote. POST renames it."""
    t = db.session.get(Tag, tid) or abort(404)
    if request.method == "POST":
        t = tags.rename(t, request.form.get("name", ""))
        flash("Tag renamed.")
        return redirect(url_for("main.tag", tid=t.id))
    return render_template("tag.html", tab="verses", t=t, known=tags.verses_of(t),
                           queued=tags.verses_of(t, ("backlog",)), others=tags.without(t),
                           ai_ready=ai.available(svc.openai_key()))


@bp.post("/tags/<int:tid>/verses")
def tag_verses(tid: int):
    """Give this tag to verses you already have."""
    t = db.session.get(Tag, tid) or abort(404)
    added = tags.add_verses(t, request.form.getlist("vid"))
    if added:
        flash(f"Added {added[0].display_ref if len(added) == 1 else f'{len(added)} verses'} to “{t.name}”.")
    return redirect(url_for("main.tag", tid=t.id))


@bp.post("/tags/<int:tid>/delete")
def tag_delete(tid: int):
    t = db.session.get(Tag, tid) or abort(404)
    name = t.name
    db.session.delete(t)
    db.session.commit()
    flash(f"Removed the tag “{name}”. Its verses are unchanged.")
    return redirect(url_for("main.coverage"))


@bp.route("/verse/<vid>/remember", methods=["GET", "POST"])
def remember(vid: str):
    """Write your summary, pick the core phrase, add tags."""
    v = db.session.get(Verse, vid) or abort(404)
    back = request.values.get("back") if request.values.get("back") in ("today", "review") else ""
    if request.method == "POST":
        first, last = _as_int(request.form.get("first")), _as_int(request.form.get("last"))
        span = (first, last) if 0 <= first <= last else (None, None)
        moved = span[0] is not None and request.form.get("sha") != (v.text_sha or "")
        if moved:            # the words it counted aren't the words there now
            span = v.phrase_span or (None, None)
        tags.save_notes(v, request.form.get("summary", ""), *span,
                        request.form.getlist("tag") + [request.form.get("new_tag", "")])
        if moved:
            flash("Saved, but the verse's text changed while you were writing. Pick the core phrase again.", "error")
        else:
            flash(f"Saved what you wrote about {v.display_ref}.")
        if back:
            return redirect(url_for("main.index"))
        return redirect(url_for("main.verse", vid=v.id) + "#remember")
    words, n = [], 0
    for para in (v.text or "").split("\n\n"):
        toks = [para[a:b] for a, b in phrase.tokens(para)]
        words.append([(n + i, w) for i, w in enumerate(toks)])
        n += len(toks)
    return render_template("remember.html", tab="today" if back else "verses", v=v, back=back,
                           words=words, span=v.phrase_span, all_tags=tags.names())


@bp.get("/stage/<stage>")
def stage(stage: str):
    if stage not in schedule.STAGES:
        abort(404)
    sorts = dict(session.get("sorts") or {})
    if request.args.get("sort") in svc.SORTS:
        sorts[stage] = request.args["sort"]
        session["sorts"] = sorts
    sort = sorts.get(stage, "order")
    items = svc.stage_view(stage, today(), sort)
    up = svc.up_next() if stage == "backlog" else None
    return render_template("stage.html", tab="verses", stage=stage, items=items, sort=sort,
                           sorts={**svc.SORTS, "order": "Queue" if stage == "backlog" else "Due"},
                           up_next_id=up.id if up else None,
                           counts=svc.stage_counts(), n_due=svc.today_view(today())["n_due"],
                           tags=[(t, len(t.verses)) for t in tags.all_tags()])


@bp.get("/verses")
def verses():
    return redirect(url_for("main.stage", stage="daily"))


@bp.get("/verse/<vid>")
def verse(vid: str):
    v = db.session.get(Verse, vid) or abort(404)
    cfg = svc.get_settings()
    s = v.sched()
    # Same order as the stage list, so swiping walks the list.
    sort = (session.get("sorts") or {}).get(v.stage, "order")
    ids = [it.verse.id for it in svc.stage_view(v.stage, today(), sort)]
    pos = ids.index(v.id) if v.id in ids else None
    nav = None
    if pos is not None and len(ids) > 1:
        nav = {"pos": pos + 1, "total": len(ids),
               "prev": ids[pos - 1] if pos > 0 else None,
               "next": ids[pos + 1] if pos + 1 < len(ids) else None}
    return render_template(
        "verse.html", nav=nav, tab="verses", v=v, s=s, cfg=cfg, practice=svc.is_practice(v, today()),
        open_until=schedule.window_end(s, cfg) if s else None,
        label=schedule.label(s, cfg) if s else None,
        progress=svc.progress(v, cfg), rhythm=svc.rhythm(v),
        reviews=v.reviews[:8], overdue=bool(s and schedule.is_overdue(s, today())),
        struggling=svc.struggling(v), move_back=svc.MOVE_BACK.get(v.stage),
        memorizing=(svc.memorize_verse() == v),
        carry=_carry_status(v),
        is_up_next=(v.stage == "backlog" and svc.up_next() == v),
        ai_ready=ai.available(svc.openai_key()),
    )


def _carry_status(v: Verse) -> Optional[str]:
    """"picked", "auto" (on Also carry because the app chose it) or "" (not on it)."""
    m = svc.memorize_verse()
    if not v.is_active or v == m:
        return None
    if svc.is_carry_picked(v):
        return "picked"
    return "auto" if any(c.verse == v for c in svc.also_carry(m, today())) else ""


@bp.get("/memorize")
def memorize():
    v = svc.memorize_verse()
    if v is None:
        flash("No verse to memorize yet. Start one from your Backlog.")
        return redirect(url_for("main.index"))
    return render_template("memorize.html", tab="today", v=v, current=True)


@bp.get("/memorize/<vid>")
def memorize_verse(vid: str):
    """The same full-screen practice page for any active verse."""
    v = db.session.get(Verse, vid) or abort(404)
    if not v.is_active:
        return redirect(url_for("main.verse", vid=v.id))
    return render_template("memorize.html", tab="today", v=v, current=(svc.memorize_verse() == v))


@bp.post("/verse/<vid>/memorize")
def verse_memorize(vid: str):
    v = db.session.get(Verse, vid) or abort(404)
    if not v.is_active:
        abort(400)
    svc.pin_memorize(v, today())
    db.session.commit()
    flash(f"{v.display_ref} is your verse of the day.")
    return redirect(url_for("main.index"))


@bp.post("/verse/<vid>/carry")
def verse_carry(vid: str):
    """Add a verse to Also carry, or take it off (from Today or the verse page)."""
    v = db.session.get(Verse, vid) or abort(404)
    if not v.is_active:
        abort(400)
    if request.form.get("action") == "add":
        if svc.pick_carry(v):
            flash(f"Carrying {v.display_ref} until you take it off.")
        else:
            flash(f"You're already carrying {svc.CARRY_MAX}. Take one off first.", "error")
    else:
        svc.drop_carry(v, today())
        flash(f"{v.display_ref} is off your Also carry list.")
    db.session.commit()
    if request.form.get("back") == "today":
        return redirect(url_for("main.index"))
    return redirect(url_for("main.verse", vid=v.id))


@bp.post("/verse/<vid>/up-next")
def verse_up_next(vid: str):
    v = db.session.get(Verse, vid) or abort(404)
    if v.stage != "backlog":
        abort(400)
    svc.put_up_next(v)
    db.session.commit()
    flash(f"{v.display_ref} is up next. It starts on the next auto-add day.")
    return redirect(url_for("main.verse", vid=v.id))


@bp.post("/verse/<vid>/start")
def verse_start(vid: str):
    v = db.session.get(Verse, vid) or abort(404)
    if v.stage != "backlog":
        abort(400)
    svc.start_verse(v, today())
    db.session.commit()
    flash(f"{v.display_ref} is in Daily, starting today.")
    return redirect(url_for("main.verse", vid=v.id))


@bp.post("/verse/<vid>/text")
def verse_text(vid: str):
    v = db.session.get(Verse, vid) or abort(404)
    action = request.form.get("action")
    if action == "refetch":
        fetched = texts.fetch(v.reference)
        if not fetched:
            flash("Couldn't fetch the text right now.", "error")
        elif texts.sha1(fetched[0]) == v.text_sha:
            flash("Text checked: it matches the source.")
        else:
            svc.set_text(v, *fetched)
            db.session.commit()
            flash("Text updated from the source.")
    elif action == "save":
        body = (request.form.get("text") or "").strip()
        if body:
            svc.set_text(v, body, "manual", manual=True)
            db.session.commit()
            flash("Your text is saved and won't be replaced automatically.")
    return redirect(url_for("main.verse", vid=v.id))


@bp.post("/verse/<vid>/reference")
def verse_reference(vid: str):
    """Widen or narrow a Backlog verse."""
    v = db.session.get(Verse, vid) or abort(404)
    before = v.display_ref
    res = svc.change_reference(v, request.form.get("reference", ""))
    if res.error:
        flash(res.error, "error")
    elif v.display_ref != before:
        flash(f"Changed {before} to {v.display_ref}.")
    return redirect(url_for("main.verse", vid=v.id))


@bp.post("/verse/<vid>/delete")
def verse_delete(vid: str):
    """Delete a verse from any stage, with its review history."""
    v = db.session.get(Verse, vid) or abort(404)
    name, stage = v.display_ref, v.stage
    db.session.delete(v)
    db.session.commit()
    if request.form.get("quiet"):          # swipe to delete on a list
        return ("", 204)
    flash(f"Deleted {name}.")
    if request.form.get("next") == "add":
        return redirect(url_for("main.add"))
    return redirect(url_for("main.stage", stage=stage))


# The Add page keeps a "round" in the session so you can work through
# suggestions without starting over: the theme, every verse already suggested
# (never offered twice), the suggestion on screen, and what you've added.
# Every action posts and redirects back here, so a refresh never adds twice.

def _round() -> dict:
    r = session.get("adding")
    if not r or r.get("day") != today().isoformat():
        r = {"day": today().isoformat(), "topic": None, "seen": [], "current": None,
             "text": None, "added": [], "error": None}
    return r


def _save_round(r: dict) -> None:
    session["adding"] = r
    session.modified = True


def _next_suggestion(r: dict) -> None:
    sug = svc.suggest_verse(r["topic"], r["seen"])
    r["seen"] = sug.seen[-150:]
    r["error"] = sug.error
    r["current"] = sug.ref.display if sug.ref else None
    fetched = texts.fetch(str(sug.ref)) if sug.ref else None
    r["text"] = fetched[0] if fetched else None


@bp.route("/add", methods=["GET", "POST"])
def add():
    cfg = svc.get_settings()
    r = _round()
    ai_ready = ai.available(svc.openai_key())
    if request.method == "POST":
        action = request.form.get("action", "add")
        if action in ("suggest", "skip"):
            if not ai_ready:
                flash("Add an OpenAI API key in Settings → Connections to use AI suggestions.", "error")
            else:
                if action == "suggest":
                    # Blank: the default theme from Settings.
                    r["topic"] = ((request.form.get("topic") or "").strip()
                                  or cfg["auto_add"].get("topic_default", "").strip())
                _next_suggestion(r)
        elif action == "clear":
            r = _round() | {"topic": r["topic"], "seen": r["seen"]}
            r["added"], r["current"], r["text"], r["error"] = [], None, None, None
        elif action in ("add", "today"):
            reference = request.form.get("reference", "")
            from_ai = request.form.get("origin") == "ai"
            res = svc.add_verse(reference, origin="ai" if from_ai else "manual")
            if res.error:
                flash(res.error, "error")
                if not from_ai:
                    session["add_reference"] = reference  # keep what was typed
            else:
                v = res.verse
                for w in res.warnings:
                    flash(w, "error")
                if action == "today":
                    svc.start_verse(v, today())
                    db.session.commit()
                    n, limit = svc.stage_counts()["daily"], int(cfg["auto_add"].get("daily_limit", 0) or 0)
                    if limit and n > limit:
                        flash(f"Daily now has {n} verses, over your limit of {limit}.", "error")
                r["added"] = ([v.id] + [x for x in r["added"] if x != v.id])[:20]
                if from_ai and ai_ready:
                    _next_suggestion(r)  # straight on to the next one
        _save_round(r)
        return redirect(url_for("main.add"))

    added = [v for v in (db.session.get(Verse, i) for i in r["added"]) if v is not None]
    return render_template(
        "add.html", tab="add", ai_ready=ai_ready, r=r, added=added,
        topic=r["topic"] or "", default_topic=cfg["auto_add"].get("topic_default", ""),
        reference=session.pop("add_reference", ""),
        daily_count=svc.stage_counts()["daily"],
        daily_limit=int(cfg["auto_add"].get("daily_limit", 0) or 0))


def _as_int(s) -> int:
    try:
        return int(s)
    except (TypeError, ValueError):
        return -1


def _int(name: str, default: int, lo: int = 0, hi: int = 999) -> int:
    try:
        return max(lo, min(hi, int(request.form.get(name, default))))
    except (TypeError, ValueError):
        return default


@bp.route("/settings", methods=["GET", "POST"])
def settings():
    cfg = svc.get_settings()
    if request.method == "POST":
        cfg["cadence"]["daily_repeats"] = _int("daily_repeats", cfg["cadence"]["daily_repeats"], 1, 60)
        cfg["cadence"]["weekly_repeats"] = _int("weekly_repeats", cfg["cadence"]["weekly_repeats"], 1, 60)
        cfg["cadence"]["monthly_repeats"] = _int("monthly_repeats", cfg["cadence"]["monthly_repeats"], 1, 120)
        try:
            months = [int(x) for x in request.form.get("review_months", "").replace(" ", "").split(",") if x]
            if months and all(1 <= m <= 60 for m in months):
                cfg["mastered"]["review_months"] = months
        except ValueError:
            flash("Mastered checks should be months separated by commas, like 3, 6, 12.", "error")
        cfg["mastered"]["yearly_interval"] = _int("yearly_interval", cfg["mastered"]["yearly_interval"], 1, 60)
        cfg["auto_add"]["every_n_days"] = _int("every_n_days", cfg["auto_add"]["every_n_days"], 0, 365)
        g = cfg.setdefault("grace_days", {})
        for st in ("weekly", "monthly", "mastered"):
            g[st] = _int(f"grace_{st}", schedule.grace_days(st, cfg), 0, schedule.MAX_GRACE_DAYS[st])
        cfg["auto_add"]["daily_limit"] = _int("daily_limit", cfg["auto_add"].get("daily_limit", 7), 0, 100)
        cfg["auto_add"]["topic_default"] = (request.form.get("topic_default") or "").strip()
        cfg["auto_add"]["chatgpt_fallback"] = request.form.get("chatgpt_fallback") == "on"
        cfg["obfuscation"]["enabled"] = request.form.get("hints_enabled") == "on"
        n = cfg.setdefault("notify", {})
        n["enabled"] = request.form.get("notify_enabled") == "on"
        n["evening_enabled"] = request.form.get("notify_evening_enabled") == "on"
        n["midday_enabled"] = request.form.get("notify_midday_enabled") == "on"
        for key in ("morning", "midday", "evening"):
            val = (request.form.get(f"notify_{key}") or "").strip()
            if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", val):
                n[key] = val
        # Connections: personal parameters
        if request.form.get("openai_remove") == "on":
            svc.kv_set("secret.openai_api_key", None)
        elif (request.form.get("openai_key") or "").strip():
            svc.kv_set("secret.openai_api_key", request.form["openai_key"].strip())
        if request.form.get("theme") in THEMES:
            cfg.setdefault("appearance", {})["theme"] = request.form["theme"]
        if request.form.get("answer_style") in svc.ANSWER_STYLES:
            cfg.setdefault("quiz", {})["answer_style"] = request.form["answer_style"]
        svc.save_settings(cfg)
        flash("Settings saved.")
        return redirect(url_for("main.settings"))
    key = svc.openai_key()
    return render_template("settings.html", tab="settings", cfg=cfg, ai_ready=ai.available(key),
                           openai_hint=("…" + key[-4:]) if key else None,
                           openai_source=svc.openai_key_source(),
                           last_auto_added=svc.kv_get("last_auto_added"),
                           forecasts=svc.forecasts(today(), cfg),
                           backlog_n=svc.stage_counts()["backlog"],
                           vapid_key=current_app.config["VAPID_PUBLIC_KEY"] if automation.vapid_ready() else "",
                           devices=PushSubscription.query.count())


# ---------------- quiz ----------------
#
# The queue isn't stored: after a review the verse's due date moves on, so it
# drops out of review_queue() by itself. The session only keeps this sitting's
# progress (how many done, results, verses skipped for now).
#
# A practice sitting instead has a fixed "set" of verse ids (one verse or a
# whole stage) and works through each once. A verse that happens to be due
# counts as its review; any other verse is practice and never counts.

def _new_sitting(verse_ids: list[str] | None = None) -> dict:
    return {"day": today().isoformat(), "done": 0, "total": len(verse_ids or []),
            "skipped": [], "seen": [], "set": verse_ids,
            "results": {"got": 0, "shaky": 0, "missed": 0}}


def _clue_day(s: dict) -> date:
    """The date clues are picked from. Carry practice uses its own, so it never
    shows the clue that day's real review will ask with."""
    return date.fromisoformat(s["clue_day"]) if s.get("clue_day") else today()


def _sitting() -> dict:
    s = session.get("sitting")
    if not s or s.get("day") != today().isoformat():
        s = _new_sitting()
    s.setdefault("seen", [])
    s.setdefault("set", None)
    return s


def _save_sitting(s: dict) -> None:
    session["sitting"] = s
    session.modified = True


def _current(s: dict):
    if s.get("set") is not None:
        seen = set(s["seen"])
        queue = [v for v in (db.session.get(Verse, i) for i in s["set"])
                 if v is not None and v.id not in seen and v.sched() is not None]
    else:
        queue = svc.review_queue(today())
    skipped = set(s["skipped"])
    ordered = [v for v in queue if v.id not in skipped] + [v for v in queue if v.id in skipped]
    s["total"] = max(s["total"], s["done"] + len(ordered))
    return ordered[0] if ordered else None, len(ordered)


def _quiz_ctx(v: Verse, s: dict, mode: str) -> dict:
    cfg = svc.get_settings()
    sch = v.sched()
    carry = bool(s.get("carry"))
    practice = carry or svc.is_practice(v, today())
    return {"tab": "today", "carry": carry, "v": v, "mode": mode, "cfg": cfg, "practice": practice,
            "open_until": schedule.window_end(sch, cfg),
            "stage_label": schedule.label(sch, cfg),
            "overdue": schedule.is_overdue(sch, today()),
            "position": s["done"] + 1, "total": max(s["total"], 1), "random": bool(s.get("random")),
            "pct": round(100 * s["done"] / max(s["total"], 1))}


# Each review has two steps for the same verse: "Which verse is this?" from a
# clue, then "Now say the whole verse". The reference check from step 1 waits
# in the sitting (s["ref"]) until step 2's self-grade, and the two make one result.

def _ref_result(s: dict, v: Verse) -> Optional[dict]:
    r = s.get("ref")
    return r if r and r.get("vid") == v.id else None


@bp.get("/review")
def review():
    if request.args.get("start"):
        # One question from your tags comes first, before the verses can prime it.
        if tags.question(today()) and svc.review_queue(today()):
            return redirect(url_for("main.review_tag"))
        session.pop("sitting", None)
    s = _sitting()
    v, remaining = _current(s)
    _save_sitting(s)
    if v is None:
        return render_template("review_done.html", tab="today", s=s,
                               counts=svc.stage_counts(), practice_set=s.get("set") is not None,
                               random=bool(s.get("random")), carry=bool(s.get("carry")),
                               to_write=tags.to_write(today()) if s.get("set") is None else None)
    ctx = _quiz_ctx(v, s, "both")
    plan = svc.review_plan(v, _clue_day(s), ctx["cfg"])
    ctx["plan"] = plan
    ref = _ref_result(s, v)
    if ref is not None:
        # Step 2: say the whole verse.
        ctx["ref"] = ref
        ctx["suggested"] = clues.combine(ref["grade"], "got")
        ctx["standing"] = svc.standing(v, ctx["cfg"])
        return render_template("review_recite.html", **ctx)
    # Step 1: which verse is this? ?answer=type|choice switches style for this question.
    style = request.args.get("answer")
    if style not in ("type", "choice"):
        style = svc.answer_style(v, _clue_day(s), ctx["cfg"])
    if not svc.choices_allowed(v, ctx["cfg"]):
        style = "type"
    ctx["style"] = style
    ctx["choices_allowed"] = svc.choices_allowed(v, ctx["cfg"])
    if style == "choice":
        ctx["options"] = svc.choice_options(v, _clue_day(s))
    ctx["books"] = refs.BOOKS
    return render_template("review.html", **ctx)


@bp.route("/review/tag", methods=["GET", "POST"])
def review_tag():
    """The tag question that opens the daily review: name a verse you gave it."""
    if request.method == "POST":
        t = db.session.get(Tag, _as_int(request.form.get("tag")))
        if t is None:
            return redirect(url_for("main.review", start=1))
        gave_up = request.form.get("gave_up") == "1"
        res = tags.grade(t, "" if gave_up else request.form.get("answer", ""))
        if not gave_up and not any(res.values()):
            return redirect(url_for("main.review_tag"))        # nothing typed
        tags.record(t, bool(res["named"]), today())
        session["tag_answer"] = {"day": today().isoformat(), "tag": t.id, **res}
        return redirect(url_for("main.review_tag", answer=1))
    res = session.get("tag_answer") or {}
    t = None
    if request.args.get("answer") and res.get("day") == today().isoformat():
        t = db.session.get(Tag, res["tag"])
    if t is None:
        res, t = None, tags.question(today())
    if t is None:
        return redirect(url_for("main.review", start=1))
    extra = [v for v in (db.session.get(Verse, i) for i in (res or {}).get("extra", [])) if v]
    return render_template("review_tag.html", tab="today", t=t, res=res, extra=extra,
                           known=tags.verses_of(t), due=[v.id for v in svc.review_queue(today())])


@bp.post("/review/tag/add")
def review_tag_add():
    """A verse you named that didn't have the tag: add it, or leave it off."""
    res = session.get("tag_answer") or {}
    t, vid = db.session.get(Tag, res.get("tag") or -1), request.form.get("vid")
    v = db.session.get(Verse, vid) if t and vid in res.get("extra", []) else None
    if v is None:
        return redirect(url_for("main.review", start=1))
    res["extra"] = [x for x in res["extra"] if x != vid]
    if request.form.get("add") == "1":
        tags.add_named(t, v)
        res["named"].append(vid)
    session["tag_answer"] = res
    return redirect(url_for("main.review_tag", answer=1))


@bp.post("/review/tag/skip")
def review_tag_skip():
    tags.skip(today())
    return redirect(url_for("main.review", start=1))


@bp.post("/review/<vid>/check")
def review_check(vid: str):
    """Step 1: grade the reference, then go on to step 2."""
    v = db.session.get(Verse, vid) or abort(404)
    s = _sitting()
    answer = (request.form.get("answer") or "").strip()
    gave_up = request.form.get("gave_up") == "1"
    if gave_up or not v.ref:
        grade, reading = "wrong", None
    else:
        grade, reading = refs.grade(answer, v.ref)
    s["ref"] = {"vid": v.id, "grade": grade, "gave_up": gave_up, "answer": answer,
                "said": reading.display if reading else answer,
                "chose": request.form.get("style") == "choice"}
    _save_sitting(s)
    return redirect(url_for("main.review"))


@bp.post("/review/<vid>/grade")
def review_grade(vid: str):
    v = db.session.get(Verse, vid) or abort(404)
    result = request.form.get("result")
    mode = request.form.get("mode")
    if result not in ("got", "shaky", "missed") or mode not in svc.QUIZ_MODES:
        abort(400)
    if v.sched() is None:
        return redirect(url_for("main.review"))
    s = _sitting()
    # The page says which kind of quiz it was. If another one has started since
    # (an old page, the back button), don't record this under the wrong rules.
    carry = request.form.get("carry") == "1"
    if carry != bool(s.get("carry")):
        flash("That quiz had already ended, so that answer wasn't saved.", "error")
        return redirect(url_for("main.index"))
    answer = request.form.get("answer") or None
    ref_grade = None
    if mode == "both":
        ref = _ref_result(s, v) or {"grade": "exact", "answer": None}
        result = clues.combine(ref["grade"], result)
        answer = ref.get("answer") or None
        ref_grade = ref["grade"] if _ref_result(s, v) else None
        s.pop("ref", None)
    if not carry:       # practicing the verses you carry is never recorded
        svc.record_review(v, result, mode, today(), answer=answer, ref_grade=ref_grade,
                          random=bool(s.get("random")))
    s["done"] += 1
    s["results"][result] += 1
    s["skipped"] = [x for x in s["skipped"] if x != v.id]
    s["seen"].append(v.id)
    _save_sitting(s)
    return redirect(url_for("main.review"))


@bp.post("/practice")
def practice():
    """Start a practice sitting for one verse (verse=<id>), a stage (stage=<name>),
    random verses you know that aren't due today (random=1), or the verses you're
    carrying today (carry=1), which never counts for or against a verse."""
    if request.form.get("carry"):
        import random as _random
        ids = svc.carry_practice_ids(today())
        if not ids:
            flash("No verses to carry yet. Start one from your Backlog.", "error")
            return redirect(url_for("main.index"))
        clue_day = today() + timedelta(days=_random.randint(400, 4000))
        session["sitting"] = _new_sitting(ids) | {"carry": True, "clue_day": clue_day.isoformat()}
        session.modified = True
        return redirect(url_for("main.review"))
    if request.form.get("random"):
        ids = svc.random_practice_ids(today())
        if not ids:
            flash("Every verse you know is due today. Random practice is for the rest.", "error")
            return redirect(url_for("main.index"))
        session["sitting"] = _new_sitting(ids) | {"random": True}
        session.modified = True
        return redirect(url_for("main.review"))
    if request.form.get("verse"):
        v = db.session.get(Verse, request.form["verse"]) or abort(404)
        ids = [v.id] if v.sched() is not None else []
    else:
        stage = request.form.get("stage")
        if stage not in schedule.ACTIVE_STAGES:
            abort(400)
        ids = [i.verse.id for i in svc.stage_view(stage, today())]
    if not ids:
        flash("Nothing to practice there yet.", "error")
        return redirect(request.referrer or url_for("main.index"))
    session["sitting"] = _new_sitting(ids)
    session.modified = True
    return redirect(url_for("main.review"))


@bp.post("/verse/<vid>/move")
def verse_move(vid: str):
    v = db.session.get(Verse, vid) or abort(404)
    stage = request.form.get("stage")
    if stage not in schedule.STAGES:
        abort(400)
    done = _int("done", 0, 0, 200)
    svc.move_verse(v, stage, today(), done=done)
    where = svc.STAGE_TITLES[stage]
    flash(f"Moved {v.display_ref} to {where}." if stage == "backlog" else
          f"{v.display_ref} is now in {where}; next review {v.due_date.strftime('%a, %b %-d')}.")
    return redirect(url_for("main.verse", vid=v.id))


@bp.post("/review/<vid>/skip")
def review_skip(vid: str):
    s = _sitting()
    if (s.get("ref") or {}).get("vid") == vid:
        s.pop("ref", None)
    if vid not in s["skipped"]:
        s["skipped"].append(vid)
    _save_sitting(s)
    return redirect(url_for("main.review"))


# ---------------- installable app + notifications ----------------

ICON_VERSION = "2"  # bump when the icon changes so phones fetch the new one


@bp.get("/manifest.webmanifest")
def manifest():
    data = {
        "name": "Featherstone", "short_name": "Featherstone", "start_url": "/",
        "scope": "/", "display": "standalone",
        "background_color": "#F7F7F5", "theme_color": "#F7F7F5",
        "icons": [
            {"src": url_for("static", filename="icons/icon-192.png", v=ICON_VERSION), "sizes": "192x192", "type": "image/png"},
            {"src": url_for("static", filename="icons/icon-512.png", v=ICON_VERSION), "sizes": "512x512", "type": "image/png"},
            {"src": url_for("static", filename="icons/icon-512.png", v=ICON_VERSION), "sizes": "512x512", "type": "image/png",
             "purpose": "maskable"},
        ],
    }
    return current_app.response_class(json.dumps(data), mimetype="application/manifest+json")


@bp.route("/widget", methods=["GET", "POST"])
def widget_setup():
    """Choose what the Home Screen widget shows, and how to add it: the script
    to copy already has this app's own address in it."""
    if request.method == "POST":
        svc.save_widget_options(request.form.get("show", ""), request.form.get("verses", ""))
        if request.form.get("quiet"):
            return widget()
        flash("Widget updated. Your iPhone shows it the next time it refreshes.")
        return redirect(url_for("main.widget_setup"))
    with current_app.open_resource("static/widget/featherstone.js", "r") as f:
        script = re.sub(r'const ADDRESS = ".*?";',
                        lambda _: f"const ADDRESS = {json.dumps('https://' + request.host)};", f.read())
    return render_template("widget.html", tab="settings", script=script, opts=svc.widget_options(),
                           shows=svc.WIDGET_SHOW, verses=svc.WIDGET_VERSES,
                           now=svc.widget_verse(datetime.now(), today()))


@bp.get("/widget.json")
def widget():
    """What the phone widget shows (static/widget/featherstone.js)."""
    data = svc.widget_verse(datetime.now(), today(), request.args.get("show", "").strip().lower())
    # "letters" and "text" are the names the first version of the script reads.
    resp = current_app.json.response({**data, "letters": data["body"], "text": data["body"]})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.get("/sw.js")
def service_worker():
    # Served from the root so it controls the whole app.
    resp = current_app.send_static_file("js/sw.js")
    resp.headers["Content-Type"] = "text/javascript"
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@bp.post("/push/subscribe")
def push_subscribe():
    data = request.get_json(silent=True) or {}
    keys = data.get("keys") or {}
    endpoint, p256dh, auth = data.get("endpoint"), keys.get("p256dh"), keys.get("auth")
    if not (endpoint and p256dh and auth) or not endpoint.startswith("https://"):
        abort(400)
    sub = PushSubscription.query.filter_by(endpoint=endpoint).first()
    if sub is None:
        sub = PushSubscription(endpoint=endpoint, p256dh=p256dh, auth=auth)
        db.session.add(sub)
    sub.p256dh, sub.auth = p256dh, auth
    sub.label = (data.get("label") or "")[:120] or None
    db.session.commit()
    current_app.logger.warning("push subscription saved for %s", sub.label or "device")
    return {"ok": True}


@bp.post("/push/unsubscribe")
def push_unsubscribe():
    data = request.get_json(silent=True) or {}
    sub = PushSubscription.query.filter_by(endpoint=data.get("endpoint")).first()
    if sub:
        db.session.delete(sub)
        db.session.commit()
    return {"ok": True}


@bp.post("/push/test")
def push_test():
    if not automation.vapid_ready():
        return {"ok": False, "error": "Notifications aren't set up on the server yet."}, 503
    if PushSubscription.query.count() == 0:
        return {"ok": False, "error": "no devices are signed up on the server"}
    errors: list[str] = []
    sent, failed = automation.send_push({"title": "Featherstone",
                                         "body": "Test notification — you're all set.", "url": "/"}, errors)
    return {"ok": sent > 0, "sent": sent, "failed": failed, "error": "; ".join(errors) or None}


@bp.post("/verse/<vid>/pending")
def verse_pending(vid: str):
    """Accept or dismiss text the daily check found changed at the source."""
    v = db.session.get(Verse, vid) or abort(404)
    if v.pending_text and request.form.get("action") == "accept":
        svc.set_text(v, v.pending_text, "nephi.org" if v.text_source in (None, "import") else v.text_source)
        flash("Updated to the source's current text.")
    else:
        flash("Kept your current text.")
    v.pending_text = None
    db.session.commit()
    return redirect(url_for("main.verse", vid=v.id))
