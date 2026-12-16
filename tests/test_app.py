from datetime import date, datetime, timedelta

import pytest

from webapp import create_app
from webapp import services as svc
from webapp import tags
from webapp.models import Review, Verse, db

DAY = date(2026, 11, 21)


@pytest.fixture()
def app(monkeypatch, tmp_path):
    # Never hit the network in tests.
    monkeypatch.setattr(svc.texts, "fetch", lambda ref: (f"Text of {ref}.", "nephi.org"))
    monkeypatch.setattr(svc.ai, "available", lambda *a, **k: False)
    app = create_app({"SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 't.db'}",
                      "TODAY_OVERRIDE": DAY.isoformat(), "TESTING": True,
                      "DATA_DIR": str(tmp_path)})
    with app.app_context():
        yield app


def test_add_normalizes_and_fetches(app):
    res = svc.add_verse("moro 10:4-5")
    assert res.error is None
    v = res.verse
    assert v.reference == "Moroni 10:4-5" and v.stage == "backlog"
    assert v.text == "Text of Moroni 10:4-5." and v.text_sha


def test_add_blocks_overlap(app):
    svc.add_verse("2 Nephi 2:25-26")
    res = svc.add_verse("2 Ne 2:26-27")
    assert res.verse is None and "overlaps" in res.error


def test_add_rejects_garbage(app):
    assert svc.add_verse("faith").error


def test_intake_respects_cadence(app):
    svc.add_verse("Alma 32:21")
    svc.add_verse("Ether 12:27")
    cfg = svc.get_settings()
    cfg["auto_add"]["every_n_days"] = 7
    first = svc.intake(DAY, cfg)
    assert first.reference == "Alma 32:21" and first.stage == "daily" and first.due_date == DAY
    assert svc.intake(DAY + timedelta(days=3), cfg) is None
    assert svc.intake(DAY + timedelta(days=7), cfg).reference == "Ether 12:27"


def test_up_next_jumps_the_backlog(app):
    svc.add_verse("Alma 32:21")
    svc.add_verse("Ether 12:27")
    third = svc.add_verse("Moroni 10:4-5").verse
    assert svc.up_next().reference == "Alma 32:21"
    svc.put_up_next(third)
    db.session.commit()
    assert svc.up_next() == third
    ether = Verse.query.filter_by(reference="Ether 12:27").one()
    svc.put_up_next(ether)                       # the latest pick goes first
    db.session.commit()
    assert svc.up_next() == ether
    assert svc.intake(DAY, svc.get_settings(), force=True) == ether
    assert svc.up_next() == third


def test_up_next_page(app):
    cfg = svc.get_settings()
    cfg["auto_add"]["every_n_days"] = 0          # keep page loads from starting verses
    svc.save_settings(cfg)
    svc.add_verse("Alma 32:21")
    v = svc.add_verse("Ether 12:27").verse
    client = app.test_client()
    assert client.post(f"/verse/{v.id}/up-next").status_code == 302
    assert svc.up_next() == v
    assert "In Backlog · up next" in client.get(f"/verse/{v.id}").get_data(as_text=True)
    rows = client.get("/stage/backlog").get_data(as_text=True)
    assert rows.index("Up next") < rows.index("Alma 32:21")
    svc.start_verse(v, DAY)
    db.session.commit()
    assert client.post(f"/verse/{v.id}/up-next").status_code == 400


def test_verse_page_steps_through_stage(app):
    cfg = svc.get_settings()
    cfg["auto_add"]["every_n_days"] = 0
    svc.save_settings(cfg)
    a = svc.add_verse("Alma 32:21").verse
    b = svc.add_verse("Ether 12:27").verse
    c = svc.add_verse("Moroni 10:4").verse
    db.session.commit()
    order = [it.verse.id for it in svc.stage_view("backlog", DAY)]
    client = app.test_client()
    mid = client.get(f"/verse/{order[1]}").get_data(as_text=True)
    assert "2 of 3" in mid
    assert f'href="/verse/{order[0]}" data-swipe-prev' in mid
    assert f'href="/verse/{order[2]}" data-swipe-next' in mid
    first = client.get(f"/verse/{order[0]}").get_data(as_text=True)
    assert "1 of 3" in first and "\" data-swipe-prev" not in first
    svc.start_verse(a, DAY)
    db.session.commit()
    alone = client.get(f"/verse/{a.id}").get_data(as_text=True)
    assert "\" data-swipe-next" not in alone and "verse-nav\"" not in alone


def test_intake_off_when_zero(app):
    svc.add_verse("Alma 32:21")
    cfg = svc.get_settings()
    cfg["auto_add"]["every_n_days"] = 0
    assert svc.intake(DAY, cfg) is None
    assert svc.intake(DAY, cfg, force=True).stage == "daily"


def test_review_counts_and_misses(app):
    v = svc.add_verse("Alma 32:21").verse
    svc.start_verse(v, DAY)
    db.session.commit()

    svc.record_review(v, "got", "ref_to_text", DAY)
    assert (v.done, v.extra, v.due_date, v.retry_date) == (1, 0, DAY + timedelta(days=1), None)

    day2 = DAY + timedelta(days=1)
    svc.record_review(v, "missed", "text_to_ref", day2)
    # Still open; hidden for the rest of today. Daily's window is same day only,
    # so tomorrow it's counted missed and tomorrow's review is up.
    assert (v.done, v.extra, v.due_date, v.retry_date) == (1, 0, day2, day2 + timedelta(days=1))
    assert v not in svc.review_queue(day2)
    svc.daily_upkeep(day2 + timedelta(days=1))
    assert (v.done, v.extra, v.due_date, v.retry_date) == (1, 1, day2 + timedelta(days=1), None)
    assert Review.query.filter_by(verse_id=v.id, counted=True).count() == 1


def test_practice_retry_never_counts(app):
    v = svc.add_verse("Alma 32:21").verse
    svc.start_verse(v, DAY)
    v.apply(svc.schedule.Schedule("weekly", 1, 0, DAY + timedelta(days=5), DAY.weekday(), DAY.day))
    v.retry_date = DAY
    db.session.commit()
    svc.record_review(v, "got", "ref_to_text", DAY)
    assert v.done == 1 and v.retry_date is None
    assert Review.query.filter_by(verse_id=v.id).one().practice is True


def test_upkeep_runs_once_per_day(app):
    v = svc.add_verse("Alma 32:21").verse
    svc.start_verse(v, DAY)
    db.session.commit()
    later = DAY + timedelta(days=3)
    svc.daily_upkeep(later)
    svc.daily_upkeep(later)
    assert Review.query.filter_by(result="skipped").count() == 3
    assert v.extra == 3 and v.due_date == later and v.sched().required(svc.get_settings()) == 7


def test_pages_render(app):
    v = svc.add_verse("Alma 32:21").verse
    client = app.test_client()
    for path in ["/", "/stage/daily", "/stage/backlog", "/add", "/settings", f"/verse/{v.id}"]:
        assert client.get(path).status_code == 200, path
    assert client.get("/stage/nope").status_code == 404


# ---------- quiz ----------

def _start(app, ref="Alma 32:21"):
    v = svc.add_verse(ref).verse
    svc.start_verse(v, DAY)
    db.session.commit()
    return v


def test_review_is_two_steps_graded_as_one(app):
    v = _start(app)
    c = app.test_client()
    page = c.get("/review?start=1").get_data(as_text=True)
    assert "Which verse is this?" in page
    c.post(f"/review/{v.id}/check", data={"answer": "alma 32:21"})
    page = c.get("/review").get_data(as_text=True)
    assert "Now say the whole verse" in page and "Correct" in page and "Alma 32:21" in page
    r = c.post(f"/review/{v.id}/grade", data={"result": "got", "mode": "both"})
    assert r.status_code == 302 and v.done == 1
    assert v.reviews[0].mode == "both" and v.reviews[0].result == "got"
    done = c.get("/review").get_data(as_text=True)
    assert "All done for today" in done and "1 verse reviewed" in done


def test_wrong_reference_makes_a_good_recitation_shaky(app):
    v = _start(app)
    c = app.test_client()
    c.get("/review?start=1")
    c.post(f"/review/{v.id}/check", data={"answer": "Alma 32:22"})
    page = c.get("/review").get_data(as_text=True)
    assert "Right chapter" in page and "counts as Shaky" in page
    c.post(f"/review/{v.id}/grade", data={"result": "got", "mode": "both"})
    assert v.reviews[0].result == "shaky" and v.done == 1


def test_gave_up_shows_reference_then_recite(app):
    v = _start(app)
    c = app.test_client()
    c.get("/review?start=1")
    c.post(f"/review/{v.id}/check", data={"answer": "", "gave_up": "1"})
    page = c.get("/review").get_data(as_text=True)
    assert "Here it is" in page and "Now say the whole verse" in page
    c.post(f"/review/{v.id}/grade", data={"result": "missed", "mode": "both"})
    assert v.reviews[0].result == "missed" and v.done == 0


def test_clue_avoids_filler():
    from scripture import clues
    alma32 = ("And now as I said concerning faith--faith is not to have a perfect knowledge of things; "
              "therefore if ye have faith ye hope for things which are not seen, which are true. "
              "And now, behold, I say unto you, and I would that ye should remember, that God is "
              "merciful unto all who believe on his name; therefore he desireth, in the first place, "
              "that ye should believe, yea, even on his word.")
    others = ["And now, behold, I say unto you, my brethren, that these things are true.",
              "Behold, I say unto you that ye should remember."]
    df = clues.doc_freq(others)
    assert clues.distinctiveness("which are true. And now, behold, I say unto you", df) < 1
    for seed in range(40):
        ph = clues.phrase(alma32, seed, df)
        assert "which are true. And now, behold, I say unto you" not in ph
        assert clues.distinctiveness(ph, df) >= clues.FAIR_SCORE


def test_clue_shrinks_through_daily():
    from scripture import clues
    text = ("Therefore God gave unto them commandments, after having made known unto them the plan "
            "of redemption, that they should not do evil, the penalty thereof being a second death; "
            "for on such the plan of redemption could have no power.")
    assert [clues.clue_kind("daily", p, 1) for p in range(7)] == ["sentence"] * 5 + ["phrase"] * 2
    for seed in range(20):
        ph = clues.phrase(text, seed)
        assert 10 <= len(ph.split()) <= 16 and ph in text
        se = clues.sentence(text, seed)
        assert se in text and 7 <= len(se.split()) < len(text.split())
    assert {clues.phrase(text, s) for s in range(20)} != {clues.phrase(text, 0)}   # varies by day
    assert clues.support_kind("daily", 0, 1) == "letters" and clues.support_kind("mastered", 3, 1) == "none"
    # past Daily, nothing shows until you ask
    for st in ("weekly", "monthly", "mastered"):
        assert {clues.support_kind(st, p, s) for p in range(5) for s in range(50)} == {"none"}
    assert "none" not in {clues.support_kind("daily", 2, s) for s in range(50)}
    late = [clues.support_kind("daily", 5, s) for s in range(1000)]
    assert 520 < late.count("none") < 680 and {"letters", "blanks"} < set(late)
    assert clues.combine("exact", "got") == "got" and clues.combine("wrong", "got") == "shaky"
    assert clues.display(text, "Therefore God gave unto them commandments") == "Therefore God gave unto them commandments…"
    assert clues.display("men are, that they might have joy.", "that they might have joy.") == "…that they might have joy."
    assert clues.combine("exact", "missed") == "missed" and clues.combine("overlap", "shaky") == "shaky"


def test_daily_multiple_choice_ends_after_day_five(app):
    v = _start(app)
    v.done = 4
    assert svc.choices_allowed(v)
    v.done = 5
    assert not svc.choices_allowed(v)


def test_needs_work_and_also_carry(app):
    a, b = _start(app, "Alma 32:21"), _start(app, "Ether 12:27")
    svc.record_review(b, "shaky", "both", DAY)
    svc.record_review(b, "shaky", "both", DAY + timedelta(days=1))
    db.session.commit()
    assert svc.needs_work(b) and not svc.needs_work(a)
    [carry] = svc.also_carry(a, DAY)
    assert carry.verse == b and carry.shaky == 2 and carry.reason == "needs_work"
    app.config["TODAY_OVERRIDE"] = (DAY + timedelta(days=2)).isoformat()
    svc.pin_memorize(a, DAY)
    db.session.commit()
    c = app.test_client()
    page = c.get("/").get_data(as_text=True)
    assert "Also carry" in page and "needs work" in page
    card = c.get(f"/memorize/{b.id}").get_data(as_text=True)
    assert "Make this my verse of the day" in card and ">Practice<" in card


def test_skip_moves_verse_to_end(app):
    a = _start(app, "Alma 32:21")
    b = _start(app, "Ether 12:27")
    c = app.test_client()
    first = c.get("/review?start=1").get_data(as_text=True)
    first_id, second_id = (a.id, b.id) if "Alma 32:21" in first else (b.id, a.id)
    c.post(f"/review/{first_id}/skip")
    nxt = c.get("/review").get_data(as_text=True)
    assert db.session.get(Verse, second_id).display_ref in nxt


def test_grade_rejects_bad_input(app):
    v = _start(app)
    c = app.test_client()
    assert c.post(f"/review/{v.id}/grade", data={"result": "maybe", "mode": "ref_to_text"}).status_code == 400


def test_multiple_choice_flow(app):
    v = _start(app, "Doctrine and Covenants 121:34-36")
    svc.add_verse("Doctrine and Covenants 93:1")
    svc.kv_set("last_upkeep", DAY.isoformat())  # today's upkeep already ran
    db.session.commit()
    c = app.test_client()
    page = c.get("/review?start=1&answer=choice").get_data(as_text=True)
    assert "Choose the reference" in page and "Doctrine and Covenants 93:1" in page
    c.post(f"/review/{v.id}/check", data={"answer": "Doctrine and Covenants 121:34-36", "style": "choice"})
    assert "Correct" in c.get("/review").get_data(as_text=True)
    c.post(f"/review/{v.id}/check", data={"answer": "Doctrine and Covenants 93:1", "style": "choice"})
    wrong = c.get("/review").get_data(as_text=True)
    assert "Not quite" in wrong and "you chose" in wrong


def test_answer_style_setting(app):
    v = _start(app)
    cfg = svc.get_settings()
    cfg["quiz"]["answer_style"] = "type"
    assert svc.answer_style(v, DAY, cfg) == "type"
    cfg["quiz"]["answer_style"] = "choice"
    assert svc.answer_style(v, DAY, cfg) == "choice"


# ---------- moving and practice ----------

def test_move_forward_and_back_to_backlog(app):
    v = _start(app)  # Daily, started Saturday Nov 21
    svc.add_verse("Ether 12:27")
    svc.move_verse(v, "monthly", DAY + timedelta(days=4), done=3)
    assert (v.stage, v.done, v.extra) == ("monthly", 3, 0)
    assert v.due_date == date(2026, 12, 21)  # keeps its 21st
    svc.move_verse(v, "backlog", DAY)
    assert v.stage == "backlog" and v.due_date is None
    first = svc.stage_view("backlog", DAY)[0].verse
    assert first.id == v.id  # front of the line
    moved = Review.query.filter_by(verse_id=v.id, result="moved").all()
    assert [r.stage for r in moved] == ["monthly", "backlog"]
    page = app.test_client().get(f"/verse/{v.id}").get_data(as_text=True)
    assert "Moved by hand from Monthly" in page


def test_practice_one_verse_never_counts(app):
    v = _start(app)
    svc.record_review(v, "got", "ref_to_text", DAY)  # due tomorrow now
    c = app.test_client()
    c.post("/practice", data={"verse": v.id})
    page = c.get("/review").get_data(as_text=True)
    assert "Practice · doesn" in page
    mode = "text_to_ref"  # second review of this verse
    c.post(f"/review/{v.id}/grade", data={"result": "got", "mode": mode})
    assert v.done == 1 and v.due_date == DAY + timedelta(days=1)
    assert "Practice finished" in c.get("/review").get_data(as_text=True)


def test_practice_stage_runs_each_verse_once(app):
    a = _start(app, "Alma 32:21")
    b = _start(app, "Ether 12:27")
    svc.kv_set("last_upkeep", DAY.isoformat())
    db.session.commit()
    c = app.test_client()
    c.post("/practice", data={"stage": "daily"})
    seen = []
    for _ in range(3):
        page = c.get("/review").get_data(as_text=True)
        if "Practice finished" in page:
            break
        v = a if "Alma 32:21" in page else b
        seen.append(v.id)
        c.post(f"/review/{v.id}/grade", data={"result": "got", "mode": "ref_to_text"})
    assert sorted(seen) == sorted([a.id, b.id])
    # Both were due today, so these counted.
    assert a.done == 1 and b.done == 1


# ---------- late reviews (grace window) ----------

def _weekly(app, due):
    v = _start(app)
    v.apply(svc.schedule.Schedule("weekly", 1, 0, due, due.weekday(), 21))
    db.session.commit()
    return v


def test_weekly_late_review_counts_within_three_days(app):
    sat = date(2026, 11, 28)
    v = _weekly(app, sat)
    tue = sat + timedelta(days=3)
    svc.daily_upkeep(tue)
    assert v in svc.review_queue(tue) and svc.today_view(tue)["n_overdue"] == 1
    svc.record_review(v, "got", "text_to_ref", tue)
    assert (v.done, v.extra, v.due_date) == (2, 0, date(2026, 12, 5))  # dates stay put


def test_weekly_miss_retries_next_day_then_counts(app):
    sat = date(2026, 11, 28)
    v = _weekly(app, sat)
    svc.record_review(v, "missed", "text_to_ref", sat)
    assert v not in svc.review_queue(sat)
    svc.record_review(v, "got", "text_to_ref", sat)        # same day again: practice only
    assert v.done == 1
    sun = sat + timedelta(days=1)
    assert v in svc.review_queue(sun)
    svc.record_review(v, "got", "text_to_ref", sun)
    assert (v.done, v.extra, v.due_date) == (2, 0, date(2026, 12, 5))


def test_weekly_review_lost_after_window(app):
    sat = date(2026, 11, 28)
    v = _weekly(app, sat)
    svc.record_review(v, "missed", "text_to_ref", sat)
    svc.daily_upkeep(sat + timedelta(days=4))
    assert (v.done, v.extra, v.due_date, v.retry_date) == (1, 1, date(2026, 12, 5), None)
    assert svc.is_practice(v, sat + timedelta(days=4))


def test_grace_days_setting(app):
    c = app.test_client()
    page = c.get("/settings").get_data(as_text=True)
    assert 'name="grace_weekly"' in page and 'name="grace_monthly"' in page
    form = {"grace_weekly": "5", "grace_monthly": "99", "grace_mastered": "10"}
    c.post("/settings", data=form)
    g = svc.get_settings()["grace_days"]
    assert (g["weekly"], g["monthly"], g["mastered"]) == (5, 13, 10)


# ---------- AI suggestions ----------

def _fake_ai(monkeypatch, answers):
    """AI stub that returns `answers` in order and records what it was told to avoid."""
    calls = []
    it = iter(answers)
    def suggest(topic, exclusions, api_key=None):
        calls.append(list(exclusions))
        return next(it, None)
    monkeypatch.setattr(svc.ai, "suggest", suggest)
    monkeypatch.setattr(svc.ai, "available", lambda *a, **k: True)
    return calls


def _post(c, **data):
    return c.post("/add", data=data, follow_redirects=True).get_data(as_text=True)


def test_skip_never_repeats(app, monkeypatch):
    # The AI keeps answering Alma 32:21 first; the second time it must be passed over.
    monkeypatch.setattr(svc.texts, "fetch", lambda ref: (f"Text of {ref}.", "nephi.org"))
    calls = _fake_ai(monkeypatch, ["Alma 32:21", "Alma 32:21", "Ether 12:27"])
    c = app.test_client()
    first = _post(c, action="suggest", topic="faith")
    assert "Alma 32:21" in first and "Text of Alma 32:21." in first
    second = _post(c, action="skip")
    assert "Ether 12:27" in second
    assert "Alma 32:21" in calls[1]            # told to avoid the earlier suggestion
    assert ">faith</textarea>" in second       # theme kept


def test_suggestion_skips_verses_already_in_program(app, monkeypatch):
    svc.add_verse("Alma 32:21")
    _fake_ai(monkeypatch, ["Alma 32:21-22", "Moroni 10:4"])
    page = _post(app.test_client(), action="suggest", topic="faith")
    assert "Moroni 10:4" in page and "overlaps" not in page


def test_suggestion_gives_up_gracefully(app, monkeypatch):
    _fake_ai(monkeypatch, ["Alma 32:21", "Alma 32:21", "Alma 32:21", "Alma 32:21", "Alma 32:21"])
    c = app.test_client()
    _post(c, action="suggest", topic="faith")
    assert "find a new verse" in _post(c, action="skip")


def test_add_keeps_going_with_next_suggestion(app, monkeypatch):
    _fake_ai(monkeypatch, ["Alma 32:21", "Ether 12:27", "Moroni 10:4"])
    c = app.test_client()
    _post(c, action="suggest", topic="faith")
    page = _post(c, action="add", reference="Alma 32:21", origin="ai")
    assert "Ether 12:27" in page and "Added just now" in page   # next one is up
    page = _post(c, action="today", reference="Ether 12:27", origin="ai")
    assert "Moroni 10:4" in page and "Daily, starting today" in page
    a = Verse.query.filter_by(reference="Alma 32:21").one()
    e = Verse.query.filter_by(reference="Ether 12:27").one()
    assert (a.stage, a.origin, e.stage, e.due_date) == ("backlog", "ai", "daily", DAY)


def test_typed_reference_stays_on_add_page(app):
    c = app.test_client()
    page = _post(c, action="add", reference="moro 10 4")
    assert "Moroni 10:4" in page and "Added just now" in page
    page = _post(c, action="add", reference="Moroni 10:4-5")
    assert "overlaps" in page and 'value="Moroni 10:4-5"' in page   # error keeps the text
    vid = Verse.query.one().id
    c.post(f"/verse/{vid}/delete", data={"next": "add"})
    assert Verse.query.count() == 0


# ---------- Daily limit, quiz difficulty, struggling, delete ----------

def test_intake_waits_while_daily_is_full(app):
    cfg = svc.get_settings()
    cfg["auto_add"].update(every_n_days=7, daily_limit=2)
    for ref in ("Alma 32:21", "Ether 12:27"):
        svc.start_verse(svc.add_verse(ref).verse, DAY)
    svc.add_verse("Moroni 10:4")
    db.session.commit()
    assert svc.intake(DAY, cfg) is None              # Daily full
    assert svc.intake(DAY, cfg, force=True) is not None  # by hand still works
    cfg["auto_add"]["daily_limit"] = 0               # no limit
    svc.add_verse("Mosiah 2:17")
    assert svc.intake(DAY + timedelta(days=7), cfg) is not None


def test_multiple_choice_gets_rarer_and_never_in_mastered(app):
    cfg = svc.get_settings()
    cfg["quiz"]["answer_style"] = "mix"
    v = _start(app)
    days = [DAY + timedelta(days=i) for i in range(400)]
    share = {}
    for st in ("daily", "weekly", "monthly", "mastered"):
        v.stage = st
        share[st] = sum(svc.answer_style(v, d, cfg) == "choice" for d in days) / len(days)
    assert 0.4 < share["daily"] < 0.6
    assert 0.15 < share["weekly"] < 0.35
    assert 0.03 < share["monthly"] < 0.18
    assert share["mastered"] == 0
    cfg["quiz"]["answer_style"] = "choice"
    assert svc.answer_style(v, DAY, cfg) == "type"   # even when set to always choose


def test_mastered_quiz_has_no_choices_link(app):
    v = _start(app)
    svc.move_verse(v, "mastered", DAY)
    v.due_date = DAY
    db.session.commit()
    c = app.test_client()
    for _ in range(4):  # whichever direction it picks, the choice view never appears
        page = c.get("/review?start=1&answer=choice").get_data(as_text=True)
        assert "Show choices instead" not in page and 'name="style" value="choice"' not in page


def _miss(v, n, result="missed"):
    from datetime import datetime
    for _ in range(n):
        db.session.add(Review(verse_id=v.id, stage=v.stage, mode="text_to_ref", result=result,
                              reviewed_at=datetime.now()))
    db.session.commit()
    db.session.expire(v, ["reviews"])


def test_struggling_after_three_misses_until_moved(app):
    v = _start(app)
    svc.move_verse(v, "weekly", DAY)
    _miss(v, 2)
    assert not svc.struggling(v)
    _miss(v, 1)
    assert svc.struggling(v)
    page = app.test_client().get(f"/verse/{v.id}").get_data(as_text=True)
    assert "Move back to Daily" in page
    svc.move_verse(v, "daily", DAY)
    assert not svc.struggling(v)


def test_delete_verse_from_any_stage(app):
    v = _start(app)
    _miss(v, 2)
    vid = v.id
    r = app.test_client().post(f"/verse/{vid}/delete")
    assert r.status_code == 302
    assert db.session.get(Verse, vid) is None
    assert Review.query.filter_by(verse_id=vid).count() == 0


def test_dots_in_date_order_and_only_missed_yesterday_is_urgent(app):
    a, b = _start(app, "Alma 32:21"), _start(app, "Ether 12:27")
    svc.record_review(a, "got", "ref_to_text", DAY)      # day 1: both good
    svc.record_review(b, "got", "ref_to_text", DAY)
    svc.daily_upkeep(DAY + timedelta(days=2))             # day 2: both missed
    day = DAY + timedelta(days=2)
    svc.record_review(a, "got", "ref_to_text", day)       # day 3: only Alma reviewed
    db.session.commit()
    # Next day: Alma has an old miss but was reviewed yesterday; Ether missed yesterday.
    nxt = day + timedelta(days=1)
    svc.daily_upkeep(nxt)
    view = svc.today_view(nxt)
    items = {i.verse.id: i for i in view["due_by_stage"]["daily"]}
    assert items[a.id].dots[:3] == ["d-done", "d-miss", "d-done"]
    assert not items[a.id].urgent
    assert items[b.id].dots[:3] == ["d-done", "d-miss", "d-miss"]
    assert items[b.id].urgent
    assert view["due_by_stage"]["daily"][0].verse.id == b.id
    app.config["TODAY_OVERRIDE"] = nxt.isoformat()
    page = app.test_client().get("/").get_data(as_text=True)
    assert page.count('class="row urgent"') == 1 and "d-miss" in page


def test_dots_fill_in_reviews_from_before_history(app):
    v = _start(app)
    v.done, v.extra = 2, 1      # counts carried over, no review rows
    db.session.commit()
    it = svc.today_view(DAY)["due_by_stage"]["daily"][0]
    assert it.dots[:3] == ["d-done", "d-done", "d-miss"] and not it.urgent


def test_late_weekly_is_urgent_only_on_last_day(app):
    sat = date(2026, 11, 28)
    v = _weekly(app, sat)
    assert not svc.today_view(sat + timedelta(days=2))["overdue"][0].urgent
    assert svc.today_view(sat + timedelta(days=3))["overdue"][0].urgent


def test_blank_search_uses_default_theme_and_descriptions_reach_ai(app, monkeypatch):
    told = []
    monkeypatch.setattr(svc.ai, "available", lambda *a, **k: True)
    monkeypatch.setattr(svc.ai, "suggest", lambda topic, ex, api_key=None: told.append(topic) or "Moroni 10:4")
    c = app.test_client()
    _post(c, action="suggest", topic="  ")
    assert told[-1] == svc.get_settings()["auto_add"]["topic_default"]
    desc = "A verse about how missionary work can cover a multitude of sins"
    _post(c, action="suggest", topic=desc)
    assert told[-1] == desc


def test_ai_prompt_treats_topic_as_description(monkeypatch):
    from scripture import ai
    seen = {}
    monkeypatch.setattr(ai, "_chat", lambda prompt, key=None: seen.setdefault("p", prompt) and "Alma 5:14")
    ai.suggest("missionary work covering sins", [], api_key="x")
    assert "description" in seen["p"] and "missionary work covering sins" in seen["p"]


def test_pages_have_balanced_divs(app):
    from html.parser import HTMLParser
    class P(HTMLParser):
        depth = 0
        def handle_starttag(self, tag, a):
            if tag == "div": self.depth += 1
        def handle_endtag(self, tag):
            if tag == "div":
                self.depth -= 1
                assert self.depth >= 0, "stray </div>"
    v = svc.add_verse("Alma 32:21").verse
    c = app.test_client()
    tags.save_notes(v, "Faith hopes.", 0, 1, ["Faith"])
    for path in ["/", "/add", "/settings", "/stage/daily", f"/verse/{v.id}", f"/verse/{v.id}/remember",
                 "/coverage", f"/tags/{tags.find('faith').id}"]:
        p = P(); p.feed(c.get(path).get_data(as_text=True))
        assert p.depth == 0, path


# ---------- verse of the day ----------

def test_verse_of_the_day_is_newest_daily_until_pinned(app):
    a = _start(app, "Alma 32:21")
    b = svc.add_verse("Ether 12:27").verse
    svc.start_verse(b, DAY + timedelta(days=1))
    db.session.commit()
    assert svc.memorize_verse() == b
    svc.pin_memorize(a, DAY + timedelta(days=1))
    db.session.commit()
    assert svc.memorize_verse() == a
    c = svc.add_verse("Moroni 10:4").verse        # a newer verse starts: back to newest
    svc.start_verse(c, DAY + timedelta(days=2))
    db.session.commit()
    assert svc.memorize_verse() == c


def test_first_letters_keeps_punctuation():
    assert svc.first_letters("And now, my brethren; the Lord’s 2 words.") == "A n, m b; t L 2 w."


def test_memorizing_row_on_today_practice_on_verse_page(app):
    v = _start(app)
    app.config["TODAY_OVERRIDE"] = DAY.isoformat()
    c = app.test_client()
    page = c.get("/").get_data(as_text=True)
    assert "Memorizing" in page and "Tap to practice" in page and 'data-view' not in page
    card = c.get("/memorize").get_data(as_text=True)
    assert "memorize-page" in card and "Alma 32:21" in card and 'data-view="letters"' in card
    assert '<span class="w">Text</span> <span class="w">of</span>' in card and "Next phrase" in card
    assert 'class="tabbar"' not in card
    vp = c.get(f"/verse/{v.id}").get_data(as_text=True)
    assert 'data-view="letters"' in vp and "T o A 32:21." in vp and "Show the verse" in vp
    other = _start(app, "Ether 12:27")
    assert "Make this my verse of the day" in c.get(f"/verse/{v.id}").get_data(as_text=True)
    c.post(f"/verse/{v.id}/memorize")
    assert svc.memorize_verse() == v
    assert "this is your verse of the day" in c.get(f"/verse/{v.id}").get_data(as_text=True)


def test_notecard_without_a_verse_goes_back_to_today(app):
    r = app.test_client().get("/memorize")
    assert r.status_code == 302 and r.headers["Location"].endswith("/")


# ---------------- topics, coverage, recall, forecast ----------------

def _no_autoadd():
    cfg = svc.get_settings()
    cfg["auto_add"]["every_n_days"] = 0
    svc.save_settings(cfg)


def _active(ref, _unused=None):
    v = svc.add_verse(ref).verse
    svc.start_verse(v, DAY)
    db.session.commit()
    return v


def test_works():
    from scripture import works
    assert works.work_of("Alma") == "Book of Mormon"
    assert works.work_of("Doctrine and Covenants") == "Doctrine and Covenants"
    assert works.work_of("Moses") == "Pearl of Great Price"
    assert works.work_of("Romans") == "New Testament"


def test_coverage_counts_known_verses(app):
    _no_autoadd()
    a = _active("Alma 32:21")
    _active("Moroni 10:4")
    q = svc.add_verse("Doctrine and Covenants 88:63").verse        # Backlog: not known yet
    tags.save_notes(a, "", None, None, ["Faith"])
    tags.save_notes(q, "", None, None, ["faith"])
    cov = svc.coverage()
    assert cov["total"] == 2
    assert cov["works"]["Book of Mormon"]["n"] == 2
    assert cov["works"]["Doctrine and Covenants"]["n"] == 0
    page = app.test_client().get("/coverage").get_data(as_text=True)
    assert "By tag" in page and 'Faith <span class="tag-n">1</span>' in page


def test_forecast_grows_with_pace(app):
    _no_autoadd()
    _active("Alma 32:21", "")
    cfg = svc.get_settings()
    off = svc.forecast(DAY, cfg, 0)
    assert off["added"] == 0 and off["months"][0] > 0      # the one Daily verse
    every3 = svc.forecast(DAY, cfg, 3)
    every7 = svc.forecast(DAY, cfg, 7)
    assert every3["added"] > every7["added"] > 0
    assert every3["y2"] > every7["y2"] > off["y2"]
    assert 9 <= every3["y2"] <= 15                          # ~ (7+4+24)/3
    assert "data-forecast" in app.test_client().get("/settings").get_data(as_text=True)


def test_random_practice_skips_due_and_feeds_needs_work(app):
    _no_autoadd()
    due = _active("Alma 32:21", "")               # Daily, due today
    later = _active("Ether 12:27", "")
    later.due_date = DAY + timedelta(days=3)      # not due today
    db.session.commit()
    assert svc.random_practice_ids(DAY) == [later.id]
    client = app.test_client()
    r = client.post("/practice", data={"random": "1"})
    assert r.location.endswith("/review")
    page = client.get("/review").get_data(as_text=True)
    assert "Random · Daily" in page
    for _ in range(2):
        client.post(f"/review/{later.id}/check", data={"answer": "Moroni 1:1"})
        client.post(f"/review/{later.id}/grade", data={"result": "missed", "mode": "both"})
        with client.session_transaction() as s:
            s["sitting"]["seen"] = []                 # go round again
    rs = [r for r in later.reviews if r.random]
    assert len(rs) == 2 and all(r.practice and r.ref_grade == "wrong" for r in rs)
    assert later.done == 0                          # didn't count
    assert svc.needs_work(later)                    # but it flags the verse
    assert due.id not in svc.random_practice_ids(DAY)


def test_progress_page(app):
    _no_autoadd()
    v = _active("Alma 32:21", "")
    svc.record_review(v, "got", "both", DAY, answer="Alma 32:21", ref_grade="exact")
    p = svc.progress_report(DAY)
    assert p["known"] == 1 and p["last30"]["got_pct"] == 100 and p["last30"]["ref_pct"] == 100
    page = app.test_client().get("/progress").get_data(as_text=True)
    assert "Which verse is this?" in page and "Verses you know" in page


def test_missed_open_review_is_carried_first(app):
    _no_autoadd()
    cfg = svc.get_settings()
    mem = _active("Alma 32:21", "")
    weak = _active("Ether 12:27", "")
    for i in range(2):
        svc.record_review(weak, "shaky", "both", DAY + timedelta(days=i))
    m = _active("Moroni 10:4", "")
    m.apply(svc.schedule.place("monthly", DAY, DAY.weekday(), DAY.day, cfg))
    db.session.commit()
    assert m.due_date == DAY
    svc.record_review(m, "missed", "both", DAY)          # missed, still open
    assert m.retry_date == DAY + timedelta(days=1)
    carry = svc.also_carry(mem, DAY)
    assert [c.verse for c in carry] == [m, weak]
    assert carry[0].reason == "missed" and carry[0].until == DAY + timedelta(days=7)
    svc.record_review(m, "got", "both", DAY + timedelta(days=1))   # got it the next day
    assert [c.verse for c in svc.also_carry(mem, DAY + timedelta(days=1))] == [weak]


def test_random_practice_picks_five(app):
    _no_autoadd()
    for i, ref in enumerate(["Alma 1:1", "Alma 2:1", "Alma 3:1", "Alma 4:1", "Alma 5:1", "Alma 6:1", "Alma 7:1"]):
        v = _active(ref, "")
        v.due_date = DAY + timedelta(days=3)
    db.session.commit()
    ids = svc.random_practice_ids(DAY)
    assert len(ids) == 5 and len(set(ids)) == 5


# ---------------- summaries, core phrases and tags ----------------


def _place(v, stage, cfg=None):
    cfg = cfg or svc.get_settings()
    v.apply(svc.schedule.place(stage, DAY, DAY.weekday(), DAY.day, cfg))
    db.session.commit()


GRACE = ("Wherefore, my beloved brethren, reconcile yourselves to the will of God; and remember, "
         "that it is only in and through the grace of God that ye are saved.\n\n"
         "Be at peace--and rejoice in his name forever, all ye who hope for his mercy and his coming.")


def _graced(ref="2 Nephi 10:24", stage="weekly"):
    v = _active(ref)
    svc.set_text(v, GRACE, "test")
    _place(v, stage)
    return v


def test_phrase_is_exact_and_survives_punctuation():
    from scripture import phrase
    words = [GRACE[a:b] for a, b in phrase.tokens(GRACE)]
    assert "peace--" in words and "and" in words            # a dash ends a word
    a, b = words.index("it"), words.index("saved.")
    cut = phrase.cut(GRACE, a, b)
    assert cut == "it is only in and through the grace of God that ye are saved."
    assert phrase.find(GRACE, cut) == (a, b)
    assert phrase.find(GRACE.replace("saved.", "saved;"), cut) == (a, b)
    assert phrase.find("Something else entirely.", cut) is None
    assert phrase.find(GRACE, None) is None and phrase.cut(GRACE, 3, 999) is None
    # highlighting never changes the words, even across verses
    for span in (None, (a, b), (b, b + 3), (0, len(words) - 1)):
        assert "\n\n".join("".join(t for t, _ in p) for p in phrase.marked(GRACE, span)) == GRACE


def test_write_notes_on_the_page(app):
    _no_autoadd()
    v, w = _graced(), _active("Alma 32:21")
    c = app.test_client()
    assert "What does" in c.get("/").get_data(as_text=True)
    c.post(f"/verse/{v.id}/remember", data={
        "sha": v.text_sha, "first": "14", "last": "27", "summary": "  Only grace <saves> us. ",
        "tag": ["Saved by grace", " saved  BY grace "], "new_tag": "Mercy"})
    db.session.expire_all()
    assert v.summary == "Only grace <saves> us."
    assert v.core_phrase == "it is only in and through the grace of God that ye are saved."
    assert [t.name for t in v.tags] == ["Mercy", "Saved by grace"] and v.notes_done
    page = c.get(f"/verse/{v.id}").get_data(as_text=True)
    assert "Only grace &lt;saves&gt; us." in page
    assert "<mark>it is only in and through the grace of God that ye are saved.</mark>" in page
    assert 'value="14"' in c.get(f"/verse/{v.id}/remember").get_data(as_text=True)
    # from Today, you go back to Today, which offers the next one
    r = c.post(f"/verse/{w.id}/remember", data={"back": "today", "summary": "Faith hopes.", "tag": "mercy"})
    assert r.location == "/"
    assert "Finish Alma 32:21" in c.get("/").get_data(as_text=True)
    assert len(tags.find("MERCY").verses) == 2
    # a tag nothing uses goes away; the summary can be cleared
    c.post(f"/verse/{v.id}/remember", data={"sha": v.text_sha, "summary": ""})
    db.session.expire_all()
    assert tags.names() == ["Mercy"] and not v.has_notes


def test_stale_page_never_saves_the_wrong_phrase(app):
    _no_autoadd()
    v = _graced()
    tags.save_notes(v, "s", 14, 27, [])
    before = v.core_phrase
    app.test_client().post(f"/verse/{v.id}/remember", data={"sha": "old", "first": "0", "last": "2", "summary": "new"})
    db.session.expire_all()
    assert v.summary == "new" and v.core_phrase == before


def test_clues_use_what_you_wrote(app):
    _no_autoadd()
    cfg = svc.get_settings()
    v = _graced()
    def kinds(stage):
        _place(v, stage)
        if stage == "daily":
            v.done = 3
        return [svc.review_plan(v, DAY + timedelta(days=i), cfg).clue_kind for i in range(60)]
    assert not {"core", "summary"} & set(kinds("weekly"))            # nothing written: as before
    tags.save_notes(v, "Only grace saves us.", 14, 27, [])
    assert set(kinds("daily")) == {"core"}
    wk, mo = kinds("weekly"), kinds("monthly")
    assert set(wk) == set(mo) == {"core", "summary"}
    assert wk.count("core") > wk.count("summary") and mo.count("summary") > mo.count("core")
    assert set(kinds("mastered")) == {"summary"}
    v.done = 0; _place(v, "daily")
    assert svc.review_plan(v, DAY, cfg).clue_kind == "core"
    tags.save_notes(v, "", 14, 27, [])
    assert set(kinds("mastered")) == {"core"}
    # the text changed and the phrase isn't in it: back to a segment, and it's yours to redo
    svc.set_text(v, "Nothing of the kind, only other words that go on for a good while, and then some more.", "test")
    assert not {"core", "summary"} & set(kinds("monthly")) and not v.notes_done


def test_review_never_hands_you_the_verse_first(app):
    _no_autoadd()
    cfg = svc.get_settings()
    v = _start(app, "Alma 32:21")
    svc.set_text(v, "And now as I said concerning faith, faith is not to have a perfect knowledge of things; "
                    "therefore if ye have faith ye hope for things which are not seen, which are true. "
                    "And now, behold, I say unto you, and I would that ye should remember, that God is "
                    "merciful unto all who believe on his name.", "test")
    n = len(v.text.split())
    for notes in (False, True):
        if notes:
            tags.save_notes(v, "", 2, 25, [])
        for done in range(7):
            v.done = done
            for i in range(20):
                plan = svc.review_plan(v, DAY + timedelta(days=i), cfg)
                if notes:      # your core phrase, whole, every time
                    assert (plan.clue_kind, plan.clue) == ("core", v.phrase)
                else:          # nothing picked: a short piece of the verse
                    assert len(plan.clue.split()) <= max(5, min(12, n // 3))
                    assert " ".join(plan.clue.split()) in " ".join(v.text.split())
                assert plan.support in ("letters", "blanks", "none")
    tags.save_notes(v, "My own summary.", 0, n - 1, [])
    v.done = 0; db.session.commit()
    c = app.test_client()
    c.get("/review?start=1")
    c.post(f"/review/{v.id}/check", data={"answer": "Alma 32:21"})
    page = c.get("/review").get_data(as_text=True)
    assert 'data-view="full" hidden>' in page and "data-notes hidden>" in page
    assert 'data-show="full"' in page


def test_grading_shows_how_the_verse_is_doing(app):
    _no_autoadd()
    cfg = svc.get_settings()
    v = _start(app, "Alma 32:21")
    assert svc.standing(v, cfg)["segs"] == ["d-todo d-now"] + ["d-todo"] * 6
    svc.record_review(v, "got", "both", DAY)
    svc.record_review(v, "shaky", "both", DAY + timedelta(days=1))
    svc.daily_upkeep(DAY + timedelta(days=3))                 # day 3 missed
    db.session.refresh(v)
    st = svc.standing(v, cfg)
    assert st["segs"][:4] == ["d-done", "d-shaky", "d-miss", "d-todo d-now"]
    assert st["text"] == "2 of 7 done · 1 shaky · 1 missed" and st["next"] is None
    dots = svc.today_view(DAY + timedelta(days=3))["due_by_stage"]["daily"][0].dots
    assert dots[:3] == ["d-done", "d-done", "d-miss"]         # Today's dots are as before
    v.done = 6; db.session.commit()
    assert svc.standing(v, cfg)["next"] == "weekly"
    _place(v, "mastered")
    assert svc.standing(v, cfg)["next"] is None


def test_last_review_of_a_stage_takes_a_got_it(app):
    _no_autoadd()
    cfg = svc.get_settings()
    v = _start(app, "Alma 32:21")
    for i in range(6):
        svc.record_review(v, "shaky", "both", DAY + timedelta(days=i))      # these still count
    assert (v.stage, v.done) == ("daily", 6)
    svc.record_review(v, "shaky", "both", DAY + timedelta(days=6))          # the last one doesn't
    assert (v.stage, v.done, v.extra) == ("daily", 6, 0)
    assert v.due_date == DAY + timedelta(days=7) and v.retry_date is None
    svc.daily_upkeep(DAY + timedelta(days=7))
    db.session.refresh(v)
    assert v.extra == 0                                                     # it isn't a miss
    st = svc.standing(v, cfg)
    assert st["segs"] == ["d-shaky"] * 6 + ["d-held", "d-todo d-now"] and "7 shaky" in st["text"]
    svc.record_review(v, "missed", "both", DAY + timedelta(days=7))
    assert v.stage == "daily"
    svc.daily_upkeep(DAY + timedelta(days=8))
    db.session.refresh(v)
    svc.record_review(v, "got", "both", DAY + timedelta(days=8))
    assert (v.stage, v.done, v.extra) == ("weekly", 0, 0)
    # the same at the end of Weekly, a week later; a wrong reference makes it Shaky too
    v.done = 3; db.session.commit()
    due = v.due_date
    c = app.test_client()
    app.config["TODAY_OVERRIDE"] = due.isoformat()
    c.get("/review?start=1")
    c.post(f"/review/{v.id}/check", data={"answer": "Alma 5:1"})
    assert "stays in Weekly" in c.get("/review").get_data(as_text=True)
    c.post(f"/review/{v.id}/grade", data={"result": "got", "mode": "both"})
    db.session.expire_all()
    assert (v.stage, v.done, v.due_date) == ("weekly", 3, due + timedelta(days=7))
    # practice never holds or moves anything
    svc.record_review(v, "shaky", "both", due + timedelta(days=1))
    assert (v.stage, v.done, v.due_date) == ("weekly", 3, due + timedelta(days=7))


def test_last_review_before_a_new_stage_says_so(app):
    _no_autoadd()
    v = _start(app, "Alma 32:21")
    v.done = 6; db.session.commit()
    c = app.test_client()
    c.get("/review?start=1")
    c.post(f"/review/{v.id}/check", data={"answer": "Alma 32:21"})
    page = c.get("/review").get_data(as_text=True)
    assert {svc.review_plan(v, DAY + timedelta(days=i), svc.get_settings()).support for i in range(30)} == {"none"}
    assert "Last review before Weekly" in page and 'class="segs"' in page


def test_tag_question_opens_the_review_once(app):
    _no_autoadd()
    a, b, other = _graced(), _graced("Moroni 10:32"), _active("Alma 32:21")
    c = app.test_client()
    assert "/review/tag" not in (c.get("/review?start=1").location or "")      # no tags yet
    for v in (a, b):
        tags.save_notes(v, "Only grace saves us.", None, None, ["Saved by grace"])
    t = tags.find("saved by grace")
    def state():
        db.session.expire_all()
        return [(v.stage, v.done, v.extra, v.due_date, v.retry_date, len(v.reviews)) for v in (a, b, other)]
    before = state()
    assert c.get("/review?start=1").location == "/review/tag"
    page = c.get("/review/tag").get_data(as_text=True)
    assert "Saved by grace" in page and "2 Nephi 10:24" not in page
    assert c.post("/review/tag", data={"tag": t.id, "answer": " "}).location == "/review/tag"   # nothing typed
    r = c.post("/review/tag", data={"tag": t.id, "answer": "2 ne 10:24, Alma 32:21, Mosiah 3:19, huh"})
    page = c.get(r.location).get_data(as_text=True)
    assert "Coming up in today’s review" in page and "Only grace saves us." not in page   # both are due
    assert "Yes" in page and "Alma 32:21" in page and "Does it belong" in page
    assert "Mosiah 3:19, huh aren’t among your verses" in page and "On to my 3 verses" in page
    c.post("/review/tag/add", data={"vid": b.id, "add": "1"})                  # wasn't offered: ignored
    c.post("/review/tag/add", data={"vid": other.id, "add": "1"})
    db.session.expire_all()
    assert t in other.tags and "Does it belong" not in c.get("/review/tag?answer=1").get_data(as_text=True)
    assert state() == before                                                    # never touches a verse
    r = c.get("/review?start=1")
    assert r.status_code == 200 and "Which verse is this?" in r.get_data(as_text=True)
    assert c.get("/review/tag").location == "/review?start=1"                   # one a day
    assert tags.recall(DAY) == {"asked": 1, "answered": 1, "pct": 100}
    assert "Named a verse for 1 of 1" in c.get("/progress").get_data(as_text=True) or not svc.progress_report(DAY)["last30"]["n"]


def test_tag_question_rests_and_missed_comes_back(app):
    _no_autoadd()
    a, d = _graced(), _active("Alma 32:21")
    tags.save_notes(d, "", None, None, ["Only Daily"])
    assert tags.question(DAY) is None                       # needs a verse past Daily
    tags.save_notes(a, "", None, None, ["One", "Two"])
    first = tags.question(DAY)
    tags.record(first, True, DAY)
    tags.record(first, False, DAY)                          # sent twice: the first one stands
    assert tags.question(DAY) is None
    second = tags.question(DAY + timedelta(days=1))
    assert second is not None and second != first
    tags.record(second, False, DAY + timedelta(days=1))
    assert tags.question(DAY + timedelta(days=2)) == second          # missed: next day
    tags.record(second, True, DAY + timedelta(days=2))
    assert tags.question(DAY + timedelta(days=3)) is None            # both rested
    assert tags.question(DAY + timedelta(days=7)) == first
    tags.skip(DAY + timedelta(days=7))
    assert tags.question(DAY + timedelta(days=7)) is None
    assert tags.question(DAY + timedelta(days=8)) == first           # skipping isn't answering


def test_naming_an_untagged_verse_then_tagging_it_counts(app):
    _no_autoadd()
    a, b = _graced(), _graced("Moroni 10:32")
    tags.save_notes(a, "", None, None, ["Grace"])
    t = tags.find("grace"); c = app.test_client()
    c.post("/review/tag", data={"tag": t.id, "answer": "Moroni 10:32"})
    assert tags.recall(DAY)["answered"] == 0
    c.post("/review/tag/add", data={"vid": b.id, "add": "1"})
    assert tags.recall(DAY)["answered"] == 1 and not tags._state()["missed"]
    tags.skip(DAY)
    c.post("/review/tag", data={"tag": t.id, "gave_up": "1"})
    assert tags.recall(DAY)["asked"] == 1


def test_practice_has_no_tag_question(app):
    _no_autoadd()
    a = _graced()
    _active("Alma 32:21")
    tags.save_notes(a, "", None, None, ["Grace"])
    c = app.test_client()
    for data in ({"carry": "1"}, {"stage": "weekly"}, {"verse": a.id}):
        assert c.post("/practice", data=data).location == "/review"


def test_add_existing_verses_from_the_tag_page(app):
    _no_autoadd()
    a, b = _graced(), _graced("Moroni 10:32")
    q = svc.add_verse("Ether 12:27").verse
    tags.save_notes(a, "mine", None, None, ["Grace"])
    tags.save_notes(b, "keep me", None, None, ["Faith"])
    t, c = tags.find("Grace"), app.test_client()
    page = c.get(f"/tags/{t.id}").get_data(as_text=True)
    assert f'value="{b.id}"' in page and f'value="{q.id}"' in page
    assert f'value="{a.id}"' not in page                     # already has it
    before = [(v.stage, v.done, v.due_date, len(v.reviews)) for v in (b, q)]
    c.post(f"/tags/{t.id}/verses", data={"vid": [b.id, q.id, a.id, "nope"]})
    db.session.expire_all()
    assert {v.id for v in t.verses} == {a.id, b.id, q.id} and len(t.verses) == 3
    assert {x.name for x in b.tags} == {"Faith", "Grace"} and b.summary == "keep me"
    assert [(v.stage, v.done, v.due_date, len(v.reviews)) for v in (b, q)] == before
    assert "data-picker>" not in c.get(f"/tags/{t.id}").get_data(as_text=True)   # none left
    assert c.post(f"/tags/{t.id}/verses").status_code == 302                     # nothing ticked
    assert c.post("/tags/999/verses").status_code == 404


def test_rename_merge_and_remove_tag(app):
    _no_autoadd()
    a, b = _graced(), _graced("Moroni 10:32")
    tags.save_notes(a, "mine", None, None, ["Grace", "Faith"])
    tags.save_notes(b, "", None, None, ["Saved by grace"])
    c = app.test_client()
    page = c.get(f"/tags/{tags.find('Grace').id}").get_data(as_text=True)
    assert "2 Nephi 10:24" in page and "mine" in page
    c.post(f"/tags/{tags.find('Grace').id}", data={"name": "saved by GRACE"})
    db.session.expire_all()
    assert tags.names() == ["Faith", "Saved by grace"]
    assert {v.id for v in tags.find("Saved by grace").verses} == {a.id, b.id}
    c.post(f"/tags/{tags.find('Faith').id}", data={"name": "faith"})     # just the capitals
    assert tags.names() == ["faith", "Saved by grace"]
    c.post(f"/tags/{tags.find('faith').id}/delete")
    db.session.expire_all()
    assert tags.names() == ["Saved by grace"] and a.summary == "mine"
    # deleting a verse takes its tags along
    c.post(f"/verse/{b.id}/delete"); c.post(f"/verse/{a.id}/delete")
    assert tags.names() == [] and c.get("/coverage").status_code == 200


def test_old_database_gets_the_new_columns(tmp_path, monkeypatch):
    """A database from before tags, with the old AI tables, opens and keeps its verses."""
    import sqlite3
    path = tmp_path / "old.db"
    cfg = {"SQLALCHEMY_DATABASE_URI": f"sqlite:///{path}", "TODAY_OVERRIDE": DAY.isoformat(),
           "TESTING": True, "DATA_DIR": str(tmp_path)}
    monkeypatch.setattr(svc.texts, "fetch", lambda ref: (f"Text of {ref}.", "nephi.org"))
    with create_app(cfg).app_context():
        vid = svc.add_verse("Alma 32:21").verse.id
        db.session.remove(); db.engine.dispose()
    con = sqlite3.connect(path)
    for sql in ("ALTER TABLE verses DROP COLUMN summary", "ALTER TABLE verses DROP COLUMN core_phrase",
                "DROP TABLE verse_tags", "DROP TABLE tags", "ALTER TABLE verses ADD COLUMN topics TEXT",
                "CREATE TABLE verse_principles (id INTEGER, verse_id VARCHAR(36) REFERENCES verses(id))",
                f"INSERT INTO verse_principles VALUES (1, '{vid}')"):
        con.execute(sql)
    con.commit(); con.close()
    new = create_app(cfg)
    with new.app_context():
        v = db.session.get(Verse, vid)
        assert v.display_ref == "Alma 32:21" and v.summary is None
        tags.save_notes(v, "Faith hopes.", 0, 1, ["Faith"])
        assert new.test_client().post(f"/verse/{vid}/delete").status_code == 302


def test_change_backlog_reference(app, monkeypatch):
    _no_autoadd()
    monkeypatch.setattr(svc.texts, "fetch", lambda ref: (f"text of {ref}", "test"))
    v = svc.add_verse("Alma 32:21").verse
    other = svc.add_verse("Alma 32:27").verse
    tags.save_notes(v, "Faith hopes.", 0, 3, ["Faith"])
    vid, pos = v.id, v.backlog_pos
    client = app.test_client()
    client.post(f"/verse/{vid}/reference", data={"reference": "Alma 32:21-28"})
    v = db.session.get(Verse, vid)
    assert v.display_ref == "Alma 32:21" and "overlaps" in client.get(f"/verse/{vid}").get_data(as_text=True)
    client.post(f"/verse/{vid}/reference", data={"reference": "Alma 32:21-23"})
    v = db.session.get(Verse, vid)
    assert v.id == vid and v.display_ref == "Alma 32:21–23" and v.verse_end == 23 and v.backlog_pos == pos
    assert v.text == "text of Alma 32:21-23"
    assert v.summary == "Faith hopes." and [t.name for t in v.tags] == ["Faith"]   # yours to keep
    assert v.phrase_span is None and "pick its core phrase again" in client.get(f"/verse/{vid}").get_data(as_text=True)
    svc.start_verse(v, DAY); db.session.commit()
    res = svc.change_reference(v, "Alma 32:21")
    assert res.error and "Backlog" in res.error and v.verse_end == 23
    assert other.verse_start == 27


def test_stage_sort_search_and_quiet_delete(app, monkeypatch):
    _no_autoadd()
    monkeypatch.setattr(svc.texts, "fetch", lambda ref: (f"text of {ref}", "test"))
    a = svc.add_verse("Moroni 10:4").verse
    b = svc.add_verse("2 Nephi 2:25").verse
    c = svc.add_verse("Alma 32:21").verse
    client = app.test_client()
    page = client.get("/stage/backlog").get_data(as_text=True)
    assert "data-search-box" in page and "Queue" in page
    assert page.index("Moroni 10:4") < page.index("2 Nephi 2:25")
    page = client.get("/stage/backlog?sort=book").get_data(as_text=True)
    assert page.index("2 Nephi 2:25") < page.index("Alma 32:21") < page.index("Moroni 10:4")
    assert "Up next" in page
    # the verse page's swipe order follows the chosen sort
    vp = client.get(f"/verse/{c.id}").get_data(as_text=True)
    assert "2 of 3" in vp
    r = client.post(f"/verse/{b.id}/delete", data={"quiet": "1"})
    assert r.status_code == 204 and db.session.get(Verse, b.id) is None


def test_carry_practice_never_counts(app):
    _no_autoadd()
    a, b = _active("Alma 32:21", ""), _active("Ether 12:27", "")      # both due today
    svc.record_review(b, "shaky", "both", DAY - timedelta(days=2), random=True)
    svc.record_review(b, "shaky", "both", DAY - timedelta(days=1), random=True)
    b.due_date = DAY
    svc.pin_memorize(a, DAY); db.session.commit()
    assert set(svc.carry_practice_ids(DAY)) == {a.id, b.id}
    client = app.test_client()
    assert "Practice these 2" in client.get("/").get_data(as_text=True)
    def state():
        db.session.expire_all()
        return [(v.stage, v.done, v.extra, v.due_date, v.retry_date, v.hint_salt, len(v.reviews), svc.shaky_count(v))
                for v in (a, b)]
    before, due = state(), svc.today_view(DAY)["n_due"]
    client.post("/practice", data={"carry": "1"})
    with client.session_transaction() as s:
        ids, clue_day = s["sitting"]["set"], s["sitting"]["clue_day"]
    assert clue_day != DAY.isoformat()                    # not the real review's clue
    for vid, result in zip(ids, ["got", "missed"]):
        page = client.get("/review").get_data(as_text=True)
        assert "Just practice" in page
        client.post(f"/review/{vid}/check", data={"answer": "Moroni 1:1"})
        assert 'name="carry"' in client.get("/review").get_data(as_text=True)
        client.post(f"/review/{vid}/grade", data={"result": result, "mode": "both", "carry": "1"})
    assert "Practice again" in client.get("/review").get_data(as_text=True)
    assert state() == before and svc.today_view(DAY)["n_due"] == due
    # an old practice page posted after the real review starts isn't recorded
    client.get("/review?start=1")
    client.post(f"/review/{a.id}/grade", data={"result": "got", "mode": "both", "carry": "1"})
    assert state() == before
    # and the real review still counts
    client.post(f"/review/{a.id}/grade", data={"result": "got", "mode": "both"})
    assert state()[0][1] == before[0][1] + 1


def test_joseph_smith_books_are_spelled_the_way_the_text_service_does(monkeypatch):
    from urllib.parse import unquote_plus
    from scripture import refs, texts
    asked = []
    monkeypatch.setattr(texts, "_http_get_json", lambda url, timeout=10: asked.append(unquote_plus(url)))
    texts._try_nephi(str(refs.parse("JS-H 1:17")))
    texts._try_nephi(str(refs.parse("Alma 34:14–15")))
    assert asked[0].endswith("q=Joseph Smith--History 1:17") and asked[1].endswith("q=Alma 34:14-15")


def test_widget_shows_what_you_chose(app):
    _no_autoadd()
    c = app.test_client()
    assert c.get("/widget.json").json["reference"] == ""
    v = _start(app, "Alma 32:21")
    svc.set_text(v, "And now as I said.\n\nFaith is not.", "test")
    db.session.commit()
    got = c.get("/widget.json").json
    assert (got["id"], got["reference"], got["body"]) == (v.id, "Alma 32:21", "A n a I s.\nF i n.")
    assert got["letters"] == got["body"]                            # the first script reads this name
    assert c.get("/widget.json?show=Full").json["body"] == "And now as I said.\nFaith is not."
    assert c.get("/widget.json?show=core").json["body"] == got["body"]        # none yet: first letters
    tags.save_notes(v, "Faith isn't knowing.", 5, 7, [])
    assert c.post("/widget", data={"show": "core", "quiet": 1}).json["body"] == f"“{v.phrase}”"
    assert c.get("/widget.json").json["letters"] == f"“{v.phrase}”"
    assert c.get("/widget.json?show=summary").json["body"] == "Faith isn't knowing."
    assert c.get("/widget.json?show=ref").json["body"] == "Can you say it?"
    c.post("/widget", data={"show": "bogus", "verses": "carry"})
    assert svc.widget_options() == {"show": "core", "verses": "carry"}


def test_widget_takes_turns_through_the_verses_you_carry(app):
    from datetime import datetime
    _no_autoadd()
    weak, v = _start(app, "Ether 12:27"), _start(app, "Alma 32:21")
    for i in range(2):
        svc.record_review(weak, "shaky", "both", DAY + timedelta(days=i))
    db.session.commit()
    on = DAY + timedelta(days=1)
    carried = {svc.memorize_verse().id} | {x.verse.id for x in svc.also_carry(svc.memorize_verse(), on)}
    seen = lambda: {svc.widget_verse(datetime(2026, 12, 1) + timedelta(hours=3 * i), on)["id"] for i in range(8)}
    assert seen() == {svc.memorize_verse().id}
    svc.save_widget_options("letters", "carry")
    assert len(carried) == 2 and seen() == carried


def test_widget_setup_page_has_this_apps_address(app):
    page = app.test_client().get("/widget", base_url="https://mac.example.ts.net:8444").get_data(as_text=True)
    assert "https://mac.example.ts.net:8444" in page and "your-tailnet" not in page
    assert 'href="/widget"' in app.test_client().get("/settings").get_data(as_text=True)


def test_pick_and_drop_also_carry(app):
    _no_autoadd()
    mem = _active("Alma 32:21")
    weak = _active("Ether 12:27")
    for i in range(2):
        svc.record_review(weak, "shaky", "both", DAY + timedelta(days=i))
    picks = [_active(r) for r in ("Moroni 10:4", "Mosiah 2:17", "Alma 37:6", "Alma 41:10")]
    svc.pin_memorize(mem, DAY)
    db.session.commit()
    on = DAY + timedelta(days=2)
    app.config["TODAY_OVERRIDE"] = on.isoformat()
    assert [c.verse for c in svc.also_carry(mem, on)] == [weak]

    # Picked verses come first, in order, and the app fills the rest.
    c = app.test_client()
    c.post(f"/verse/{picks[0].id}/carry", data={"action": "add"})
    carry = svc.also_carry(mem, on)
    assert [x.verse for x in carry] == [picks[0], weak] and carry[0].reason == "picked"
    assert "You picked this one" in c.get("/").get_data(as_text=True)

    # At most three picks.
    assert svc.pick_carry(picks[1]) and svc.pick_carry(picks[2])
    assert not svc.pick_carry(picks[3])
    assert [x.verse for x in svc.also_carry(mem, on)] == picks[:3]

    # Taking off a pick frees its place; the app's verse fills it.
    c.post(f"/verse/{picks[1].id}/carry", data={"action": "remove", "back": "today"})
    assert [x.verse for x in svc.also_carry(mem, on)] == [picks[0], picks[2], weak]

    # Taking off one the app chose keeps it off for a week.
    c.post(f"/verse/{weak.id}/carry", data={"action": "remove"})
    assert weak not in [x.verse for x in svc.also_carry(mem, on)]
    assert weak not in [x.verse for x in svc.also_carry(mem, on + timedelta(days=6))]
    assert weak in [x.verse for x in svc.also_carry(mem, on + timedelta(days=7))]

    # The verse page shows the right button.
    assert "Stop carrying" in c.get(f"/verse/{picks[0].id}").get_data(as_text=True)
    assert "Carry this verse" in c.get(f"/verse/{picks[1].id}").get_data(as_text=True)
    page = c.get(f"/verse/{mem.id}").get_data(as_text=True)
    assert "Carry this verse" not in page and "Stop carrying" not in page
