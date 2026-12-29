"""The duplicate-send guarantees are the thing most worth testing."""

from __future__ import annotations

import pytest

from src.database import Database
from src.models import BOUNCED, CATCHALL, Company, Contact, REPLIED, SENT, VERIFIED


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "test.db")
    yield database
    database.close()


@pytest.fixture
def company_id(db):
    return db.upsert_company(Company(name="Acme AI", domain="acme.ai"))


def test_company_domain_is_idempotent(db):
    first = db.upsert_company(Company(name="Acme AI", domain="acme.ai"))
    second = db.upsert_company(Company(name="Acme AI Rebrand", domain="acme.ai"))
    assert first == second
    assert db.stats()["companies"] == 1


def test_duplicate_contact_is_rejected(db, company_id):
    assert db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    assert db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id)) is None
    assert db.stats()["contacts"] == 1


def test_email_is_normalised_to_lowercase(db, company_id):
    db.upsert_contact(Contact(email="Mixed@Acme.AI", company_id=company_id))
    assert db.contact_exists("mixed@acme.ai")
    assert db.upsert_contact(Contact(email="MIXED@ACME.AI")) is None


def test_fresh_address_is_sendable(db, company_id):
    db.upsert_contact(Contact(email="new@acme.ai", company_id=company_id,
                              verify_status=VERIFIED))
    allowed, why = db.can_send_to("new@acme.ai")
    assert allowed and why == ""


@pytest.mark.parametrize("status", [SENT, REPLIED, BOUNCED])
def test_contacted_address_is_blocked(db, company_id, status):
    contact_id = db.upsert_contact(Contact(email="x@acme.ai", company_id=company_id))
    db.set_contact_status(contact_id, status)
    allowed, why = db.can_send_to("x@acme.ai")
    assert not allowed
    assert status in why


def test_suppression_blocks_sending(db, company_id):
    db.upsert_contact(Contact(email="stop@acme.ai", company_id=company_id))
    db.suppress("stop@acme.ai", "unsubscribed")
    allowed, why = db.can_send_to("stop@acme.ai")
    assert not allowed and why == "suppressed"


def test_send_log_blocks_a_second_send(db, company_id):
    contact_id = db.upsert_contact(Contact(email="once@acme.ai", company_id=company_id))
    db.record_send(contact_id, "once@acme.ai", "Hi", "<id@x>", "smtp", "2026-09-06")
    allowed, _ = db.can_send_to("once@acme.ai")
    assert not allowed


def test_send_log_survives_a_status_reset(db, company_id):
    """Even if a status is edited back, the send log still forbids a repeat."""
    contact_id = db.upsert_contact(Contact(email="once@acme.ai", company_id=company_id))
    db.record_send(contact_id, "once@acme.ai", "Hi", "<id@x>", "smtp", "2026-09-06")
    db.set_contact_status(contact_id, "pending")
    allowed, why = db.can_send_to("once@acme.ai")
    assert not allowed and why == "already in send log"


def test_daily_count_only_counts_successful_sends(db, company_id):
    a = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    b = db.upsert_contact(Contact(email="b@acme.ai", company_id=company_id))
    db.record_send(a, "a@acme.ai", "s", "", "smtp", "2026-09-06", status="sent")
    db.record_send(b, "b@acme.ai", "s", "", "smtp", "2026-09-06", status="failed",
                   error="boom")
    assert db.sent_count_on("2026-09-06") == 1
    assert db.sent_count_on("2026-09-07") == 0


def test_company_cap_counts_the_queue(db, company_id):
    assert db.company_slot(company_id, 2) == (True, "")
    for local in ("a", "b"):
        cid = db.upsert_contact(Contact(email=f"{local}@acme.ai", company_id=company_id))
        db.queue_draft(cid, "Subject", "Body")
    assert db.company_contacted_count(company_id) == 2
    ok, why = db.company_slot(company_id, 2)
    assert not ok and "2 contacted" in why
    assert db.company_slot(company_id, 3) == (True, "")


def test_a_reply_closes_the_company(db, company_id):
    cid = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    db.set_contact_status(cid, REPLIED)
    ok, why = db.company_slot(company_id, 3)
    assert not ok and "replied" in why


@pytest.mark.parametrize("reason,closes", [
    ("opt-out reply", True), ("hard bounce", True), ("soft bounce", False),
])
def test_suppression_reasons_that_close_the_company(db, company_id, reason, closes):
    db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    db.suppress("a@acme.ai", reason)
    assert bool(db.company_closed(company_id)) is closes


def test_companies_sent_on_a_date(db, company_id):
    other = db.upsert_company(Company(name="Other", domain="other.ai"))
    a = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    b = db.upsert_contact(Contact(email="b@other.ai", company_id=other))
    db.record_send(a, "a@acme.ai", "s", "", "smtp", "2026-10-21")
    db.record_send(b, "b@other.ai", "s", "", "smtp", "2026-10-21", status="failed")
    assert db.companies_sent_on("2026-10-21") == {company_id}
    assert db.companies_sent_on("2026-10-22") == set()


def test_requeue_updates_rather_than_duplicates(db, company_id):
    contact_id = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    db.queue_draft(contact_id, "First", "Body one")
    db.queue_draft(contact_id, "Second", "Body two")
    drafts = db.queued_drafts()
    assert len(drafts) == 1
    assert drafts[0]["subject"] == "Second"


def test_domain_cache_roundtrip(db):
    db.cache_domain("acme.ai", "mx.acme.ai", True)
    row = db.cached_domain("acme.ai")
    assert row["mx_host"] == "mx.acme.ai"
    assert bool(row["catchall"]) is True


# --------------------------------------------------------------- follow-ups

from datetime import datetime, timedelta, timezone  # noqa: E402

from src.models import SUPPRESSED  # noqa: E402


def _sent_days_ago(db, contact_id, email, days, subject="Subj", mid="<a@b>"):
    when = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    db.conn.execute(
        """INSERT INTO sends (contact_id, email, subject, message_id, backend,
                              status, error, sent_at, local_date)
           VALUES (?,?,?,?,'smtp','sent','',?,?)""",
        (contact_id, email, subject, mid, when, when[:10]),
    )
    db.conn.execute("UPDATE contacts SET status = ? WHERE id = ?", (SENT, contact_id))
    db.conn.commit()


def test_followup_due_after_the_waiting_period(db, company_id):
    cid = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    _sent_days_ago(db, cid, "a@acme.ai", days=7)
    assert [r["email"] for r in db.due_for_followup(6, 2)] == ["a@acme.ai"]


def test_no_limit_returns_every_due_followup_and_draft(db, company_id):
    for i in range(60):
        cid = db.upsert_contact(Contact(email=f"p{i}@acme.ai", company_id=company_id))
        _sent_days_ago(db, cid, f"p{i}@acme.ai", days=7)
        q = db.upsert_contact(Contact(email=f"q{i}@acme.ai", company_id=company_id))
        db.queue_draft(q, "s", "b")
    assert len(db.due_for_followup(6, 2, limit=None)) == 60
    assert len(db.due_for_followup(6, 2)) == 50
    assert len(db.queued_drafts(limit=None)) == 60


def test_followup_not_due_before_the_waiting_period(db, company_id):
    cid = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    _sent_days_ago(db, cid, "a@acme.ai", days=2)
    assert db.due_for_followup(6, 2) == []


def test_followup_wait_is_calendar_days_not_hours(db, company_id):
    """Mailed late on Monday morning, due at the first tick on Wednesday."""
    cid = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    _sent_days_ago(db, cid, "a@acme.ai", days=0)
    db.conn.execute("UPDATE sends SET sent_at = '2026-12-28T14:50:00+00:00', "
                    "local_date = '2026-12-28'")
    assert db.due_for_followup(2, 2, today="2026-12-29") == []
    assert len(db.due_for_followup(2, 2, today="2026-12-30")) == 1


def test_newly_due_followups_go_ahead_of_the_backlog(db, company_id):
    for name, days in (("mid", 13), ("new", 2), ("old", 40), ("thu", 4)):
        cid = db.upsert_contact(Contact(email=f"{name}@acme.ai", company_id=company_id))
        _sent_days_ago(db, cid, f"{name}@acme.ai", days=days)
    assert [r["email"] for r in db.due_for_followup(2, 2)] == [
        "thu@acme.ai", "new@acme.ai", "old@acme.ai", "mid@acme.ai"]


def test_someone_who_replied_is_never_followed_up(db, company_id):
    cid = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    _sent_days_ago(db, cid, "a@acme.ai", days=30)
    db.set_contact_status(cid, REPLIED)
    assert db.due_for_followup(6, 2) == []


def test_someone_who_opted_out_is_never_followed_up(db, company_id):
    cid = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    _sent_days_ago(db, cid, "a@acme.ai", days=30)
    db.suppress("a@acme.ai", "opt-out reply")
    assert db.due_for_followup(6, 2) == []


def test_no_followup_once_a_colleague_replied(db, company_id):
    a = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    b = db.upsert_contact(Contact(email="b@acme.ai", company_id=company_id))
    _sent_days_ago(db, a, "a@acme.ai", days=10)
    _sent_days_ago(db, b, "b@acme.ai", days=9)
    assert len(db.due_for_followup(6, 2)) == 2
    db.set_contact_status(b, REPLIED)
    assert db.due_for_followup(6, 2) == []


def test_only_one_followup_then_stop(db, company_id):
    """Cap is total sends: original plus one bump, then never again."""
    cid = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    _sent_days_ago(db, cid, "a@acme.ai", days=20)
    assert len(db.due_for_followup(6, 2)) == 1
    _sent_days_ago(db, cid, "a@acme.ai", days=10)   # the bump
    assert db.due_for_followup(6, 2) == [], "must not chase a third time"


def test_followup_carries_the_original_thread_id(db, company_id):
    cid = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id))
    _sent_days_ago(db, cid, "a@acme.ai", days=9, subject="Hi Acme", mid="<orig@x>")
    row = db.due_for_followup(6, 2)[0]
    assert row["first_message_id"] == "<orig@x>"
    assert row["first_subject"] == "Hi Acme"


def test_can_send_to_again_gate(db, company_id):
    cid = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id,
                                    verify_status=VERIFIED))
    assert db.can_send_to_again("a@acme.ai")[0] is False, "not contacted yet"
    _sent_days_ago(db, cid, "a@acme.ai", days=9)
    assert db.can_send_to_again("a@acme.ai")[0] is True
    db.set_contact_status(cid, REPLIED)
    assert db.can_send_to_again("a@acme.ai")[0] is False
    db.set_contact_status(cid, SENT)
    db.suppress("a@acme.ai", "opt-out")
    assert db.can_send_to_again("a@acme.ai")[0] is False


@pytest.mark.parametrize("status, provenance, why", [
    ("unverified", "hn_post", "not SMTP-verified (unverified)"),
    (CATCHALL, "site_unattributed", "catch-all, untrusted source (site_unattributed)"),
    (CATCHALL, "guess", "catch-all, untrusted source (guess)"),
    (CATCHALL, "house_pattern", "catch-all, untrusted source (house_pattern)"),
    (CATCHALL, "git_commit_unmatched",
     "catch-all, untrusted source (git_commit_unmatched)"),
    (CATCHALL, "", "catch-all, untrusted source (unknown)"),
])
def test_unproven_addresses_are_refused(db, company_id, status, provenance, why):
    cid = db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id,
                                    verify_status=status, provenance=provenance))
    assert db.can_send_to("a@acme.ai") == (False, why)
    _sent_days_ago(db, cid, "a@acme.ai", days=9)
    assert db.can_send_to_again("a@acme.ai") == (False, why)


@pytest.mark.parametrize("provenance", [
    "hn_post", "founder_published", "git_commit",
])
def test_catchall_from_a_trusted_source_is_sendable(db, company_id, provenance):
    db.upsert_contact(Contact(email="a@acme.ai", company_id=company_id,
                              verify_status=CATCHALL, provenance=provenance))
    assert db.can_send_to("a@acme.ai") == (True, "")


def test_unknown_address_cannot_be_followed_up(db):
    assert db.can_send_to_again("nobody@nowhere.ai") == (False, "unknown contact")


# ---------- who is worth writing to ----------

@pytest.mark.parametrize("email", [
    "hello@acme.ai", "info@acme.ai", "founders@acme.ai", "careers@acme.ai",
    "ryan@ycombinator.com", "jobs@workatastartup.com",
])
def test_shared_and_blocked_inboxes_are_refused(db, company_id, email):
    db.upsert_contact(Contact(email=email, company_id=company_id))
    allowed, why = db.can_send_to(email)
    assert not allowed and why == "shared or blocked inbox"


def test_shared_inbox_is_never_followed_up(db, company_id):
    cid = db.upsert_contact(Contact(email="team@acme.ai", company_id=company_id))
    _sent_days_ago(db, cid, "team@acme.ai", days=9)
    assert db.can_send_to_again("team@acme.ai") == (False, "shared or blocked inbox")


def test_named_people_are_drafted_and_sent_before_unnamed(db):
    rich = db.upsert_company(Company(name="Rich", domain="rich.ai", priority=10))
    plain = db.upsert_company(Company(name="Plain", domain="plain.ai"))
    db.upsert_contact(Contact(email="sam@rich.ai", company_id=rich, confidence=95))
    db.upsert_contact(Contact(email="ana@plain.ai", company_id=plain,
                              first_name="Ana", confidence=90))
    order = [r["email"] for r in db.contacts_by_status("pending")]
    assert order == ["ana@plain.ai", "sam@rich.ai"]
    for row in db.contacts_by_status("pending"):
        db.queue_draft(row["id"], "s", "b")
    assert [d["email"] for d in db.queued_drafts()] == ["ana@plain.ai", "sam@rich.ai"]


def test_subject_test_counts_first_emails_per_subject(db, company_id):
    """Replies, opt-outs and bounces each land on the subject that was sent."""
    outcomes = {"a": REPLIED, "b": SENT, "c": BOUNCED, "d": "optout", "e": SENT}
    for local, outcome in outcomes.items():
        cid = db.upsert_contact(Contact(email=f"{local}@acme.ai", company_id=company_id))
        variant = "one @ {company}" if local in "abc" else "two @ {company}"
        db.queue_draft(cid, variant.format(company="Acme"), "Body", (), variant)
        db.record_send(cid, f"{local}@acme.ai", "s", "", "smtp", "2026-11-19")
        db.mark_draft(db.conn.execute(
            "SELECT id FROM drafts WHERE contact_id = ?", (cid,)).fetchone()[0], "sent")
        if outcome == "optout":
            db.suppress(f"{local}@acme.ai", "opt-out reply")
        elif outcome != SENT:
            db.set_contact_status(cid, outcome)
    got = {r["subject"]: (r["sent"], r["bounced"], r["replied"]) for r in db.subject_test()}
    assert got == {"one @ {company}": (3, 1, 1), "two @ {company}": (2, 0, 1)}


def test_subject_test_counts_zero_when_nobody_has_answered(db, company_id):
    cid = db.upsert_contact(Contact(email="quiet@acme.ai", company_id=company_id))
    db.queue_draft(cid, "one @ Acme", "Body", (), "one @ {company}")
    db.record_send(cid, "quiet@acme.ai", "s", "", "smtp", "2026-11-20")
    db.mark_draft(db.conn.execute(
        "SELECT id FROM drafts WHERE contact_id = ?", (cid,)).fetchone()[0], "sent")
    [row] = db.subject_test()
    assert (row["sent"], row["bounced"], row["replied"]) == (1, 0, 0)


def test_subject_test_ignores_drafts_from_before_the_test(db, company_id):
    cid = db.upsert_contact(Contact(email="old@acme.ai", company_id=company_id))
    db.queue_draft(cid, "Hi", "Body")
    db.record_send(cid, "old@acme.ai", "Hi", "", "smtp", "2026-11-01")
    assert db.subject_test() == []
