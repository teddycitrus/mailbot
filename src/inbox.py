"""Reading the mailbox: bounces, replies, and opt-out requests.

One IMAP pass classifies everything, rather than connecting once per concern.

The opt-out half exists because the template promises it. Every email says
"reply to this message and I will not contact you again", so a reply asking to
stop has to actually suppress the address. Honouring that is the difference
between outreach and spam.

The subtlety worth knowing: our own outgoing text contains the word
"unsubscribe", so a reply that quotes the original would match an opt-out
pattern on our own words. Quoted text is stripped before matching.

Every human reply also gets an answer drafted and saved to the Drafts folder
over IMAP. Drafts only: nothing here sends mail. The reply template thanks
someone who said no, so only a plain no or "not now" gets it. A reply that asks
something, or that is neither, gets a draft with a hole in it for the answer.
Someone who asked us to stop gets nothing at all.

Gmail sometimes files a real reply as spam, where nobody reads it and the
follow-up goes out anyway. So once a day the Spam folder gets the same pass,
and anything from someone we wrote to is moved back to the inbox.

A second sending account is an inbox nobody reads, so with ALERT_TO set to
another address every human reply it gets (not auto-replies, not opt-outs)
goes there once. When ALERT_TO is the main account, the reply is put straight
into its INBOX over IMAP, since Gmail files a mailed forward as spam;
otherwise it is mailed as a forward with Reply-To set to the person who wrote.

A bounce notice about someone we mailed is moved to Trash once it is
recorded. Notices about anyone else are left alone, since the main account
is also a personal mailbox.
"""

from __future__ import annotations

import email as email_lib
import imaplib
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from pathlib import Path
from typing import Optional

from .emailer import (
    Template, build_message, extract_bounced_addresses, is_delay_notice, is_hard_bounce,
    load_template, make_backend, strip_re_prefix, validate_template,
)
from .models import BOUNCED, REPLIED
from .hn_source import CONSUMER
from .verifier import first_name_from_email

BOUNCE_SENDERS = ("mailer-daemon", "postmaster", "mail delivery", "mailer_daemon")

# Built from a corpus of synthetic refusals (tests/test_optout_corpus.py).
# The first version knew ten phrasings and missed half the corpus: opt out,
# stop sending, remove us, reach out, leave me alone. Verbs stay bound to
# their objects so "We stopped using Django" and "I removed the posting"
# never read as refusals.
OPT_OUT = re.compile(
    r"(?i)\b(unsubscribe|unsub|opt (?:me |us )?out|"
    r"remove (?:me|us|this address)|take (?:me|us) off|"
    r"stop (?:emailing|contacting|sending|messaging)|"
    r"(?:do not|don't) (?:contact|email|message|send|write to) (?:me|us)|"
    r"(?:do not|don't) reach out|(?:do not|don't) send (?:any ?)?more|"
    r"not interested|no longer interested|please stop|leave me alone|"
    r"cease (?:all )?(?:communication|contact)|no more (?:e-?mails?|messages)|"
    # French, Spanish, German. Same rule: the verb stays bound to its object.
    r"ne plus (?:me|nous) (?:contacter|[ée]crire)|me retirer de (?:votre|vos|la|cette) liste|retirez[- ]moi|"
    r"d[ée]sabonn\w*|pas int[ée]ress[ée]e?s?|"
    r"no (?:me|nos) contact(?:e|en|es)|dar(?:me|nos)? de baja|"
    r"no (?:estoy|estamos) interesad[oa]s?|"
    r"abmelden|keine (?:e-?mails?|nachrichten) mehr|kein interesse)\b"
)

# Where a quoted original typically begins.
QUOTE_MARKERS = (
    re.compile(r"(?im)^\s*on .{0,80}wrote:\s*$"),
    re.compile(r"(?im)^\s*-+\s*original message\s*-+\s*$"),
    re.compile(r"(?im)^\s*from:\s.+$"),
    re.compile(r"(?im)^\s*_{5,}\s*$"),
)

AUTO_REPLY_SUBJECT = re.compile(
    r"(?i)^\s*(automatic reply|auto[- ]?reply|autoreply|auto:|out of (the )?office)"
)

# Two kinds of human answer that decide the re-run round (Database.
# rerun_candidates). A no closes the company for good. A "not right now" is
# exactly who the round writes to again. A no wins when a reply has both:
# "we'll have to pass this time, but stay in touch" is a no.
DECLINED = re.compile(
    r"(?i)\b(pass (?:on (?:this|it)|this time|for now)|(?:we'?ll|we will|have to|going to) pass|"
    r"\A(?:no|nope|nah|pass)[ \t]*[.!]*[ \t]*(?:\n|\Z)|"
    r"sadly,? no\b|no,? thanks?\b|no thank you|don'?t do this|not (?:a|the right) (?:good )?fit|"
    r"won'?t be (?:moving forward|able to)|decided not to|not something we)")
NOT_NOW = re.compile(
    r"(?i)\b(not (?:currently |actively )?(?:hiring|recruiting)|"
    r"(?:no|any) (?:openings?|roles?|positions?) (?:at the moment|right now|at this time|currently)|"
    r"not hiring\b.{0,60}\b(?:right now|at the moment|at this time|currently|yet)|"
    r"(?:right now|at the moment|at this time|currently)\b.{0,40}\b(?:hiring|interns?|roles?)|"
    r"too early|reach out (?:again )?(?:in|later|closer|down)|circle back|get back in touch|"
    r"check back|keep (?:your|you)\b.{0,30}\bon file|keep your (?:note|details|resume|info)|"
    r"in the future|down the line|hiring capacity|when we open|later in the year|"
    r"closer to (?:the )?summer|next year)")


def rerun_verdict(body: str) -> str:
    """"declined", "not now", or "" when the reply is neither."""
    text = strip_quoted(body).strip()
    if DECLINED.search(text):
        return "declined"
    if NOT_NOW.search(text):
        return "not now"
    return ""


LINK = re.compile(r"(?i)https?://\S+")


def needs_answer(body: str) -> bool:
    """Would thanking them and moving on be the wrong answer?

    True for anything with a question in it, even beside a "too early for us",
    and for anything that is neither a no nor a not-now.
    """
    text = LINK.sub("", strip_quoted(body))
    return "?" in text or not rerun_verdict(body)


def record_rerun_verdict(db, who: str, message) -> str:
    verdict = rerun_verdict(plain_body(message))
    if verdict == "declined":
        if not db.is_suppressed(who):
            db.suppress(who, "declined")
            db.log("declined", who, header_text(message.get("Subject", ""))[:120])
    elif verdict == "not now":
        if db.conn.execute("SELECT 1 FROM events WHERE kind = 'rerun_ok' AND ref = ?",
                           (who,)).fetchone() is None:
            db.log("rerun_ok", who, "reply said not right now")
    return verdict


# Mailboxes nobody reads, which answer for a company without being a person.
NO_REPLY_SENDER = re.compile(r"(?i)no-?reply|do-?not-?reply|unmonitored|autoreply|notifications?")

# One LIST response line: flags, hierarchy delimiter, mailbox name.
LIST_LINE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>.+)$')


@dataclass
class InboxScan:
    bounced: list[tuple[str, bool]] = field(default_factory=list)
    replied: list[str] = field(default_factory=list)
    opted_out: list[str] = field(default_factory=list)
    drafted: list[str] = field(default_factory=list)
    # Replies found in Spam and moved back to the inbox.
    rescued: list[str] = field(default_factory=list)
    # Replies forwarded to ALERT_TO from a second account.
    forwarded: list[str] = field(default_factory=list)
    # Bounce notices moved to Trash after being recorded.
    trashed: int = 0
    examined: int = 0


def strip_quoted(text: str) -> str:
    """Keep only what the person actually typed, not the mail they quoted."""
    cut = len(text)
    for marker in QUOTE_MARKERS:
        found = marker.search(text)
        if found and found.start() < cut:
            cut = found.start()
    head = text[:cut]
    return "\n".join(l for l in head.splitlines() if not l.lstrip().startswith(">"))


def wants_out(body: str) -> bool:
    return bool(OPT_OUT.search(strip_quoted(body)))


def is_refusal(message) -> bool:
    """The body says stop, or the subject does.

    The List-Unsubscribe mailto on every message makes the mail client send
    one with the subject "unsubscribe" and a body of its own boilerplate.
    """
    return (wants_out(plain_body(message))
            or bool(OPT_OUT.search(header_text(message.get("Subject", "")))))


def _colleague_refusal(db, sender: str, message):
    """The contact a fresh refusal from their company's domain speaks for."""
    domain = sender.rpartition("@")[2]
    if (not domain or domain in CONSUMER or message.get("List-Unsubscribe")
            or message.get("List-Id") or is_auto_reply(message)):
        return None
    if not is_refusal(message):
        return None
    return db.last_contacted_at_domain(domain) or db.last_contacted_alias(sender)


def is_unsubscribe_click(message) -> bool:
    """The mail a client sends for the List-Unsubscribe link: that one word."""
    return header_text(message.get("Subject", "")).strip().lower() == "unsubscribe"


def plain_body(message) -> str:
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_type() == "text/plain":
                try:
                    return part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", errors="replace"
                    )
                except Exception:
                    continue
        return ""
    try:
        return message.get_payload(decode=True).decode(
            message.get_content_charset() or "utf-8", errors="replace"
        )
    except Exception:
        return ""


def is_bounce(from_addr: str, subject: str) -> bool:
    blob = f"{from_addr} {subject}".lower()
    return any(s in blob for s in BOUNCE_SENDERS) or "undeliverable" in blob


# ------------------------------------------------------------ reply drafts

def header_text(value) -> str:
    """A header with any RFC 2047 encoded words decoded."""
    try:
        return str(make_header(decode_header(str(value or ""))))
    except Exception:
        return str(value or "")


def is_auto_reply(message) -> bool:
    """Out-of-office and other machine answers, which get no drafted reply."""
    submitted = str(message.get("Auto-Submitted", "")).strip().lower()
    if submitted and submitted != "no":
        return True
    if message.get("X-Autoreply") or message.get("X-Autorespond"):
        return True
    if str(message.get("Precedence", "")).strip().lower() in {"auto_reply", "bulk", "junk"}:
        return True
    return bool(AUTO_REPLY_SUBJECT.match(header_text(message.get("Subject", ""))))


NOT_A_NAME = frozenset({
    "team", "support", "hello", "hi", "info", "the", "customer", "sales", "hr",
    "careers", "recruiting", "admin", "noreply", "no", "contact", "help", "mail",
    "office", "founders", "jobs", "hiring", "people", "talent", "dear",
    "chat", "team", "inbox", "partners", "press", "billing", "ops", "community",
})

SIGN_OFF = re.compile(
    r"^\s*(?:best|thanks|thank you|many thanks|cheers|regards|best regards|"
    r"kind regards|warm regards|warmly|sincerely|all the best|talk soon|"
    r"best wishes|good luck)\s*[,.!]?\s*(?P<rest>.*)$", re.I)


def _name_word(text: str, company: str = "") -> str:
    """The first word of `text` when it looks like a given name, else ""."""
    words = re.sub(r"[\"'()<>|]", " ", text).split()
    if not words:
        return ""
    word = words[0].rstrip(",.!-")
    company_words = {w.lower() for w in re.findall(r"[A-Za-z]+", company)}
    if (len(word) < 2 or not word.isalpha() or word.lower() in NOT_A_NAME
            or word.lower() in company_words):
        return ""
    return word if not (word.islower() or word.isupper()) else word.capitalize()


def _display_name(display: str) -> str:
    """'Keyla from Acme' -> 'Keyla', 'Smith, Jane' -> 'Jane'."""
    display = header_text(display).replace('"', "").strip()
    display = re.split(r"\s+(?:from|at|@|via)\s+|\s+[-|]\s+", display, maxsplit=1)[0]
    if display.count(",") == 1:
        last, first = display.split(",")
        display = first if first.strip() else last
    return display


def _signed_name(body: str, company: str = "") -> str:
    """The name under a sign-off like 'Best,' at the end of what they typed."""
    lines = [l.strip() for l in strip_quoted(body).splitlines() if l.strip()]
    for i in range(len(lines) - 1, -1, -1):
        found = SIGN_OFF.match(lines[i])
        if not found:
            continue
        candidate = found.group("rest") or (lines[i + 1] if i + 1 < len(lines) else "")
        if len(candidate.split()) <= 3:
            return _name_word(candidate, company)
        return ""
    if lines and lines[-1].startswith("-") and len(lines[-1].split()) <= 3:
        return _name_word(lines[-1].lstrip("- "), company)
    return ""


def reply_first_name(contact_first: str, from_header: str, same_person: bool = True,
                     body: str = "", company: str = "") -> str:
    """Who to greet.

    The stored name only when the reply comes from the person we wrote to. A
    colleague answering for them is greeted by their own name: the display
    name, then the name they signed with, then the address.
    """
    if contact_first and same_person:
        return contact_first
    display, address = parseaddr(from_header)
    from_address = first_name_from_email(address)
    if from_address.lower() in NOT_A_NAME:
        from_address = ""
    return (_name_word(_display_name(display), company)
            or _signed_name(body, company)
            or from_address)


def load_reply_template(path: Path) -> Optional[Template]:
    """The reply template, or None to leave drafting off.

    A missing or broken template must not stop the scan, because opt-outs
    still have to be honoured, so drafting is simply skipped.
    """
    if not path.exists():
        return None
    try:
        template = load_template(path)
        validate_template(template)
    except ValueError as exc:
        print(f"inbox: reply drafts off, {exc}")
        return None
    return template


def open_reply_template(template: Template, settings) -> Template:
    """The draft for a reply that needs a real answer: a greeting, a hole, a name."""
    name = (settings.from_name or "").split()
    return Template(subject=template.subject, body=(
        "hi {first_name},\n\n[WRITE YOUR ANSWER HERE]\n\nbest,\n\n"
        + (name[0].lower() if name else "")))


def build_reply_draft(template: Template, settings, incoming, first_name: str,
                      company: str) -> EmailMessage:
    """An answer to `incoming`, threaded under it. Saved as a draft, never sent.

    An unknown name or company is left as a visible [Name] or [company] hole,
    since a person reads every draft before it goes anywhere.
    """
    to_name, to_email = parseaddr(incoming.get("From", ""))
    subject, body = template.render({
        "first_name": first_name or "[Name]",
        # The name as stored. greeting_name would cut "Acme Data Co." down to
        # "Acme Data", which is not what the company is called.
        "company": company.strip() or "[company]",
        "original_subject": strip_re_prefix(header_text(incoming.get("Subject", ""))),
        "sender_name": settings.from_name,
        "sender_email": settings.from_email,
    })
    parent = str(incoming.get("Message-ID", "")).strip()
    draft = build_message(subject, body, to_email, header_text(to_name),
                          settings.from_email, settings.from_name,
                          settings.reply_to, in_reply_to=parent)
    if parent:
        chain = str(incoming.get("References", "")).split()
        draft.replace_header("References", " ".join(
            [ref for ref in chain if ref != parent] + [parent]))
    return draft


def special_mailbox(conn, flag: bytes, fallback: str) -> str:
    """A folder found by its special-use flag rather than by name.

    Gmail names these "[Gmail]/Drafts" and "[Gmail]/Sent Mail", and localises
    even that, so the name is looked up rather than assumed.
    """
    try:
        typ, lines = conn.list()
    except imaplib.IMAP4.error:
        return fallback
    for line in (lines or []) if typ == "OK" else []:
        found = LIST_LINE.match(line) if isinstance(line, bytes) else None
        if found and flag in found.group("flags").lower():
            return found.group("name").decode("utf-8", errors="replace").strip()
    return fallback


def drafts_mailbox(conn) -> str:
    return special_mailbox(conn, rb"\drafts", "Drafts")


def sent_mailbox(conn) -> str:
    return special_mailbox(conn, rb"\sent", "Sent")


def spam_mailbox(conn) -> str:
    return special_mailbox(conn, rb"\junk", "[Gmail]/Spam")


def trash_mailbox(conn) -> str:
    return special_mailbox(conn, rb"\trash", "[Gmail]/Trash")


def save_draft(conn, mailbox: str, draft: EmailMessage) -> bool:
    try:
        typ, _ = conn.append(mailbox, r"(\Draft \Seen)",
                             imaplib.Time2Internaldate(time.time()),
                             draft.as_bytes())
    except imaplib.IMAP4.error:
        return False
    return typ == "OK"


def forward_target(settings) -> str:
    """Where a second account's replies go: ALERT_TO, when it is elsewhere."""
    target = (getattr(settings, "alert_to", "") or "").strip()
    own = (settings.from_email or "").strip().lower()
    return target if target and target.lower() != own else ""


def forward_key(message) -> str:
    """One forward per message, however many scans see it."""
    mid = header_text(message.get("Message-ID", "")).strip()
    if mid:
        return mid
    return "|".join(header_text(message.get(h, "")).strip()
                    for h in ("From", "Date", "Subject"))


def build_forward(settings, incoming, to: str) -> EmailMessage:
    """A plain forward of `incoming` to `to`, the original attached whole."""
    sender = header_text(incoming.get("From", ""))
    subject = header_text(incoming.get("Subject", ""))
    head = "\n".join(f"{h}: {header_text(incoming.get(h, ''))}"
                     for h in ("From", "Date", "Subject", "To")
                     if incoming.get(h))
    msg = EmailMessage()
    msg["From"] = settings.from_email
    msg["To"] = to
    msg["Subject"] = f"Fwd: {subject}"
    msg["Reply-To"] = sender
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=settings.from_email.split("@")[-1] or None)
    msg.set_content(
        f"Draft answer saved in {settings.from_email} Drafts.\n\n"
        f"---------- Forwarded message ----------\n{head}\n\n{plain_body(incoming)}\n")
    msg.add_attachment(incoming.as_bytes(), maintype="message", subtype="rfc822",
                       filename="original.eml")
    return msg


def drop_forwards(settings, db, pending: list, result: "InboxScan") -> None:
    """Put each reply, unchanged and unread, straight into the main INBOX."""
    try:
        conn = imaplib.IMAP4_SSL(settings.drop_imap_host or settings.imap_host,
                                 settings.imap_port)
        conn.login(settings.drop_imap_user, settings.drop_imap_pass)
    except Exception as exc:
        print(f"inbox: could not log in to {settings.drop_imap_user}: "
              f"{type(exc).__name__}: {exc}")
        return
    try:
        for key, sender, message in pending:
            # Stamped now, not with its own Date, so one found late sits at
            # the top of the inbox instead of days down.
            stamp = imaplib.Time2Internaldate(time.time())
            try:
                typ, _ = conn.append("INBOX", "", stamp, message.as_bytes())
            except Exception as exc:
                typ = f"{type(exc).__name__}: {exc}"
            if typ == "OK":
                db.log("reply_forward", sender, key[:200])
                result.forwarded.append(sender)
            else:
                print(f"inbox: could not put the reply from {sender} in the main inbox: {typ}")
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def send_forwards(settings, db, pending: list, result: "InboxScan") -> None:
    to = forward_target(settings)
    if not pending or not to:
        return
    if getattr(settings, "drop_imap_user", "") and getattr(settings, "drop_imap_pass", ""):
        drop_forwards(settings, db, pending, result)
        return
    try:
        with make_backend(settings) as backend:
            for key, sender, message in pending:
                sent = backend.send(build_forward(settings, message, to))
                if sent.ok:
                    db.log("reply_forward", sender, key[:200])
                    result.forwarded.append(sender)
                else:
                    print(f"inbox: could not forward the reply from {sender}: {sent.error}")
    except Exception as exc:
        print(f"inbox: could not forward replies to {to}: {type(exc).__name__}: {exc}")


def scan_inbox(settings, db, days: int = 30, limit: int = 500,
               spam: bool = False) -> InboxScan:
    """Classify recent inbox mail against the people we have written to.

    With `spam`, the Spam folder instead. Replies and opt-outs found there
    count exactly as in the inbox, and are moved to the inbox so they get
    read; the rest of Spam is left alone.
    """
    result = InboxScan()
    contacted = {
        row["email"].lower()
        for row in db.conn.execute(
            "SELECT DISTINCT email FROM sends WHERE status IN ('sent', 'sending')"
        )
    }
    # One draft per person. Later messages in the conversation are for a
    # human to answer, and redrafting on every scan would flood Drafts.
    # A draft from before a contact's re-run round does not count: a reply
    # to the second first email is a new conversation.
    drafted = {
        row["ref"]
        for row in db.conn.execute(
            """SELECT e.ref FROM events e LEFT JOIN contacts c ON c.email = e.ref
               WHERE e.kind = 'reply_draft'
                 AND (COALESCE(c.rerun_at, '') = '' OR e.created_at >= c.rerun_at)""")
    }
    forwarded = {
        row["detail"]
        for row in db.conn.execute("SELECT detail FROM events WHERE kind = 'reply_forward'")
    }
    forward = bool(forward_target(settings))
    rescue_from = set(getattr(settings, "rescue_from", ()) or ())
    to_forward: list = []
    reply_template = load_reply_template(settings.reply_template_path)
    mailbox: Optional[str] = None
    own_domain = settings.from_email.split("@")[-1] if settings.from_email else ""

    conn = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port)
    try:
        conn.login(settings.imap_user, settings.imap_pass)
        typ, _ = conn.select(spam_mailbox(conn) if spam else "INBOX")
        if typ != "OK":
            return result
        since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
        typ, data = conn.uid("SEARCH", None, f'(SINCE {since})')
        if typ != "OK" or not data or not data[0]:
            return result
        uids = data[0].split()[-limit:]
        rescue: list[bytes] = []
        trash: list[bytes] = []
        for uid in uids:
            typ, payload = conn.uid("FETCH", uid, "(BODY.PEEK[])")
            if typ != "OK" or not payload or not isinstance(payload[0], tuple):
                continue
            raw = payload[0][1].decode("utf-8", errors="replace")
            result.examined += 1
            message = email_lib.message_from_string(raw)
            sender = parseaddr(message.get("From", ""))[1].lower()
            subject = str(message.get("Subject", ""))

            if is_bounce(sender, subject):
                if is_delay_notice(raw):
                    continue
                hard = is_hard_bounce(raw)
                ours = False
                for addr in extract_bounced_addresses(raw, own_domain):
                    ours = ours or addr in contacted
                    # Each scan rereads every notice still in the inbox, so
                    # one already recorded must not be logged again.
                    row = db.find_contact_by_email(addr)
                    if row is None or row["status"] == BOUNCED:
                        continue
                    db.suppress(addr, "hard bounce" if hard else "soft bounce")
                    db.conn.execute(
                        "UPDATE contacts SET status = ? WHERE email = ?",
                        (BOUNCED, addr),
                    )
                    db.conn.commit()
                    db.log("bounce", addr, "hard" if hard else "soft")
                    result.bounced.append((addr, hard))
                if ours:
                    trash.append(uid)
                continue

            if (spam and sender in rescue_from
                    and sender != settings.from_email.lower()):
                rescue.append(uid)
                result.rescued.append(sender)
                continue

            if sender in contacted:
                row = db.find_contact_by_email(sender)
                who = sender
            else:
                # Someone answering in a thread we started from an address we
                # never wrote to: a CEO replying for the git@ or applications@
                # mailbox. Missing these left the company open to a bump after
                # it had already said no.
                if sender == settings.from_email.lower():
                    continue
                row = db.contact_for_thread(
                    header_text(message.get("In-Reply-To", "")).split()
                    + header_text(message.get("References", "")).split())
                if row is None:
                    # A colleague writing fresh from the company's own domain
                    # to say stop. Only a refusal counts here, never mailing
                    # lists, and never a free-mail host anyone can write from.
                    row = _colleague_refusal(db, sender, message)
                    if row is None:
                        # An unsubscribe we cannot place still counts: block
                        # the address and say so, since whoever was mailed
                        # may be under another one.
                        if is_unsubscribe_click(message) and not db.is_suppressed(sender):
                            db.suppress(sender, "opt-out reply")
                            db.log("opt_out_unmatched", sender, subject[:120])
                            print(f"inbox: {sender} unsubscribed but was never mailed "
                                  "at that address; suppress the one they were mailed at")
                        continue
                    if not db.is_suppressed(sender):
                        db.suppress(sender, "opt-out reply")
                    if not db.is_suppressed(row["email"]):
                        db.suppress(row["email"], "opt-out reply")
                        db.log("opt_out", row["email"], f"via {sender}: {subject[:100]}")
                        result.opted_out.append(row["email"])
                    continue
                who = row["email"]

            if spam and not is_auto_reply(message):
                rescue.append(uid)
                result.rescued.append(sender)

            refusal = is_refusal(message)
            if (forward and not refusal and not is_auto_reply(message)
                    and not NO_REPLY_SENDER.search(sender.split("@")[0])):
                key = forward_key(message)
                if key[:200] not in forwarded:
                    forwarded.add(key[:200])
                    to_forward.append((key, sender, message))

            if refusal:
                if not db.is_suppressed(who):
                    db.suppress(who, "opt-out reply")
                    db.log("opt_out", who, subject[:120])
                    result.opted_out.append(who)
            else:
                if row is not None and row["status"] != REPLIED:
                    db.set_contact_status(row["id"], REPLIED)
                    db.log("reply", who, subject[:120])
                    result.replied.append(who)
                if not is_auto_reply(message) and not NO_REPLY_SENDER.search(
                        sender.split("@")[0]):
                    record_rerun_verdict(db, who, message)

            # Checked under both addresses: chat@ answering the note sent to
            # gina@ is logged as chat@, so checking only gina@ redrafted it
            # on every scan.
            if (reply_template is None or refusal or who in drafted
                    or sender in drafted or is_auto_reply(message)):
                continue
            company = (db.get_company(row["company_id"])
                       if row is not None and row["company_id"] else None)
            company_name = company["name"] if company is not None else ""
            draft = build_reply_draft(
                open_reply_template(reply_template, settings)
                if needs_answer(plain_body(message)) else reply_template,
                settings, message,
                reply_first_name(row["first_name"] if row is not None else "",
                                 message.get("From", ""),
                                 same_person=sender == who.lower(),
                                 body=plain_body(message), company=company_name),
                company_name,
            )
            if mailbox is None:
                mailbox = drafts_mailbox(conn)
            if save_draft(conn, mailbox, draft):
                drafted.update((sender, who))
                db.log("reply_draft", sender, subject[:120])
                result.drafted.append(sender)
            else:
                print(f"inbox: could not save a reply draft for {sender} to {mailbox}")
        for uid in rescue:
            typ, _ = conn.uid("MOVE", uid, "INBOX")
            if typ == "OK":
                db.log("spam_rescue", "", uid.decode())
            else:
                print(f"inbox: could not move spam message {uid.decode()} to the inbox")
        bin_ = trash_mailbox(conn) if trash else ""
        for uid in trash:
            typ, _ = conn.uid("MOVE", uid, bin_)
            if typ == "OK":
                result.trashed += 1
            else:
                print(f"inbox: could not move bounce notice {uid.decode()} to {bin_}")
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    send_forwards(settings, db, to_forward, result)
    return result
