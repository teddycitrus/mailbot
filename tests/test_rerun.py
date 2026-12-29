"""The re-run round: everyone mailed before RERUN_START who has not said no is
written to once more, with the current template and one bump of its own.

Not right now is exactly who the round is for. A no, a bounce, an opt-out or
an answer from a bot is not. All addresses here are synthetic.
"""

from __future__ import annotations

import email as email_lib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src import inbox
from src.database import Database
from src.main import Pipeline
from src.models import (
    BOUNCED, Company, Contact, PENDING, REPLIED, SENT, VERIFIED, VOLUME_LANE,
)


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def person(db, cid, email, first="Ann", last="Lee", verify=VERIFIED, lane=""):
    return db.upsert_contact(Contact(
        email=email, company_id=cid, first_name=first, last_name=last,
        verify_status=verify, provenance="site", lane=lane, confidence=90))


def mailed(db, contact_id, email, days_ago=40, status=SENT):
    db.record_send(contact_id, email, "opportunities", f"<{email}>", "smtp", "2026-11-01")
    db.conn.execute("UPDATE sends SET sent_at = ? WHERE email = ?", (ago(days_ago), email))
    db.conn.execute("UPDATE contacts SET status = ? WHERE id = ?", (status, contact_id))
    db.conn.commit()


@pytest.fixture
def setup(tmp_path):
    db = Database(tmp_path / "o.db")
    acme = db.upsert_company(Company(name="Acme", domain="acme.test", location="Toronto"))
    bolt = db.upsert_company(Company(name="Bolt", domain="bolt.test", location="Toronto"))
    bot = object.__new__(Pipeline)
    bot.db = db
    bot.settings = SimpleNamespace(rerun_start="2026-12-01", rerun_gap_days=21,
                                   send_timezone="America/Toronto")
    yield db, acme, bolt, bot
    db.close()


def reopened(db):
    return {r["email"] for r in db.conn.execute(
        "SELECT email FROM contacts WHERE rerun_at <> ''")}


def test_who_the_round_reopens(setup):
    db, acme, bolt, bot = setup
    plain = person(db, acme, "ann@acme.test")
    mailed(db, plain, "ann@acme.test")
    later = person(db, acme, "bo@acme.test", "Bo", "Ruiz")
    mailed(db, later, "bo@acme.test", status=REPLIED)
    db.log("rerun_ok", "bo@acme.test", "not right now")
    bot_reply = person(db, acme, "cy@acme.test", "Cy", "Park")
    mailed(db, bot_reply, "cy@acme.test", status=REPLIED)
    bounced = person(db, acme, "di@acme.test", "Di", "Fox")
    mailed(db, bounced, "di@acme.test", status=BOUNCED)
    db.suppress("di@acme.test", "hard bounce")
    recent = person(db, acme, "ed@acme.test", "Ed", "Wu")
    mailed(db, recent, "ed@acme.test", days_ago=5)
    nameless = person(db, acme, "fi@acme.test", "", "")
    mailed(db, nameless, "fi@acme.test")
    never = person(db, acme, "gu@acme.test", "Gu", "Ma")

    assert bot.rerun() == 2
    assert reopened(db) == {"ann@acme.test", "bo@acme.test"}
    ann = db.find_contact_by_email("ann@acme.test")
    assert (ann["status"], ann["rerun_from"]) == (PENDING, SENT)
    assert db.find_contact_by_email("bo@acme.test")["rerun_from"] == REPLIED
    assert db.find_contact_by_email("gu@acme.test")["rerun_at"] == ""
    # Once each: a second run reopens nobody.
    assert bot.rerun() == 0


def test_a_no_from_anyone_closes_the_company(setup):
    db, acme, bolt, bot = setup
    for i, addr in enumerate(("ann@acme.test", "bo@acme.test")):
        cid = person(db, acme, addr, f"N{i}", "Lee")
        mailed(db, cid, addr)
    db.suppress("bo@acme.test", "declined")
    other = person(db, bolt, "cy@bolt.test", "Cy", "Park")
    mailed(db, other, "cy@bolt.test")
    db.suppress("cy@bolt.test", "opt-out reply")
    assert bot.rerun() == 0


def test_nothing_before_the_start_date_except_a_dry_run(setup):
    db, acme, bolt, bot = setup
    cid = person(db, acme, "ann@acme.test")
    mailed(db, cid, "ann@acme.test")
    bot.settings.rerun_start = "2099-01-04"
    assert bot.rerun() == 0
    assert bot.rerun(dry_run=True) == 1
    assert reopened(db) == set()
    bot.settings.rerun_start = ""
    assert bot.rerun() == 0


def test_first_mailed_after_the_start_is_not_part_of_the_round(setup):
    db, acme, bolt, bot = setup
    cid = person(db, acme, "ann@acme.test")
    mailed(db, cid, "ann@acme.test", days_ago=30)
    bot.settings.rerun_start = ago(40)[:10]
    assert bot.rerun() == 0


def test_one_address_per_person(setup):
    db, acme, bolt, bot = setup
    old = person(db, acme, "ann.lee@acme.test")
    mailed(db, old, "ann.lee@acme.test", days_ago=60)
    new = person(db, acme, "ann@acme.test")
    mailed(db, new, "ann@acme.test", days_ago=40)
    assert bot.rerun() == 1
    assert reopened(db) == {"ann@acme.test"}


def test_a_reopened_contact_passes_the_send_gate_once(setup):
    db, acme, bolt, bot = setup
    cid = person(db, acme, "ann@acme.test")
    mailed(db, cid, "ann@acme.test")
    assert db.can_send_to("ann@acme.test") == (False, "already sent")
    bot.rerun()
    assert db.can_send_to("ann@acme.test") == (True, "")
    db.record_send(cid, "ann@acme.test", "again", "<2>", "smtp", "2027-01-04")
    assert db.can_send_to("ann@acme.test")[0] is False


def test_a_reopened_contact_gets_one_bump_of_its_own(setup):
    db, acme, bolt, bot = setup
    cid = person(db, acme, "ann@acme.test")
    mailed(db, cid, "ann@acme.test", days_ago=60)
    db.record_send(cid, "ann@acme.test", "bump", "<b>", "smtp", "2026-11-08")
    db.conn.execute("UPDATE sends SET sent_at = ? WHERE message_id = '<b>'", (ago(50),))
    db.conn.commit()
    assert db.due_for_followup(6, 2, limit=None) == []
    bot.rerun()
    db.conn.execute("UPDATE contacts SET rerun_at = ? WHERE id = ?", (ago(10), cid))
    db.record_send(cid, "ann@acme.test", "second first", "<r>", "smtp", "2027-01-04")
    db.conn.execute("UPDATE sends SET sent_at = ? WHERE message_id = '<r>'", (ago(8),))
    db.conn.commit()
    (due,) = db.due_for_followup(6, 2, limit=None, today="2027-01-20")
    assert (due["send_count"], due["first_message_id"]) == (1, "<r>")
    db.record_send(cid, "ann@acme.test", "re: second", "<r2>", "smtp", "2027-01-11")
    assert db.due_for_followup(6, 2, limit=None, today="2027-01-20") == []


def test_old_replies_hold_newcomers_but_not_the_round(setup):
    db, acme, bolt, bot = setup
    replied = person(db, acme, "ann@acme.test")
    mailed(db, replied, "ann@acme.test", status=REPLIED)
    db.log("rerun_ok", "ann@acme.test")
    bot_reply = person(db, acme, "bo@acme.test", "Bo", "Ruiz")
    mailed(db, bot_reply, "bo@acme.test", status=REPLIED)
    bot.rerun()
    since = db.rerun_since("ann@acme.test")
    # A newcomer at a company that answered still waits, reopened or not.
    assert db.company_closed(acme) == "someone there already replied"
    # The round itself is held only by what happened since it began.
    assert db.company_closed(acme, since=since) == ""
    db.log("reply", "bo@acme.test", "Re: again")
    assert db.company_closed(acme, since=since) == "someone there replied this round"


def test_a_reopened_contact_still_fills_its_company_slot(setup):
    db, acme, bolt, bot = setup
    for i in range(3):
        cid = person(db, acme, f"p{i}@acme.test", f"P{i}", "Lee")
        mailed(db, cid, f"p{i}@acme.test")
    bot.rerun()
    assert db.company_slot(acme, 3) == (False, "company already has 3 contacted")


def test_a_catchall_guess_that_main_cannot_send_goes_to_the_volume_lane(setup):
    db, acme, bolt, bot = setup
    cid = db.upsert_contact(Contact(
        email="ann@acme.test", company_id=acme, first_name="Ann", last_name="Lee",
        verify_status="catchall", provenance="guess", lane=VOLUME_LANE, confidence=40))
    mailed(db, cid, "ann@acme.test")
    bot.rerun()
    assert db.find_contact_by_email("ann@acme.test")["lane"] == VOLUME_LANE


def _msg(body, sender="Ann <ann@acme.test>", extra=""):
    return email_lib.message_from_string(
        f"From: {sender}\nSubject: Re: opportunities\n{extra}\n{body}\n")


@pytest.mark.parametrize("body,verdict", [
    ("We're not hiring right now. I'll keep your note.", "not now"),
    ("Summer 27 is too early for now.", "not now"),
    ("Please get back in touch closer to summer 2027.", "not now"),
    ("While we do not have any openings at this time, we may in the future.", "not now"),
    ("Sadly no, but good work!", "declined"),
    ("We'll have to pass this time, but stay in touch.", "declined"),
    ("don't do this.", "declined"),
    ("Can you do unpaid?", ""),
    ("Love it, let's talk tomorrow.", ""),
    ("No thanksgiving plans here.", ""),
])
def test_reply_verdicts(body, verdict):
    assert inbox.rerun_verdict(body) == verdict


def test_verdicts_are_recorded(setup):
    db, acme, bolt, bot = setup
    inbox.record_rerun_verdict(db, "ann@acme.test", _msg("Not hiring right now, check back."))
    inbox.record_rerun_verdict(db, "ann@acme.test", _msg("Not hiring right now, check back."))
    inbox.record_rerun_verdict(db, "bo@acme.test", _msg("No thanks."))
    assert db.conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'rerun_ok'"
                           ).fetchone()[0] == 1
    assert db.is_suppressed("bo@acme.test")
    assert not db.is_suppressed("ann@acme.test")
