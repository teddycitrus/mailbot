"""Template rules, the send window, message shape and bounce parsing."""

from __future__ import annotations

from datetime import datetime, time as dtime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from src.emailer import (
    greeting_name, strip_re_prefix,
    Template, build_message, extract_bounced_addresses, in_send_window,
    is_hard_bounce, load_template, message_for_draft, pace_delay, parse_template,
    unedited_markers, validate_template, with_opt_out,
)

TZ = "America/Toronto"
START, END = dtime(8, 30), dtime(10, 0)


def _at(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo(TZ))


# ------------------------------------------------------------- templates

def test_load_requires_a_subject_line(tmp_path):
    path = tmp_path / "t.txt"
    path.write_text("Hi there\n\nno subject header", encoding="utf-8")
    with pytest.raises(ValueError, match="Subject:"):
        load_template(path)


def test_load_requires_a_body(tmp_path):
    path = tmp_path / "t.txt"
    path.write_text("Subject: hello\n\n   \n", encoding="utf-8")
    with pytest.raises(ValueError, match="no body"):
        load_template(path)


def test_load_splits_subject_and_body(tmp_path):
    path = tmp_path / "t.txt"
    path.write_text("Subject: Hi {company}\n\nBody for {first_name}\n", encoding="utf-8")
    template = load_template(path)
    assert template.subject == "Hi {company}"
    assert "{first_name}" in template.body
    assert template.placeholders == {"company", "first_name"}


def test_render_fills_known_fields():
    template = Template("Hi {company}", "Hello {first_name}, from {sender_name}\n")
    subject, body = template.render(
        {"company": "Acme", "first_name": "Stefan", "sender_name": "Jane"}
    )
    assert subject == "Hi Acme"
    assert "Hello Stefan, from Jane" in body


def test_a_company_ending_in_a_period_does_not_double_it():
    template = Template("Hi", "opportunities at {company}. wait...\n")
    _, body = template.render({"company": "CrossBar, Inc."})
    assert body == "opportunities at CrossBar, Inc. wait...\n"


def test_signature_links_drop_the_comma_when_the_resume_link_is_empty():
    template = Template("Hi", "best,\n\njohn\n[github](https://g.co/x), {resume_link}\n")
    _, empty = template.render({"resume_link": ""})
    assert empty.endswith("john\n[github](https://g.co/x)\n")
    assert "best,\n" in empty
    _, filled = template.render({"resume_link": "[my resume](https://d.co/r)"})
    assert "[github](https://g.co/x), [my resume](https://d.co/r)" in filled


def test_render_does_not_raise_on_a_missing_field():
    template = Template("Hi", "Hello {nobody}\n")
    _, body = template.render({})
    assert "Hello" in body


def test_validate_rejects_unknown_placeholders():
    template = Template("Hi", "I work on {my_secret_field}\n")
    with pytest.raises(ValueError, match="cannot fill"):
        validate_template(template)


def test_unedited_markers_are_detected_not_raised():
    """Markers no longer block queuing; send() is where they are refused."""
    template = Template("Hi {company}", "My background is in [YOUR FOCUS AREA]\n")
    validate_template(template)
    assert unedited_markers(template.body) == ["[YOUR FOCUS AREA]"]


def test_unedited_markers_finds_several_and_dedupes():
    text = "[ONE THING] then [TWO THINGS] then [ONE THING]"
    assert unedited_markers(text) == ["[ONE THING]", "[TWO THINGS]"]


@pytest.mark.parametrize("text", [
    "a normal sentence with [x] lowercase brackets",
    "an array index like arr[0] should not count",
    "no brackets at all",
    "[AB] is too short to be a marker",
])
def test_unedited_markers_ignores_ordinary_brackets(text):
    assert unedited_markers(text) == []


def test_validate_accepts_a_finished_template():
    template = Template("Hi {company}", "Hello {first_name}, {personal_note}\n")
    validate_template(template)


# ----------------------------------------------------------- send window

def test_inside_window_on_a_weekday():
    ok, why = in_send_window(TZ, START, END, _at(2026, 9, 8, 9, 15))
    assert ok and why == ""


@pytest.mark.parametrize("hh,mm", [(8, 29), (10, 1), (3, 0), (17, 0)])
def test_outside_window_is_refused(hh, mm):
    ok, why = in_send_window(TZ, START, END, _at(2026, 9, 8, hh, mm))
    assert not ok and "outside window" in why


def test_boundaries_are_inclusive():
    assert in_send_window(TZ, START, END, _at(2026, 9, 8, 8, 30))[0]
    assert in_send_window(TZ, START, END, _at(2026, 9, 8, 10, 0))[0]


def test_the_tick_on_the_closing_minute_still_sends():
    """Timers fire a few seconds past the quarter hour.

    Compared to the second, 10:00:04 is after a 10:00 end, so the last tick
    of every recipient's window never sent: 0 of 436 October sends went out
    at the configured end minute. The window is written in minutes.
    """
    at = _at(2026, 9, 8, 10, 0).replace(second=4)
    assert in_send_window(TZ, START, END, at)[0]
    assert not in_send_window(TZ, START, END, _at(2026, 9, 8, 10, 1))[0]
    west, _ = local_window_open("San Francisco, CA", TZ, START, END,
                                _utc(2026, 9, 8, 17, 0).replace(second=4))
    assert west, "10:00:04 Pacific is the closing tick"


@pytest.mark.parametrize("day", [5, 6])
def test_weekends_are_refused(day):
    ok, why = in_send_window(TZ, START, END, _at(2026, 9, 5 + (day - 5), 9, 0))
    assert not ok and "weekend" in why


def test_pace_delay_is_jittered_but_bounded():
    values = {pace_delay(20) for _ in range(50)}
    assert len(values) > 1
    assert all(12 <= v <= 32 for v in values)


# ---------------------------------------------------------- message shape

def test_message_carries_unsubscribe_and_identity():
    msg = build_message(
        "Hi Acme", "Body\n", "stefan@acme.ai", "Stefan Ax",
        "jane@example.com", "Jane Doe", "jane@example.com", "jane@example.com",
    )
    assert msg["To"] == "Stefan Ax <stefan@acme.ai>"
    assert msg["From"] == "Jane Doe <jane@example.com>"
    assert "mailto:jane@example.com" in msg["List-Unsubscribe"]
    assert msg["List-Unsubscribe-Post"] is None, "one-click needs an HTTPS address"
    assert msg["Message-ID"].endswith("example.com>")
    assert msg.get_body(preferencelist=("plain",)).get_content().strip() == "Body"


def test_attachment_is_embedded(tmp_path):
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    msg = build_message("s", "b\n", "a@b.com", "", "j@x.com", "J",
                        attachments=[str(pdf)])
    names = [p.get_filename() for p in msg.iter_attachments()]
    assert names == ["resume.pdf"]


def test_missing_attachment_fails_loudly(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_message("s", "b\n", "a@b.com", "", "j@x.com", "J",
                      attachments=[str(tmp_path / "nope.pdf")])


# ------------------------------------------------- resume link as a fallback

from src.emailer import (  # noqa: E402
    KNOWN_FIELDS, has_resume_link, resume_link_line, with_resume_link,
)

DRIVE = "https://drive.google.com/file/d/abc/view"


def test_resume_link_is_a_template_field():
    """Templates carry {resume_link}, which renders empty on a normal send."""
    assert "resume_link" in KNOWN_FIELDS


def test_link_line_is_empty_when_no_link_is_configured():
    assert resume_link_line("") == ""
    assert resume_link_line(DRIVE) == f"[my resume]({DRIVE})"


def test_fallback_appends_the_link_to_a_body_that_lost_its_attachment():
    body = with_resume_link("Best,\nJohn\n", DRIVE)
    assert body.endswith(f"[my resume]({DRIVE})\n")
    assert has_resume_link(body)


def test_fallback_does_not_add_a_second_copy_of_the_link():
    once = with_resume_link("Best,\nJohn\n", DRIVE)
    assert with_resume_link(once, DRIVE) == once
    assert once.count("my resume") == 1


def test_a_normal_send_carries_the_pdf_and_no_link(tmp_path):
    """The two never ship together: a Drive link beside an attachment reads as
    two separate resumes in the recipient's client."""
    pdf = tmp_path / "john_mannully_resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    msg = build_message("s", "Best,\nJohn\n", "a@b.com", "", "j@x.com", "J",
                        attachments=[str(pdf)])
    assert [p.get_filename() for p in msg.iter_attachments()] == [
        "john_mannully_resume.pdf"]
    plain = msg.get_body(preferencelist=("plain",)).get_content()
    assert not has_resume_link(plain)


# --------------------------------------------------------------- bounces

DSN = """From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>
Subject: Delivery Status Notification (Failure)
Content-Type: multipart/report; report-type=delivery-status

Action: failed
Final-Recipient: rfc822; stefan@acme.ai
Diagnostic-Code: smtp; 550 5.1.1 The email account does not exist.
"""


def test_extracts_the_failed_recipient():
    assert extract_bounced_addresses(DSN) == {"stefan@acme.ai"}


def test_own_address_is_not_treated_as_bounced():
    raw = DSN + "\nReporting-MTA: dns; mail.example.com\njane@example.com\n"
    assert "jane@example.com" not in extract_bounced_addresses(raw, "example.com")


def test_hard_bounce_is_detected():
    assert is_hard_bounce(DSN)
    assert not is_hard_bounce("Subject: out of office\n\n4.2.2 mailbox full, retrying")


def test_prose_bounce_without_dsn_headers():
    raw = "Your message to nobody@acme.ai was rejected: user unknown"
    assert "nobody@acme.ai" in extract_bounced_addresses(raw)


# ------------------------------------------------------ markdown rendering

from src.emailer import md_to_html, md_to_plain  # noqa: E402


def test_plain_flattens_links_readably():
    assert md_to_plain("[Eureka](https://gh.com/x)") == "Eureka (https://gh.com/x)"


def test_plain_collapses_a_bare_url_label():
    """A link whose label is the URL should not print the URL twice."""
    url = "https://github.com/example-user"
    assert md_to_plain(f"[{url}]({url})") == url


def test_html_makes_links_clickable():
    html = md_to_html("[Nora](https://gh.com/n)")
    assert '<a href="https://gh.com/n">Nora</a>' in html


def test_html_wraps_bullets_in_a_list():
    html = md_to_html("- one\n- two\n\nafter")
    assert html.count("<li>") == 2
    assert "<ul>" in html and "</ul>" in html
    assert "after" in html


def test_html_escapes_markup_in_the_subject_line_text():
    html = md_to_html("<30 seconds & counting")
    assert "&lt;30 seconds &amp; counting" in html


def test_message_carries_both_plain_and_html_parts():
    body = "Dear X,\n\n- built [Eureka](https://gh.com/x)\n\nBest,\nJohn\n"
    msg = build_message("s", body, "a@b.com", "A", "j@x.com", "J")
    plain = msg.get_body(preferencelist=("plain",)).get_content()
    html = msg.get_body(preferencelist=("html",)).get_content()
    assert "Eureka (https://gh.com/x)" in plain
    assert '<a href="https://gh.com/x">Eureka</a>' in html


def test_attachment_survives_the_html_alternative(tmp_path):
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    body = "Hi\n\n[my resume](https://drive.google.com/x)\n"
    msg = build_message("s", body, "a@b.com", "", "j@x.com", "J",
                        attachments=[str(pdf)])
    assert [p.get_filename() for p in msg.iter_attachments()] == ["resume.pdf"]
    assert msg.get_body(preferencelist=("html",)) is not None


# ------------------------------------------------ recipient-local send window

from src.emailer import local_window_open, recipient_timezone  # noqa: E402


@pytest.mark.parametrize("location,expected", [
    ("San Francisco, CA, USA", "America/Los_Angeles"),
    ("New York City, NY, USA", "America/New_York"),
    ("Toronto, ON, Canada", "America/Toronto"),
    ("Brooklyn, NY", "America/New_York"),
    ("Palo Alto, CA", "America/Los_Angeles"),
])
def test_location_maps_to_timezone(location, expected):
    assert recipient_timezone(location, "America/Toronto") == expected


def test_unknown_location_falls_back_to_sender_zone():
    assert recipient_timezone("Reykjavik, Iceland", "America/Toronto") == "America/Toronto"
    assert recipient_timezone("", "America/Toronto") == "America/Toronto"


def _utc(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo("UTC"))


def test_east_coast_is_open_while_west_coast_waits():
    """12:35 UTC on a Tuesday is 08:35 in New York but only 05:35 in SF."""
    when = _utc(2026, 9, 8, 12, 35)
    east, _ = local_window_open("New York City, NY", TZ, START, END, when)
    west, why = local_window_open("San Francisco, CA", TZ, START, END, when)
    assert east is True
    assert west is False and "05:35" in why


def test_west_coast_opens_three_hours_later():
    when = _utc(2026, 9, 8, 15, 35)  # 08:35 Pacific
    west, zone = local_window_open("San Francisco, CA", TZ, START, END, when)
    east, _ = local_window_open("New York City, NY", TZ, START, END, when)
    assert west is True and zone == "America/Los_Angeles"
    assert east is False, "New York is past its window by then"


def test_recipient_window_still_refuses_weekends():
    when = _utc(2026, 9, 12, 15, 35)  # Saturday
    ok, why = local_window_open("San Francisco, CA", TZ, START, END, when)
    assert not ok and "weekend" in why


# A shared inbox with no person behind it is addressed by company instead:
# "Dear Datrics," rather than a guessed name or the old "Dear there,".
@pytest.mark.parametrize("company,expected", [
    ("Datrics", "Datrics"),
    ("Cozmo AI", "Cozmo AI"),        # brand words stay
    ("Acme Inc.", "Acme"),           # legal suffix does not
    ("Foo, LLC", "Foo"),
    ("", ""),
])
def test_greeting_name(company, expected):
    assert greeting_name(company) == expected


# ------------------------------------------- reply prefixes on a follow-up

@pytest.mark.parametrize("subject,expected", [
    ("Re: Research internship", "Research internship"),
    ("RE: re: Re: Hi", "Hi"),
    ("re:Summer 2027", "Summer 2027"),
    ("Research internship at Acme", "Research internship at Acme"),
    ("Reaching out about an internship", "Reaching out about an internship"),
    ("Regarding your team", "Regarding your team"),
    ("", ""),
])
def test_only_a_real_reply_prefix_is_stripped(subject, expected):
    """A prefix, not a bag of characters.

    Every follow-up subject is rebuilt as "Re: " plus the original. The old
    version used str.lstrip("Re: "), which strips any leading R, e, colon or
    space, so a first email titled "Research internship" came back to the
    recipient as "Re: search internship".
    """
    assert strip_re_prefix(subject) == expected



def test_a_set_link_replaces_an_attachment_queued_earlier(tmp_path):
    """Drafts queued with the PDF before RESUME_LINK was set go out with the
    link instead, so the whole queue follows the current rule."""
    from types import SimpleNamespace
    from src.emailer import message_for_draft
    pdf = tmp_path / "john_mannully_resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    settings = SimpleNamespace(resume_link=DRIVE, from_email="j@x.com",
                               from_name="J", reply_to="", unsubscribe_mailto="")
    draft = {"subject": "s", "body": "Best,\nJohn\nhttps://github.com/x\n",
             "email": "a@b.com", "first_name": "A", "last_name": "",
             "attachments": str(pdf)}
    msg, note = message_for_draft(settings, draft)
    assert list(msg.iter_attachments()) == []
    plain = msg.get_body(preferencelist=("plain",)).get_content()
    assert "my resume" in plain and DRIVE in plain
    assert note == ""


@pytest.mark.parametrize("name, blocked", [("", True), ("  ", True), ("Leo", False)])
def test_a_draft_without_a_persons_name_is_blocked(name, blocked):
    """Older drafts greeted a word lifted from the address: "Dear Main,"."""
    from types import SimpleNamespace
    from src.emailer import draft_defect
    settings = SimpleNamespace(resume_link=DRIVE)
    draft = {"subject": "s", "body": f"Hi\n[my resume]({DRIVE})\n",
             "first_name": name, "attachments": ""}
    assert (draft_defect(draft, settings) == "no person's name") is blocked


def test_several_subject_lines_are_variants_under_test():
    template = parse_template("Subject: one @ {company}\nSubject: two @ {company}\n\nHi\n")
    assert template.subjects == ("one @ {company}", "two @ {company}")
    assert template.body == "Hi"
    picks = {template.pick_subject(f"p{i}@x.com") for i in range(40)}
    assert picks == set(template.subjects)
    assert template.pick_subject("A@X.com") == template.pick_subject("a@x.com")
    subject, _ = template.render({"company": "Acme"}, subject=template.subjects[1])
    assert subject == "two @ Acme"


def test_one_subject_line_is_no_test():
    template = parse_template("Subject: only\n\nHi\n")
    assert template.subjects == ("only",) and template.pick_subject("a@x.com") == "only"


def test_a_placeholder_in_any_subject_is_validated():
    template = parse_template("Subject: ok\nSubject: {nonsense}\n\nHi\n")
    with pytest.raises(ValueError, match="nonsense"):
        validate_template(template)


# ------------------------------------------------------- the way out

def _way_out(**over):
    settings = SimpleNamespace(
        resume_link="https://x.test/cv", from_email="jane@example.com",
        from_name="Jane Doe", reply_to="", unsubscribe_mailto="jane@example.com",
        opt_out_line="ps. say so and i stop.", unsubscribe_header=False)
    vars(settings).update(over)
    draft = {"subject": "Hi", "body": "Body\n[my resume](https://x.test/cv)\n",
             "email": "stefan@acme.ai", "first_name": "Stefan", "last_name": "Ax",
             "attachments": ""}
    return message_for_draft(settings, draft)[0]


def test_a_queued_draft_goes_out_with_the_line_and_no_list_header():
    msg = _way_out()
    assert msg["List-Unsubscribe"] is None
    text = msg.get_body(("plain",)).get_content().rstrip()
    assert text.endswith("ps. say so and i stop.") and text.count("ps. ") == 1


def test_the_list_header_can_be_turned_back_on():
    assert "mailto:jane@example.com" in _way_out(unsubscribe_header=True)["List-Unsubscribe"]


def test_the_opt_out_line_is_added_once():
    once = with_opt_out("Body\n", "ps. stop")
    assert with_opt_out(once, "ps. stop") == once == "Body\n\nps. stop\n"
    assert with_opt_out("Body\n", "") == "Body\n"


def test_headers_are_the_ones_a_mail_client_writes():
    from src.emailer import build_message
    msg = build_message("hi", "hello", "ana@acme.test", "Ana", "me@x.test", "Me",
                        "Me@x.test", "", [])
    assert set(msg.keys()) == {"Subject", "From", "To", "Date", "Message-ID",
                               "MIME-Version", "Content-Type"}


def test_reply_to_is_kept_when_answers_go_to_another_account():
    from src.emailer import build_message
    msg = build_message("hi", "hello", "ana@acme.test", "Ana", "alt@x.test", "Me",
                        "main@x.test", "", [])
    assert msg["Reply-To"] == "main@x.test"
