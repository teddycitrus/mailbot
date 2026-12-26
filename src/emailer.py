"""Template rendering, message construction, delivery and bounce handling.

Two backends, one message builder. Every outgoing message has a plain-text
body and says in its own words how to stop it. The List-Unsubscribe header is
off unless UNSUBSCRIBE_HEADER asks for it: mail clients show a mailing-list
banner for it, which is no way to introduce a personal email.

The send window matters as much as the content: sending is refused outside the
configured local hours so a scheduled run that fires late does not deliver at
3am.
"""

from __future__ import annotations

import json
import mimetypes
import random
import re
import smtplib
import ssl
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass
from datetime import datetime, time as dtime, timezone
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid, parseaddr
from pathlib import Path
from string import Formatter
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from .models import SendResult

RESEND_URL = "https://api.resend.com/emails"


# ---------------------------------------------------------------- templates

class _Safe(dict):
    """Missing placeholders render empty instead of raising mid-run."""

    def __missing__(self, key: str) -> str:
        return ""


@dataclass
class Template:
    subject: str
    body: str
    # Every subject line under test, the first included. Empty means one.
    variants: tuple[str, ...] = ()

    @property
    def subjects(self) -> tuple[str, ...]:
        return self.variants or (self.subject,)

    def pick_subject(self, key: str) -> str:
        """The subject under test for one recipient, the same on every render."""
        return self.subjects[zlib.crc32(key.lower().encode("utf-8")) % len(self.subjects)]

    @property
    def placeholders(self) -> set[str]:
        fields = set()
        for text in (*self.subjects, self.body):
            for _, field, _, _ in Formatter().parse(text):
                if field:
                    fields.add(field)
        return fields

    def render(self, context: dict[str, str],
               subject: Optional[str] = None) -> tuple[str, str]:
        safe = _Safe(context)
        subject = Formatter().vformat(subject or self.subject, (), safe).strip()
        body = Formatter().vformat(self.body, (), safe)
        body = re.sub(r"\n{3,}", "\n\n", body).strip() + "\n"
        # "CrossBar, Inc." before the template's own period. Ellipses survive.
        body = re.sub(r"(?<!\.)\.\.(?!\.)", ".", body)
        # "[github](url), {resume_link}" with no resume link set leaves a
        # dangling comma after the last link on the line.
        body = re.sub(r"(\]\([^)\s]+\))[ \t]*,[ \t]*$", r"\1", body, flags=re.M)
        return subject, body


# Everything the pipeline knows how to fill in. Anything else in a template is
# a hole the author forgot to close, and would otherwise ship as blank space.
KNOWN_FIELDS = frozenset({
    "first_name", "full_name", "company", "role", "location", "batch",
    "one_liner", "personal_note", "sender_name", "sender_email", "unsubscribe",
    "original_subject", "resume_link",
})


# The resume travels as a hosted link under the signature whenever RESUME_LINK
# is set; the PDF is attached only when there is no link. A PDF from a stranger
# is a strong spam signal for cold mail, and the two never ship together: Gmail
# renders a Drive link as its own chip beside the attachment, so a message
# carrying both looks like it holds two different resumes.
RESUME_LINK_LABEL = "my resume"


def resume_link_line(url: str) -> str:
    """The signature line offering a hosted resume, or nothing if unconfigured."""
    return f"[{RESUME_LINK_LABEL}]({url})" if url else ""


def has_resume_link(body: str, url: str = "") -> bool:
    return bool(url and url in body) or f"[{RESUME_LINK_LABEL}](" in body


def with_resume_link(body: str, url: str) -> str:
    """Append the hosted link to a body whose attachment did not make it.

    Idempotent, so a body rendered from a template that already carries the
    link is left alone rather than growing a second copy.
    """
    if not url or has_resume_link(body, url):
        return body
    return body.rstrip("\n") + f"\n{resume_link_line(url)}\n"


def with_opt_out(body: str, line: str) -> str:
    """End the body with the opt-out sentence, once.

    Added when the message is built, not only in the template, so a draft
    queued before the line existed carries it too.
    """
    line = (line or "").strip()
    if not line or line in body:
        return body
    return body.rstrip("\n") + f"\n\n{line}\n"


def unsubscribe_header(settings) -> str:
    """The List-Unsubscribe address, or "" when the header is off."""
    if not getattr(settings, "unsubscribe_header", False):
        return ""
    return settings.unsubscribe_mailto


# "Re: " repeated any number of times, as a prefix. str.lstrip("Re: ") looks
# like it does this but strips a character *set*, so it ate the front of any
# subject that merely began with one of those letters: "Research internship"
# came back as "search internship".
RE_PREFIX = re.compile(r"(?i)^\s*(re\s*:\s*)+")


def strip_re_prefix(subject: str) -> str:
    """The subject without its reply prefixes, for rebuilding one."""
    return RE_PREFIX.sub("", subject or "").strip()


UNEDITED_MARKER = re.compile(r"\[[A-Z][A-Z0-9 ,.'-]{3,}\]")


def unedited_markers(text: str) -> list[str]:
    """Bracketed ALL-CAPS holes the author has not filled in yet.

    Queuing these is fine and useful: the draft still shows the real company,
    the real recipient and the real opening line, so it can be previewed. What
    must never happen is one of them going out, which send() enforces.
    """
    return sorted(set(UNEDITED_MARKER.findall(text)))


def validate_template(template: Template,
                      known: frozenset[str] = KNOWN_FIELDS) -> None:
    """Reject placeholders the pipeline cannot fill. Those are author errors."""
    unknown = sorted(template.placeholders - set(known))
    if unknown:
        raise ValueError(
            "template has placeholders the pipeline cannot fill: "
            + ", ".join("{" + u + "}" for u in unknown)
            + ". Replace them with your own text, or use one of: "
            + ", ".join("{" + k + "}" for k in sorted(known))
        )


def load_template(path: str | Path) -> Template:
    """Template file is 'Subject: ...' on line one, blank line, then the body.

    Several 'Subject:' lines in a row put those subjects under test: each
    recipient gets one of them, always the same one.
    """
    return parse_template(Path(path).read_text(encoding="utf-8"), str(path))


def parse_template(text: str, path: str = "template") -> Template:
    """The same rules as load_template, for text that is not in a file yet."""
    lines = text.splitlines()
    if not lines:
        raise ValueError(f"template {path} is empty")
    if not lines[0].lower().startswith("subject:"):
        raise ValueError(
            f"template {path} must start with a 'Subject:' line, got {lines[0][:40]!r}"
        )
    subjects = []
    while lines and lines[0].lower().startswith("subject:"):
        subjects.append(lines.pop(0).split(":", 1)[1].strip())
    body = "\n".join(lines).lstrip("\n")
    if not body.strip():
        raise ValueError(f"template {path} has no body")
    return Template(subject=subjects[0], body=body,
                    variants=tuple(subjects) if len(subjects) > 1 else ())


# ------------------------------------------------------------- send window

def local_now(tz_name: str) -> datetime:
    return datetime.now(ZoneInfo(tz_name))


def local_date(tz_name: str) -> str:
    return local_now(tz_name).date().isoformat()


def _minute(moment: datetime) -> dtime:
    """The clock to the minute. Windows are written in minutes, and timers
    fire a few seconds late, so 10:00:04 must still count as 10:00."""
    return moment.time().replace(second=0, microsecond=0)


def in_send_window(tz_name: str, start: dtime, end: dtime,
                   now: Optional[datetime] = None) -> tuple[bool, str]:
    current = (now or local_now(tz_name))
    clock = _minute(current)
    if current.weekday() >= 5:
        return False, f"weekend ({current:%A})"
    if start <= clock <= end:
        return True, ""
    return False, (
        f"{clock:%H:%M} {tz_name} outside window "
        f"{start:%H:%M}-{end:%H:%M}"
    )


# Where the target companies actually are. Sending at 08:30 Toronto puts an
# email in a San Francisco inbox at 05:30 local, where it is buried by the time
# anyone reads mail. Matching the window to the recipient's own morning is the
# point of this table.
LOCATION_TZ: tuple[tuple[str, str], ...] = (
    ("san francisco", "America/Los_Angeles"),
    ("bay area", "America/Los_Angeles"),
    ("palo alto", "America/Los_Angeles"),
    ("mountain view", "America/Los_Angeles"),
    ("menlo park", "America/Los_Angeles"),
    ("oakland", "America/Los_Angeles"),
    ("berkeley", "America/Los_Angeles"),
    ("los angeles", "America/Los_Angeles"),
    ("san jose", "America/Los_Angeles"),
    ("seattle", "America/Los_Angeles"),
    ("portland", "America/Los_Angeles"),
    ("vancouver", "America/Vancouver"),
    ("denver", "America/Denver"),
    ("austin", "America/Chicago"),
    ("chicago", "America/Chicago"),
    ("new york", "America/New_York"),
    ("brooklyn", "America/New_York"),
    ("manhattan", "America/New_York"),
    ("boston", "America/New_York"),
    ("toronto", "America/Toronto"),
    ("waterloo", "America/Toronto"),
    ("ottawa", "America/Toronto"),
    ("montreal", "America/Toronto"),
    ("london", "Europe/London"),
    ("berlin", "Europe/Berlin"),
    ("paris", "Europe/Paris"),
    ("bangalore", "Asia/Kolkata"),
    ("bengaluru", "Asia/Kolkata"),
    ("singapore", "Asia/Singapore"),
)


def recipient_timezone(location: str, default: str) -> str:
    """Best-effort timezone for a company location string.

    Falls back to the sender's own zone, which keeps behaviour unchanged for
    anywhere the table does not recognise.
    """
    low = (location or "").lower()
    for needle, zone in LOCATION_TZ:
        if needle in low:
            return zone
    return default


# Legal suffixes read badly in a salutation: "Dear Datrics Inc.," is worse
# than "Dear Datrics,". Brand words like AI or Labs are left alone, because
# they are usually part of how the company actually calls itself.
LEGAL_SUFFIX = re.compile(
    r"[,\s]+(inc|llc|ltd|limited|corp|corporation|co|gmbh|bv|sa|plc)\.?$",
    re.IGNORECASE,
)


def greeting_name(company: str) -> str:
    """The company as you would address it in a salutation."""
    return LEGAL_SUFFIX.sub("", (company or "").strip()).strip()


def local_window_open(location: str, default_tz: str, start: dtime, end: dtime,
                      now_utc: Optional[datetime] = None) -> tuple[bool, str]:
    """Is it currently inside the send window where the recipient sits?"""
    state = window_state(location, default_tz, start, end, now_utc=now_utc)
    return state.open, state.where


@dataclass(frozen=True)
class WindowState:
    """Where one recipient's send window stands right now.

    `phase` is "open", "later" (opens later today), "closed" (over for
    today) or "weekend". `ticks_left` counts the send ticks still to come
    in an open window, this one included, which is what lets a day's
    allowance be spread evenly over the morning instead of spent at once.
    """
    phase: str
    zone: str
    where: str
    ticks_left: int = 0

    @property
    def open(self) -> bool:
        return self.phase == "open"

    @property
    def today(self) -> bool:
        """Open now, or will be before the day is out."""
        return self.phase in {"open", "later"}


def window_state(location: str, default_tz: str, start: dtime, end: dtime,
                 tick_minutes: int = 15,
                 now_utc: Optional[datetime] = None) -> WindowState:
    zone = recipient_timezone(location, default_tz)
    moment = (now_utc or datetime.now(timezone.utc)).astimezone(ZoneInfo(zone))
    if moment.weekday() >= 5:
        return WindowState("weekend", zone, f"weekend in {zone}")
    clock = _minute(moment)
    if clock < start:
        return WindowState("later", zone, f"{moment:%H:%M} {zone}")
    if clock > end:
        return WindowState("closed", zone, f"{moment:%H:%M} {zone}")
    minutes_left = (end.hour * 60 + end.minute) - (clock.hour * 60 + clock.minute)
    return WindowState("open", zone, zone, minutes_left // max(1, tick_minutes) + 1)


def pace_delay(base_seconds: int) -> float:
    """Jitter the gap so a run does not look metronomic."""
    return max(1.0, base_seconds * random.uniform(0.6, 1.6))


# ------------------------------------------------------ markdown rendering

MD_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")


def md_to_plain(text: str) -> str:
    """Flatten links for the text/plain part: [Eureka](url) -> Eureka (url).

    A bare link whose label already is the URL collapses to just the URL.
    """
    def repl(m: re.Match) -> str:
        label, url = m.group(1), m.group(2)
        return url if label.strip() == url.strip() else f"{label} ({url})"

    return MD_LINK.sub(repl, text)


def _esc(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def md_to_html(text: str) -> str:
    """Render the template as simple HTML, keeping links clickable."""
    out: list[str] = []
    in_list = False
    for raw in text.split("\n"):
        line = raw.rstrip()
        bullet = line.lstrip().startswith("- ")
        if bullet and not in_list:
            out.append("<ul>")
            in_list = True
        elif not bullet and in_list:
            out.append("</ul>")
            in_list = False
        content = line.lstrip()[2:] if bullet else line
        # Escape first, then substitute links so hrefs are not mangled.
        html = MD_LINK.sub(
            lambda m: f'<a href="{m.group(2)}">{m.group(1)}</a>',
            _esc(content),
        )
        if bullet:
            out.append(f"  <li>{html}</li>")
        elif not html.strip():
            out.append("<br>")
        else:
            out.append(f"<div>{html}</div>")
    if in_list:
        out.append("</ul>")
    body = "\n".join(out)
    return (
        '<html><body style="font-family:-apple-system,Segoe UI,Arial,sans-serif;'
        'font-size:14px;line-height:1.5;color:#222">\n' + body + "\n</body></html>"
    )


# ---------------------------------------------------------- message build

def build_message(subject: str, body: str, to_email: str, to_name: str,
                  from_email: str, from_name: str, reply_to: str = "",
                  unsubscribe_mailto: str = "",
                  attachments: Iterable[str | Path] = (),
                  in_reply_to: str = "") -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{from_name} <{from_email}>" if from_name else from_email
    msg["To"] = f"{to_name} <{to_email}>" if to_name else to_email
    msg["Date"] = format_datetime(datetime.now().astimezone())
    msg["Message-ID"] = make_msgid(domain=from_email.split("@")[-1] or None)
    # Only when it differs. A normal mail client adds no Reply-To that repeats
    # From, and no Auto-Submitted either: "no" means the same as leaving it out.
    if reply_to and reply_to.lower() != from_email.lower():
        msg["Reply-To"] = reply_to
    if in_reply_to:
        # Threads the follow-up under the original so it reads as a bump
        # rather than a second cold email.
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    if unsubscribe_mailto:
        # No List-Unsubscribe-Post: RFC 8058 allows it only beside an HTTPS
        # address, and there is no web endpoint here to give one.
        msg["List-Unsubscribe"] = f"<mailto:{unsubscribe_mailto}?subject=unsubscribe>"
    # Plain text is the body every client can read; the HTML alternative keeps
    # the links in the signature clickable.
    msg.set_content(md_to_plain(body))
    msg.add_alternative(md_to_html(body), subtype="html")

    for item in attachments:
        path = Path(item)
        if not path.exists():
            raise FileNotFoundError(f"attachment not found: {path}")
        ctype, _ = mimetypes.guess_type(path.name)
        maintype, _, subtype = (ctype or "application/octet-stream").partition("/")
        msg.add_attachment(
            path.read_bytes(), maintype=maintype, subtype=subtype, filename=path.name
        )
    return msg


def message_for_draft(settings, draft) -> tuple[EmailMessage, str]:
    """Build the message a queued draft row describes.

    Returns the message and a note, which is empty unless the resume PDF had
    gone missing since the draft was queued and the hosted link was used in
    its place. A draft queued with the PDF before RESUME_LINK was set goes out
    with the link instead, so the queue follows the current rule. Raises FileNotFoundError when there is no link to fall back to,
    because a draft that promises a resume and carries neither is not a draft
    worth sending.

    Shared by the two paths that turn a row into mail: the scheduled send, and
    the copy pushed to the Gmail Drafts folder.
    """
    attachments = [a for a in (draft["attachments"] or "").split("|") if a]
    to_name = " ".join(p for p in (draft["first_name"], draft["last_name"]) if p)
    header = unsubscribe_header(settings)
    line = getattr(settings, "opt_out_line", "")
    linked = with_opt_out(with_resume_link(draft["body"], settings.resume_link), line)
    if attachments and settings.resume_link:
        return build_message(
            draft["subject"], linked, draft["email"], to_name,
            settings.from_email, settings.from_name, settings.reply_to, header,
        ), ""
    try:
        return build_message(
            draft["subject"], with_opt_out(draft["body"], line), draft["email"], to_name,
            settings.from_email, settings.from_name, settings.reply_to, header,
            attachments,
        ), ""
    except FileNotFoundError as exc:
        if not settings.resume_link:
            raise
        return build_message(
            draft["subject"], linked, draft["email"], to_name,
            settings.from_email, settings.from_name, settings.reply_to, header,
        ), str(exc)


def draft_defect(draft, settings) -> str:
    """Why this draft must not go out, or "" when it is complete.

    One rule, two callers. The scheduled send checks it as the last thing
    before SMTP; the Gmail mirror checks it before a copy reaches the Drafts
    folder, where a human could send it by hand and never pass the first check
    at all. A draft still showing [BRACKETS], or one that has lost its resume,
    must not be reachable by either route.
    """
    holes = unedited_markers(f"{draft['subject']}\n{draft['body']}")
    if holes:
        return f"unedited template: {', '.join(holes[:2])}"
    # Drafts queued before the queue insisted on a real name still greet the
    # company or a word lifted from the address ("Dear Main,").
    if "first_name" in draft.keys() and not (draft["first_name"] or "").strip():
        return "no person's name"
    attachments = [a for a in (draft["attachments"] or "").split("|") if a]
    # A draft carrying the hosted link instead of the PDF is complete: that is
    # the fallback the queue applies when there is nothing to attach. One or
    # the other must be there, never neither.
    if not attachments and not has_resume_link(draft["body"], settings.resume_link):
        return "no resume attached"
    if any(not Path(a).exists() for a in attachments) and not settings.resume_link:
        return "attachment file is missing"
    return ""


# ------------------------------------------------------------- backends

class SMTPBackend:
    name = "smtp"

    def __init__(self, host: str, port: int, user: str, password: str):
        self.host, self.port, self.user, self.password = host, port, user, password
        self._conn: Optional[smtplib.SMTP] = None

    def __enter__(self) -> "SMTPBackend":
        context = ssl.create_default_context()
        if self.port == 465:
            self._conn = smtplib.SMTP_SSL(self.host, self.port, timeout=30,
                                          context=context)
        else:
            self._conn = smtplib.SMTP(self.host, self.port, timeout=30)
            self._conn.ehlo()
            self._conn.starttls(context=context)
            self._conn.ehlo()
        self._conn.login(self.user, self.password)
        return self

    def __exit__(self, *_exc) -> None:
        if self._conn is not None:
            try:
                self._conn.quit()
            except Exception:
                pass
            self._conn = None

    def send(self, msg: EmailMessage) -> SendResult:
        if self._conn is None:
            return SendResult(False, error="SMTP connection not open", backend=self.name)
        try:
            self._conn.send_message(msg)
            return SendResult(True, message_id=msg["Message-ID"], backend=self.name)
        except smtplib.SMTPRecipientsRefused as exc:
            return SendResult(False, error=f"recipient refused: {exc.recipients}",
                              backend=self.name)
        except Exception as exc:
            return SendResult(False, error=f"{type(exc).__name__}: {exc}",
                              backend=self.name)


class ResendBackend:
    name = "resend"

    def __init__(self, api_key: str):
        self.api_key = api_key

    def __enter__(self) -> "ResendBackend":
        return self

    def __exit__(self, *_exc) -> None:
        return None

    def send(self, msg: EmailMessage) -> SendResult:
        body = msg.get_body(preferencelist=("plain",))
        payload: dict = {
            "from": msg["From"],
            "to": [parseaddr(msg["To"])[1]],
            "subject": msg["Subject"],
            "text": body.get_content() if body else "",
        }
        if msg["Reply-To"]:
            payload["reply_to"] = msg["Reply-To"]
        attachments = []
        for part in msg.iter_attachments():
            import base64
            attachments.append({
                "filename": part.get_filename() or "attachment",
                "content": base64.b64encode(part.get_payload(decode=True)).decode(),
            })
        if attachments:
            payload["attachments"] = attachments

        request = urllib.request.Request(
            RESEND_URL, data=json.dumps(payload).encode(),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as resp:
                data = json.loads(resp.read().decode())
            return SendResult(True, message_id=data.get("id", ""), backend=self.name)
        except urllib.error.HTTPError as exc:
            return SendResult(False, error=f"HTTP {exc.code}: {exc.read()[:200]!r}",
                              backend=self.name)
        except Exception as exc:
            return SendResult(False, error=f"{type(exc).__name__}: {exc}",
                              backend=self.name)


def make_backend(settings):
    if settings.email_backend == "resend":
        return ResendBackend(settings.resend_api_key)
    return SMTPBackend(settings.smtp_host, settings.smtp_port,
                       settings.smtp_user, settings.smtp_pass)


# --------------------------------------------------------------- bounces

HARD_BOUNCE_CODES = ("5.1.1", "5.1.2", "5.1.10", "5.2.1", "5.4.1", "550", "553")
ADDR_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
FAILURE_WORDS = re.compile(
    r"(?i)\b(failed|failure|undelivered|undeliverable|unknown|not found|"
    r"rejected|does not exist|no such user|blocked|refused)\b"
)


def extract_bounced_addresses(raw_message: str, own_domain: str = "") -> set[str]:
    """Pull the failed recipient out of a delivery status notification."""
    found: set[str] = set()
    for match in re.finditer(r"(?i)final-recipient:\s*rfc822;\s*([^\s]+)", raw_message):
        found.add(match.group(1).strip().lower().strip("<>"))
    if not found:
        # No DSN headers, so fall back to prose. The failure wording can sit on
        # either side of the address ("could not deliver to x@y" as well as
        # "x@y: user unknown"), so look in a window around each address.
        for match in ADDR_RE.finditer(raw_message):
            start = max(0, match.start() - 90)
            window = raw_message[start:match.end() + 90].lower()
            if FAILURE_WORDS.search(window):
                found.add(match.group(0).lower())
    if own_domain:
        found = {a for a in found if not a.endswith("@" + own_domain.lower())}
    return {a for a in found if ADDR_RE.match(a)}


DELAY_RE = re.compile(
    r"(?im)^action:\s*delayed\b|^subject:.*\b(?:delay|delayed|still being retried)\b")


def is_delay_notice(raw_message: str) -> bool:
    """A warning that delivery is still being retried, not a failure.

    RFC 3464 marks these "Action: delayed"; Gmail titles them "(Delay)",
    Postfix "Delayed Mail (still being retried)". If the retries run out, a
    separate failure notice follows, and that one is the bounce.
    """
    return bool(DELAY_RE.search(raw_message)) and not re.search(
        r"(?im)^action:\s*failed\b", raw_message)


def is_hard_bounce(raw_message: str) -> bool:
    lowered = raw_message.lower()
    return any(code in lowered for code in HARD_BOUNCE_CODES)
