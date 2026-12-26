"""Companies that hire interns, found without a model.

Most people who answered said some version of "we have no openings", so the
useful question about a company is whether it takes interns at all. Two public
sources answer it in structured data:

  listings   the SimplifyJobs internship list, one JSON file refreshed daily.
             A company in it has an intern role open now, or had one before.
  YC pages   the job posts embedded in a company's YC page, each with a type.

A listing links to the company's job board, so the domain is read off the board
rather than guessed. Ashby, Lever and Workable state the company's website. A
Greenhouse board does not, but its job texts link to it, and the link counts
when it matches the company's name. A board that gives neither is skipped:
guessing the domain from the name took a minute a company for one in twelve.

The same page says how many jobs are open, which stands in for company size.
On the boards of 80 companies the startups had 1 to 45 and the firms where a
founder will never see a cold email had 54 to 726.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from html import unescape
from typing import Iterable
from urllib.parse import urlparse

from .models import Company
from .priority import squash
from .vc_source import registrable, site_summary

LISTINGS_URL = ("https://raw.githubusercontent.com/SimplifyJobs/"
                "Summer{year}-Internships/dev/.github/scripts/listings.json")

# Company.intern_state, strongest evidence first.
SEASON = "season"    # an intern role for the target summer is open
OPEN = "open"        # an intern role is open, for another term or none named
PAST = "past"        # took interns before, nothing open now
STATES = (SEASON, OPEN, PAST)

# InternPost.visa: whether somebody studying in Canada could take the role.
VISA_OPEN = "open"      # in Canada, or the company sponsors or needs no US visa
VISA_US = "us only"     # the post asks for the right to work in the US

# A post older than this says the company hires interns, not that this role is
# still open. YC posts stay up for years after they are filled.
FRESH_DAYS = 180
# Evidence not seen again for this long is not quoted in an email.
QUOTE_DAYS = 14

BOARD_URL = re.compile(
    r"https?://(?P<host>jobs\.ashbyhq\.com|(?:job-)?boards\.greenhouse\.io|"
    r"jobs\.lever\.co|apply\.workable\.com|ats\.rippling\.com)/(?P<token>[^/?#]+)",
    re.IGNORECASE)
CATEGORIES = re.compile(r"software|ai/ml", re.IGNORECASE)
INTERN = re.compile(r"\bintern(?:s|ship|ships)?\b|\bco-?op\b", re.IGNORECASE)
# Work a first-year programmer could do. "Growth engineer" and "electrical engineer" are not.
CODING = re.compile(
    r"software|\bswe\b|machine learning|\bml\b|\bai\b|full.?stack|back.?end|"
    r"front.?end|developer|data (?:engineer|scien)|platform|infrastructure|"
    r"product engineer|forward deployed|member of technical staff|"
    r"^engineer(?:ing)? intern|research engineer",
    re.IGNORECASE)
NOT_CODING = re.compile(
    r"mechanical|electrical|hardware|mechatronic|thermal|civil|chemical|biolog|"
    r"marketing|growth|sales|\bgtm\b|recruit|finance|account|legal|"
    r"\bph\.?d\b|\bmba\b|master'?s", re.IGNORECASE)
YEAR = re.compile(r"\b(20[2-4]\d)\b")

IN_CANADA = re.compile(
    r"\bcanada\b|,\s*(?:ON|QC|BC|AB|MB|NS|NB|SK)\b", re.IGNORECASE)
VISA_YES = re.compile(r"will sponsor|offers sponsorship|not required", re.IGNORECASE)
VISA_NO = re.compile(r"citizen|visa only|not offer sponsorship", re.IGNORECASE)
US_STATE = re.compile(r",\s*[A-Z]{2}\b")
NORTH_AMERICA = re.compile(
    r"^(?:sf|nyc|la|dc)$|san francisco|new york|\busa\b|united states|canada|"
    r"remote", re.IGNORECASE)
ABROAD = re.compile(
    r"\b(?:uk|united kingdom|london|germany|france|india|singapore|ireland|"
    r"israel|poland|spain|netherlands|switzerland|sweden|australia|japan|"
    r"china|brazil|mexico)\b", re.IGNORECASE)

WORKABLE_API = "https://apply.workable.com/api/v1/accounts/{token}"
GREENHOUSE_API = ("https://boards-api.greenhouse.io/v1/boards/{token}/jobs"
                  "?content=true")
WORKABLE_JOBS = "https://apply.workable.com/api/v1/widget/accounts/{token}"
# More open jobs than this and the company is too big to write to cold.
MAX_OPENINGS = 50
# Postings read per Greenhouse board; the footer repeats in every one.
GREENHOUSE_JOBS = 30
HOST_IN_TEXT = re.compile(r"(?:https?://|@)([a-z0-9][\w.-]*\.[a-z]{2,})", re.IGNORECASE)
ASHBY_SITE = re.compile(r'"publicWebsite"\s*:\s*"([^"]+)"')
HREF = re.compile(r'href="(https?://[^"]+)"', re.IGNORECASE)
# Links on a board that are never the company's own site.
BOARD_HOSTS = re.compile(
    r"lever\.co|employinc\.com|ashbyhq\.com|greenhouse\.io|workable\.com|"
    r"rippling\.com|linkedin\.com|twitter\.com|x\.com|facebook\.com|"
    r"instagram\.com|youtube\.com|google|gstatic|cloudfront|amazonaws|"
    r"googleapis|w3\.org|schema\.org|cookie", re.IGNORECASE)


@dataclass(frozen=True)
class InternPost:
    """The best evidence one company gives that it hires interns."""
    state: str
    role: str
    url: str = ""
    posted: str = ""      # ISO date, "" when the source does not say
    visa: str = ""        # "" when the source does not say

    @property
    def rank(self) -> tuple[int, int, str]:
        """Sorts strongest first with reverse=True."""
        reach = {VISA_OPEN: 1, VISA_US: -1}.get(self.visa, 0)
        return (-STATES.index(self.state), reach, self.posted)


@dataclass
class ListedCompany:
    name: str
    host: str
    token: str
    location: str
    post: InternPost


@dataclass
class InternStats:
    listed: int = 0
    already_known: int = 0
    updated: int = 0
    looked_up: int = 0
    no_site: int = 0
    too_big: int = 0
    dead: int = 0
    added: int = 0


def coding_role(title: str) -> bool:
    return bool(CODING.search(title)) and not NOT_CODING.search(title)


def season_over(title: str, target_year: int) -> bool:
    """A title that names only earlier years, like "Intern, Summer 2026"."""
    years = [int(y) for y in YEAR.findall(title)]
    return bool(years) and max(years) < target_year


def clean_role(title: str) -> str:
    """A job title cut down to the role, for a sentence, or "".

    "Software Engineer Intern - Platform (Summer 2027)" is
    "software engineer intern". Anything left over that is not plainly a
    coding internship gives "", because a half-parsed title in an email is
    worse than no mention of it.
    """
    text = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", unescape(title))
    text = re.split(r"\s[-\u2013\u2014|:]\s|[,;:|]", text)[0]
    text = re.sub(r"\b(?:summer|winter|spring|fall|autumn)\b|\b20\d\d\b", " ",
                  text, flags=re.IGNORECASE)
    text = re.sub(r"\binternships?\b|\binterns\b", "intern", text,
                  flags=re.IGNORECASE)
    text = re.sub(r"\bintern\s*/?\s*co-?op\b", "intern", text, flags=re.IGNORECASE)
    text = " ".join(re.sub(r"\s*/\s*", "/", text).split()).strip(" -/&").lower()
    if not (5 < len(text) <= 45) or not re.fullmatch(r"[a-z][a-z/&+. -]*", text):
        return ""
    if not INTERN.search(text) or not coding_role(text):
        return ""
    # "BIM & VDC AI Automation Intern": two jobs in one title read as pasted.
    if re.search(r"&|\band\b", text):
        return ""
    return "" if text.startswith(("intern", "co-op")) else text


def opening_line(state: str, role: str, checked: str,
                 today: date | None = None) -> str:
    """One true sentence about the company's own intern post, or "".

    Only for a post that is open and was seen in the last QUOTE_DAYS, so
    nobody is told about a role they have already filled.
    """
    if state not in (SEASON, OPEN):
        return ""
    role = clean_role(role)
    try:
        seen = date.fromisoformat((checked or "")[:10])
    except ValueError:
        return ""
    if not role or ((today or date.today()) - seen).days > QUOTE_DAYS:
        return ""
    return f"saw your {role} post."


def mentions_interns(text: str) -> bool:
    """Free text that offers intern places, rather than ruling them out."""
    return bool(INTERN.search(text or "")) and not re.search(
        r"\b(?:no|not|don'?t|cannot|can'?t|unable)\b[^.!?\n]{0,40}\bintern",
        text, re.IGNORECASE)


def in_market(locations: Iterable[str]) -> bool:
    """At least one listed place is in the US or Canada, or none is given."""
    places = [p for p in locations if p]
    return not places or any(
        not ABROAD.search(p) and (NORTH_AMERICA.search(p) or US_STATE.search(p))
        for p in places)


def visa_terms(text: str | None, locations: Iterable[str]) -> str:
    """What a post says about who may work there. "Not required" is read
    first, because YC writes it as "US citizenship/visa not required"."""
    if any(IN_CANADA.search(p) for p in locations) or VISA_YES.search(text or ""):
        return VISA_OPEN
    return VISA_US if VISA_NO.search(text or "") else ""


def _iso(stamp) -> str:
    try:
        return datetime.fromtimestamp(int(stamp), timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def read_listings(payload, target_year: int) -> list[ListedCompany]:
    """One entry per company in the feed, best evidence kept, strongest first."""
    best: dict[tuple[str, str], ListedCompany] = {}
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "")
        board = BOARD_URL.search(str(item.get("url") or ""))
        if (not board or not CATEGORIES.search(str(item.get("category") or ""))
                or not coding_role(title)):
            continue
        # A role only for graduate students is not one a first-year can take.
        degrees = [str(d) for d in item.get("degrees") or []]
        if degrees and not any("bachelor" in d.lower() for d in degrees):
            continue
        locations = [str(p) for p in item.get("locations") or []]
        if not in_market(locations):
            continue
        if not item.get("active") or season_over(title, target_year):
            state = PAST
        elif f"Summer {target_year}" in (item.get("terms") or []):
            state = SEASON
        else:
            state = OPEN
        entry = ListedCompany(
            name=" ".join(str(item.get("company_name") or "").split()),
            host=board["host"].lower(), token=board["token"],
            location=locations[0] if locations else "",
            post=InternPost(state, title, str(item["url"]),
                            _iso(item.get("date_posted")),
                            visa_terms(item.get("sponsorship"), locations)),
        )
        key = (entry.host.replace("job-boards", "boards"), entry.token.lower())
        if entry.name and (key not in best or entry.post.rank > best[key].post.rank):
            best[key] = entry
    return sorted(best.values(), key=lambda e: e.post.rank, reverse=True)


def board_site(html: str, host: str) -> str:
    """The company's own domain as its Ashby or Lever board states it, or ""."""
    if "ashbyhq" in host:
        match = ASHBY_SITE.search(html)
        urls = [match[1].replace("\\/", "/")] if match else []
    elif "lever" in host:
        urls = HREF.findall(html)
    else:
        return ""
    for url in urls:
        netloc = urlparse(url if "//" in url else f"https://{url}").netloc
        if netloc and not BOARD_HOSTS.search(netloc):
            return registrable(netloc)
    return ""


def site_in_jobs(payload, name: str, token: str) -> str:
    """The domain a Greenhouse board's job texts link to most, among those
    that match the company's name, or ""."""
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    text = " ".join(unescape(str(j.get("content") or ""))
                    for j in (jobs or [])[:GREENHOUSE_JOBS] if isinstance(j, dict))
    keys = [squash(name), squash(token)]

    def fits(domain: str) -> bool:
        stem = squash(domain.split(".")[0])
        return len(stem) >= 4 and any(
            k and (k.startswith(stem) or stem.startswith(k)) for k in keys)
    seen = Counter(registrable(h.strip(".-").lower()) for h in HOST_IN_TEXT.findall(text))
    return next((d for d, _ in seen.most_common() if d and fits(d)), "")


def _jobs_in(payload) -> int:
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    return len(jobs) if isinstance(jobs, list) else 0


def read_board(entry: ListedCompany, fetcher) -> tuple[str, int]:
    """(the company's domain, how many jobs are open) off its job board. The
    domain is "" when the board does not give one."""
    if "ashbyhq" in entry.host or "lever" in entry.host:
        html = fetcher.get(f"https://{entry.host}/{entry.token}") or ""
        marker = '"employmentType"' if "ashbyhq" in entry.host else 'class="posting"'
        return board_site(html, entry.host), html.count(marker)
    if "workable" in entry.host:
        account = fetcher.get_json(WORKABLE_API.format(token=entry.token))
        url = str(account.get("url") or "") if isinstance(account, dict) else ""
        netloc = urlparse(url).netloc
        if not netloc or BOARD_HOSTS.search(netloc):
            return "", 0
        return (registrable(netloc),
                _jobs_in(fetcher.get_json(WORKABLE_JOBS.format(token=entry.token))))
    if "greenhouse" in entry.host:
        payload = fetcher.get_json(GREENHOUSE_API.format(token=entry.token))
        return site_in_jobs(payload, entry.name, entry.token), _jobs_in(payload)
    return "", 0


def discover(fetcher, settings, db, ranks, limit: int = 60,
             lookups: int = 120) -> tuple[list[Company], InternStats]:
    """New companies from the listings, and fresh evidence for known ones.

    Each board is resolved to a domain once and remembered, so the nightly
    cost is one download plus the boards never seen before.
    """
    stats = InternStats()
    found: list[Company] = []
    if ranks.max_rank and not ranks.load(getattr(fetcher, "session", None)):
        print("interns: no site ranking available, so big companies cannot be "
              "told apart; adding nothing this run")
        return found, stats
    year = settings.intern_year
    entries = read_listings(fetcher.get_json(LISTINGS_URL.format(year=year)), year)
    stats.listed = len(entries)
    claimed: set[str] = set()
    for entry in entries:
        board = db.board(entry.host, entry.token)
        if board is None:
            if stats.looked_up >= lookups or fetcher.budget.exhausted:
                continue
            stats.looked_up += 1
            board = read_board(entry, fetcher)
            # A fetch refused by an empty budget says nothing about the board.
            if board[0] or not fetcher.budget.exhausted:
                db.remember_board(entry.host, entry.token, *board)
        domain, openings = board
        if not domain:
            stats.no_site += 1
            continue
        if domain in claimed:
            continue
        claimed.add(domain)
        # Before the known check: an open role at a big company already on
        # file must not put it at the front of the queue.
        if openings > MAX_OPENINGS or ranks.is_big(domain):
            stats.too_big += 1
            continue
        if db.company_exists(domain):
            stats.already_known += 1
            stats.updated += db.record_intern_post(domain, entry.post)
            continue
        if len(found) >= limit or fetcher.budget.exhausted:
            continue
        home = fetcher.get(f"https://{domain}")
        if not home:
            stats.dead += 1
            continue
        _, description = site_summary(home, domain)
        found.append(Company(
            name=entry.name[:60], domain=domain, website=f"https://{domain}",
            location=entry.location, one_liner=description[:180],
            description=description[:1200], is_hiring=entry.post.state != PAST,
            source="interns", intern=entry.post,
        ))
        stats.added += 1
    return found, stats


# ------------------------------------------------------- posts on YC pages

_AGE = re.compile(r"(\d+)\s+(minute|hour|day|month|year)", re.IGNORECASE)
_DAYS = {"minute": 0, "hour": 0, "day": 1, "month": 30, "year": 365}


def age_days(text: str | None) -> int | None:
    """Days in YC's relative ages: "9 days", "about 2 months", "over 1 year"."""
    match = _AGE.search(text or "")
    return int(match[1]) * _DAYS[match[2].lower()] if match else None


def best_yc_post(jobs: Iterable[dict], target_year: int,
                 today: date | None = None) -> InternPost | None:
    """The strongest coding internship among a YC page's job posts."""
    today = today or date.today()
    posts: list[InternPost] = []
    for job in jobs:
        title = str(job.get("title") or "")
        if str(job.get("type") or "").lower() != "internship":
            continue
        if str(job.get("role") or "") not in ("eng", "science") or NOT_CODING.search(title):
            continue
        ages = [a for a in (age_days(job.get("createdAt")),
                            age_days(job.get("lastActive"))) if a is not None]
        age = min(ages) if ages else None
        posted = (today - timedelta(days=age)).isoformat() if age is not None else ""
        if age is None or age > FRESH_DAYS or season_over(title, target_year):
            state = PAST
        elif str(target_year) in title and "summer" in title.lower():
            state = SEASON
        else:
            state = OPEN
        path = str(job.get("url") or "")
        posts.append(InternPost(
            state, title,
            f"https://www.ycombinator.com{path}" if path.startswith("/") else path,
            posted, visa_terms(job.get("visa"), [str(job.get("location") or "")])))
    return max(posts, key=lambda p: p.rank, default=None)
