"""Company discovery and contact enrichment, entirely on free sources.

Discovery reads the YC OSS mirror of the public Y Combinator directory, which
is a daily-refreshed JSON feed with no key and no quota. It carries everything
the target filter needs: location, team size, batch (a proxy for age), active
status, hiring flag, and a description we reuse for personalisation.

Enrichment then does two things per company: read the public YC page for
founder names, roles and bios, and crawl a few pages of the company site for
any address it publishes. Guessed addresses are only ever trusted when the
domain actually rejects unknown recipients; see verifier.py for why.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlparse

from .models import (
    CATCHALL, Company, Contact, PENDING, SKIP_CATCHALL_UNPROVABLE,
    SKIP_MX_UNRESOLVED, SKIP_NO_MX, PROV_FOUNDER_PUBLISHED, PROV_GIT_COMMIT,
    PROV_GUESS, PROV_HOUSE_PATTERN, PROV_SITE, SKIP_PROBE_UNAVAILABLE,
    SRC_INFERRED, SRC_SCRAPED, UNVERIFIED, VOLUME_LANE, deliverable,
)
from . import patterns
from .github_source import find_org_for
from .patterns import apply_pattern
from .scraper import Fetcher, Person, extract_emails, parse_yc_founders, scrape_site
from .verifier import Verifier, is_never_send, is_role_account

YC_TAG_URL = "https://yc-oss.github.io/api/tags/{tag}.json"
# Every YC company, read instead of the AI tags when YC_ALL_TAGS is on.
YC_ALL_URL = "https://yc-oss.github.io/api/companies/all.json"

# A first-name guess on a catch-all domain proves nothing, so it ranks under
# every sendable address the company has. Below MIN_CONFIDENCE on purpose:
# the main lane never sends it, and the volume lane judges it by its own
# bounce brake instead (see lanes.guess_hold).
GUESS_CONFIDENCE = 40

# Tags on the YC feed that mean "this is an ML/AI company".
AI_TAGS = (
    "ai", "artificial-intelligence", "machine-learning", "ml", "deep-learning",
    "generative-ai", "conversational-ai", "reinforcement-learning",
    "ai-assistant", "aiops",
)

BATCH_YEAR = re.compile(r"(\d{4})")

# Team size we most want to reach: big enough to be hiring, small enough that
# a founder still reads their own inbox.
IDEAL_TEAM = 25


def domain_from_url(url: str) -> str:
    try:
        netloc = urlparse(url if url.startswith("http") else "https://" + url).netloc
    except Exception:
        return ""
    return netloc.replace("www.", "").lower().strip()


def batch_year(batch: str) -> int:
    match = BATCH_YEAR.search(batch or "")
    return int(match.group(1)) if match else 0


# Season ordering within a year, so Fall 2026 outranks Winter 2026.
BATCH_SEASONS = {"winter": 0, "spring": 1, "summer": 2, "fall": 3}


def batch_recency(batch: str) -> float:
    """How recently this company was funded, as a sortable number.

    A YC batch is a funding event: every company in it took the standard cheque
    on joining. That makes batch date the one recent-funding signal available
    for free and without name matching, which is where SEC Form D lookups fall
    down. Higher is more recent.
    """
    year = batch_year(batch)
    if not year:
        return 0.0
    season = next((v for k, v in BATCH_SEASONS.items()
                   if k in (batch or "").lower()), 0)
    return year + season / 4.0


def size_fit(team: int | None) -> float:
    """How likely a team of this size is to actually take on an intern.

    Under about eight people there is usually no capacity to supervise one;
    past roughly eighty the founder is behind a recruiting process. The middle
    is where a cold note reaches someone who can say yes.
    """
    if not team:
        return 0.0
    if 10 <= team <= 60:
        return 2.0
    if 5 <= team <= 100:
        return 1.0
    if team < 5:
        return -1.0
    return 0.0


def funding_score(record: dict, now_year: int) -> float:
    """Blend recency of funding with whether the company can hire.

    Deliberately a weighted sum rather than a sort by recency then size: money
    that landed last month is worthless if the company is two people who cannot
    supervise anyone. Recency is the strongest single term, not an override.
    """
    recency = batch_recency(record.get("batch", ""))
    if not recency:
        return -10.0
    years_ago = max(0.0, (now_year + 0.75) - recency)
    if years_ago <= 0.5:
        points = 3.0          # funded within roughly the last six months
    elif years_ago <= 1.0:
        points = 2.0
    elif years_ago <= 2.0:
        points = 1.0
    else:
        points = 0.0
    points += size_fit(record.get("team_size"))
    if record.get("isHiring"):
        points += 1.5
    if (record.get("stage") or "").lower() == "early":
        points += 0.5
    # Recency still breaks ties among equally suitable companies.
    return points + recency / 10000.0


@dataclass
class DiscoveryStats:
    fetched: int = 0
    considered: int = 0
    qualified: int = 0
    already_known: int = 0
    added: int = 0


def _matches_location(location: str, targets: tuple[str, ...]) -> str:
    low = (location or "").lower()
    for target in targets:
        if target and target in low:
            return target.title()
    return ""


def qualifies(record: dict, settings, now_year: int,
              priority=None) -> tuple[bool, str]:
    """Apply the target criteria to one raw YC record.

    A company named in the priority list skips the criteria. Every one of them
    is a proxy for "is this place worth writing to", and an explicit naming is
    better evidence than the proxies. The two checks that survive are not
    preferences: a dead company cannot hire, and a company with no website
    gives the enrich stage nothing to work with.
    """
    if record.get("status") != "Active":
        return False, "inactive"
    if not record.get("website"):
        return False, "no website"
    if priority is not None and priority.has(name=record.get("name", ""),
                                             domain=domain_from_url(record["website"])):
        return True, ""
    locations = getattr(settings, "yc_locations", ()) or settings.target_locations
    if not _matches_location(record.get("all_locations", ""), locations):
        return False, "location"
    industries = getattr(settings, "yc_industries", ())
    if industries:
        listed = {record.get("industry") or "", *(record.get("industries") or ())}
        if not {i.lower() for i in listed} & set(industries):
            return False, "industry"
    team = record.get("team_size") or 0
    if not 0 < team <= settings.max_employees:
        return False, f"team_size {team}"
    year = batch_year(record.get("batch", ""))
    if year and now_year - year > settings.max_company_age_years:
        return False, f"batch {year} too old"
    if not year:
        return False, "unknown batch"
    if settings.hiring_only and not record.get("isHiring"):
        return False, "not hiring"
    return True, ""


def discover(fetcher: Fetcher, settings, db, limit: int = 15,
             priority=None) -> tuple[list[Company], DiscoveryStats]:
    """Return up to `limit` qualifying companies not already in the database."""
    stats = DiscoveryStats()
    raw: dict[int, dict] = {}
    urls = ([YC_ALL_URL] if getattr(settings, "yc_all_tags", False)
            else [YC_TAG_URL.format(tag=tag) for tag in AI_TAGS])
    for url in urls:
        payload = fetcher.get_json(url)
        if not payload:
            continue
        stats.fetched += 1
        for record in payload:
            raw[record["id"]] = record

    now_year = datetime.now().year
    found: list[Company] = []
    # Hiring first, then closest to IDEAL_TEAM. A two-person company rarely has
    # a role to fill; a 150-person one rarely has a reachable founder.
    if getattr(settings, "prefer_recently_funded", True):
        # Freshly funded first, then closest to a reachable team size.
        ordered = sorted(
            raw.values(),
            key=lambda r: (-funding_score(r, now_year),
                           abs((r.get("team_size") or 9999) - IDEAL_TEAM)),
        )
    else:
        ordered = sorted(
            raw.values(),
            key=lambda r: (not r.get("isHiring"),
                           abs((r.get("team_size") or 9999) - IDEAL_TEAM)),
        )
    for record in ordered:
        stats.considered += 1
        ok, _reason = qualifies(record, settings, now_year, priority)
        if not ok:
            continue
        stats.qualified += 1
        domain = domain_from_url(record["website"])
        if not domain:
            continue
        # Snapshot before the dedupe skip: growth is only measurable if we keep
        # logging companies we already know about.
        db.record_snapshot(domain, record.get("team_size"))
        if db.company_exists(domain, record.get("url") or ""):
            stats.already_known += 1
            continue
        found.append(Company(
            name=record["name"],
            domain=domain,
            website=record["website"],
            location=record.get("all_locations", "").split(";")[0].strip(),
            industry=record.get("industry", ""),
            one_liner=record.get("one_liner", ""),
            description=(record.get("long_description") or "")[:1200],
            batch=record.get("batch", ""),
            founded_year=batch_year(record.get("batch", "")) or None,
            employees=record.get("team_size"),
            is_hiring=bool(record.get("isHiring")),
            yc_url=record.get("url", ""),
            source="yc",
        ))
        if len(found) >= limit:
            break
    stats.added = len(found)
    return found, stats


# Words a job title is made of. A role line is "<title>, <org>" or "<title> at
# <org>"; the org half is only an org when it is not itself more title.
TITLE_WORDS = frozenset("""
    co founder cofounder founding ceo cto coo cfo cpo cmo cso cro cio chief
    executive technology technical operating financial product marketing
    revenue science scientific medical clinical officer chairman chairwoman
    chair president board member director managing partner vp svp evp head of
    engineering eng architect lead principal and the scientist research design
    operations growth sales business development strategy general counsel staff
    senior software engineer ml ai data platform infrastructure security advisor
    investor investment emeritus interim acting former legal risk user
    experience ux tech people talent finance information
""".split())
TITLE_LEADS = frozenset({"director", "head", "vp", "svp", "evp", "chief", "lead",
                         "principal", "senior", "staff", "president"})
ROLE_AT_ORG = re.compile(r"^\W*(?P<title>[A-Za-z&+/\- ]+?)\s*(?:,|\bat\b|@)\s*(?P<org>[^,@]+?)\W*$")


def _title_words(text: str) -> list[str]:
    return [w for w in re.split(r"[\s&+/\-]+", text.lower()) if w]


def works_elsewhere(person: Person, company: str, domain: str) -> bool:
    """True when the role names an organisation that is not this company.

    Team and testimonial pages list investors, advisors and customers with
    their own employer: "Co-founder & CEO, OpenAI" on an academy's site,
    "CEO, Y Combinator" on a portfolio company's. A guess at this domain for
    one of them is addressed to nobody; on the live data those bounced 42% of
    the time against 9% for every other guess.
    """
    match = ROLE_AT_ORG.match(person.role or "")
    if not match:
        return False
    title, org = _title_words(match["title"]), _title_words(match["org"])
    if not title or not all(w in TITLE_WORDS for w in title):
        return False
    if not org or org[0] in TITLE_LEADS or all(w in TITLE_WORDS for w in org):
        return False
    mine = re.sub(r"[^a-z0-9]", "", f"{company} {domain.split('.')[0]}".lower())
    tokens = [re.sub(r"[^a-z0-9]", "", w) for w in org]
    return not any(len(t) >= 3 and (t in mine or mine in t) for t in tokens)


def role_matches(person: Person, targets: tuple[str, ...]) -> bool:
    blob = f"{person.role} {person.bio}".lower()
    return any(target in blob for target in targets)


@dataclass
class EnrichResult:
    contacts: list[Contact]
    note: str = ""


def _row_get(row, key: str, default: str = "") -> str:
    """Read an optional column from a sqlite3.Row or a plain mapping."""
    try:
        return row[key] or default
    except (IndexError, KeyError, TypeError):
        return default


def published_contacts(published, targeted, commit_names, verifier, settings,
                       company_id) -> list[Contact]:
    """Turn addresses a company or its people printed into contacts."""
    out: list[Contact] = []
    for email in sorted(published):
        if is_role_account(email):
            continue
        verdict = verifier.verify(email, source=SRC_SCRAPED)
        if verdict.confidence <= 0:
            continue
        first, last = _match_person(email, targeted)
        matched_founder = bool(first)
        if not first:
            first, last = _name_from_commit(email, commit_names.get(email, ""))
        provenance = (PROV_GIT_COMMIT if email in commit_names
                      else PROV_FOUNDER_PUBLISHED if matched_founder else PROV_SITE)
        if first:
            # Every address tied to a real name teaches us this domain's
            # convention, which is what makes later guesses cheap and safe.
            patterns.learn(verifier.db, email, first, last, "published")
        # An address we can tie to a named founder beats an anonymous one, so it
        # wins the sort below rather than losing to alphabetical order.
        confidence = verdict.confidence + (5 if first else 0)
        # A published address on a catch-all domain that names nobody is too
        # weak for the main account, but it was printed on the site, so the
        # volume lane takes it instead of it being dropped.
        lane = (VOLUME_LANE if provenance == PROV_SITE and verdict.status == CATCHALL
                and getattr(settings, "volume_guesses", False) else "")
        out.append(Contact(
            email=email, company_id=company_id, first_name=first, last_name=last,
            role=_role_for(first, targeted), source=SRC_SCRAPED,
            verify_status=verdict.status, verify_detail=verdict.detail,
            confidence=min(confidence, 99), status=PENDING,
            bio=_bio_for(first, targeted), provenance=provenance, lane=lane,
        ))
    return out


def harvest_yc_page(company_row, fetcher: Fetcher, verifier: Verifier, settings,
                    known: set[str]) -> list[Contact] | None:
    """Published addresses on a YC page, for companies enriched before it was read.

    Same rules as enrich: role accounts are skipped, an address that names a
    founder is founder_published, anything else is site_unattributed. None
    when the page could not be fetched, so it is tried again.
    """
    html = fetcher.get(company_row["yc_url"], respect_robots=False) if company_row["yc_url"] else ""
    if not html:
        return None
    fresh = {e for e in extract_emails(html, company_row["domain"])
             if not is_never_send(e) and e not in known}
    if not fresh:
        return []
    return published_contacts(fresh, parse_yc_founders(html), {}, verifier, settings,
                              company_row["id"])


RDAP_URL = "https://rdap.org/domain/{domain}"
WAYBACK_URL = "https://web.archive.org/cdx/search/cdx?url={domain}&limit=1&output=json&fl=timestamp"


def _registered_year(fetcher: Fetcher, domain: str) -> int:
    rdap = fetcher.get_json(RDAP_URL.format(domain=domain)) or {}
    year = next((e.get("eventDate", "")[:4] for e in rdap.get("events", []) or []
                 if e.get("eventAction") == "registration"), "")
    return int(year) if year.isdigit() else 0


def _first_capture_year(fetcher: Fetcher, domain: str) -> int:
    capture = fetcher.get_json(WAYBACK_URL.format(domain=domain)) or []
    year = capture[1][0][:4] if len(capture) > 1 and capture[1] else ""
    return int(year) if year.isdigit() else 0


def too_old(company_row, fetcher: Fetcher, settings) -> str:
    """Why a company with no batch or founding year is past the age limit.

    YC and GitHub companies are already gated on age at discovery. VC and HN
    ones carry neither, so their domain stands in: old only when both its
    registration and its first Wayback capture are. Each alone misreads a
    domain bought second-hand (probo.com, registered 1997, is a 2025 company);
    on 80 YC companies of known age, requiring both caught 28 of 30 founded
    before 2017 and misread 4 of 50 founded since 2021. Registration is asked
    first because it answers in a fraction of a second and settles most
    domains; Wayback can take half a minute. Unknown means young. Priority
    companies skip the check like every other criterion.
    """
    limit = getattr(settings, "max_company_age_years", 0)
    if (not limit or not _row_get(company_row, "website")
            or _row_get(company_row, "priority", 0) or _row_get(company_row, "batch")
            or _row_get(company_row, "founded_year", 0)):
        return ""
    now = datetime.now().year
    domain = company_row["domain"]
    registered = _registered_year(fetcher, domain)
    if not registered or now - registered <= limit:
        return ""
    captured = _first_capture_year(fetcher, domain)
    if not captured or now - captured <= limit:
        return ""
    return f"domain dates from {max(registered, captured)}, older than {limit} years"


def enrich_company(company_row, fetcher: Fetcher, verifier: Verifier,
                   settings, github=None) -> EnrichResult:
    """Find up to MAX_CONTACTS_PER_COMPANY reachable people at one company."""
    cap = max(1, getattr(settings, "max_contacts_per_company", 1))
    domain = company_row["domain"]
    company_id = company_row["id"]
    old = too_old(company_row, fetcher, settings)
    if old:
        return EnrichResult([], old)
    contacts: list[Contact] = []
    gh_pattern = ""
    commit_names: dict[str, str] = {}  # address -> commit author name

    # 1. Founder names, roles and bios from the public YC page.
    people: list[Person] = []
    html = ""  # reused below for GitHub org detection, so bind it unconditionally
    if company_row["yc_url"]:
        html = fetcher.get(company_row["yc_url"], respect_robots=False)
        if html:
            people = parse_yc_founders(html)

    # 2. Addresses the company publishes itself. A company with no YC page
    # (VC portfolio, GitHub, HN) has no founder list yet, so the same walk
    # reads founder names off its own about and team pages.
    scrape = scrape_site(fetcher, company_row["website"], domain,
                         want_people=not people)
    # The YC page already fetched above carries the launch post, where
    # founders write "email me at ...". Those are as published as the site's.
    published = {e for e in scrape.emails | extract_emails(html or "", domain)
                 if not is_never_send(e)}
    if not people:
        people = scrape.people
    people = [p for p in people
              if not works_elsewhere(p, company_row["name"], domain)]

    targeted = [p for p in people if role_matches(p, settings.target_roles)] or people
    # Role matches first, then the rest of the team, so a company with one
    # CTO and two other founders still yields more than one person.
    targeted = targeted + [p for p in people if p not in targeted]

    # 2b. Addresses the team published in git commits. These are written by the
    # person, not inferred, so they survive a catch-all domain. The observed
    # naming pattern is reused below when nothing else pans out.
    if github is not None and not github.exhausted:
        # A company discovered through GitHub already knows its org. Rediscovery
        # costs a call and can resolve to a different account with a similar
        # name, so the recorded slug wins when there is one.
        org = _row_get(company_row, "github_org") or find_org_for(
            fetcher, company_row["website"], html=html or "",
            company_name=company_row["name"], client=github)
        if org:
            findings = github.harvest(org, domain)
            gh_pattern = findings.pattern
            commit_names = {e: n for e, n in findings.emails.items()
                            if not is_never_send(e)}
            published |= set(commit_names)

    # 3. A published personal address is the single best outcome.
    contacts.extend(published_contacts(published, targeted, commit_names, verifier,
                                       settings, company_id))

    # 4. Then guess for the rest of the team, but only where a guess is provable.
    # first_verified folds the catch-all test into the same SMTP session, so we
    # deliberately do not pre-check is_catchall here; that would cost an extra
    # connection per company, which is the slowest thing in the pipeline.
    unprobed = False

    def covered(person) -> bool:
        return any(c.first_name == person.first_name
                   and c.last_name == person.last_name for c in contacts)

    def full() -> bool:
        return len(contacts) >= cap

    if not full() and targeted:
        for person in targeted[:max(3, cap)]:
            if full():
                break
            if covered(person):
                continue
            # Ordered by what we have learned: this domain's own convention
            # first, then the corpus-wide ordering. Fewer probes per hit.
            candidates = patterns.ordered_candidates(
                verifier.db, person.first_name, person.last_name, domain)
            if not candidates:
                continue
            found, verdict = verifier.first_verified(candidates, domain)
            if verdict.status == CATCHALL:
                break  # unprovable for everyone at this domain, not just this person
            if not found and verdict.status == UNVERIFIED:
                # No server answered at all, so these guesses were never tested.
                unprobed = True
            if found and found not in {c.email for c in contacts}:
                patterns.learn(verifier.db, found, person.first_name,
                               person.last_name, "verified")
                contacts.append(Contact(
                    email=found, company_id=company_id,
                    first_name=person.first_name, last_name=person.last_name,
                    role=person.role, bio=person.bio, linkedin=person.linkedin,
                    source=SRC_INFERRED, verify_status=verdict.status,
                    verify_detail=verdict.detail, confidence=verdict.confidence,
                    status=PENDING, provenance=PROV_GUESS,
                ))

    # 4b. On a catch-all domain a guess is normally unprovable, but if the
    # team's own commits show the house pattern we are applying observed
    # evidence rather than guessing blindly.
    # Prefer a convention learned from this domain's own confirmed addresses;
    # fall back to whatever the commit history showed this run.
    learned, evidence = patterns.known_pattern(verifier.db, domain)
    house_pattern = learned or gh_pattern
    if (not full() and house_pattern and targeted
            and verifier.is_catchall(domain)):
        for person in targeted:
            if full():
                break
            if covered(person):
                continue
            built = apply_pattern(house_pattern, person.first_name,
                                  person.last_name, domain)
            if (not built or is_never_send(built)
                    or built in {c.email for c in contacts}):
                continue
            contacts.append(Contact(
                email=built, company_id=company_id,
                first_name=person.first_name, last_name=person.last_name,
                role=person.role, bio=person.bio, linkedin=person.linkedin,
                source=SRC_INFERRED, verify_status=CATCHALL,
                verify_detail=(f"built from the {house_pattern} convention observed "
                               f"on {domain}"),
                confidence=75, status=PENDING, provenance=PROV_HOUSE_PATTERN,
            ))

    # 4c. Still short on a catch-all domain: the single most likely address
    # per remaining founder, by this domain's convention if one is known and
    # the corpus-wide ordering otherwise. Unprovable, so reserved for the
    # volume lane and never sent by the main account.
    if (getattr(settings, "volume_guesses", False) and not full() and targeted
            and verifier.is_catchall(domain)):
        taken = {c.email for c in contacts}
        for person in targeted:
            if full():
                break
            if covered(person) or not person.first_name:
                continue
            guess = next(
                (c for c in patterns.ordered_candidates(
                    verifier.db, person.first_name, person.last_name, domain)
                 if c not in taken and not is_never_send(c)
                 and not is_role_account(c)), "")
            if not guess:
                continue
            taken.add(guess)
            contacts.append(Contact(
                email=guess, company_id=company_id,
                first_name=person.first_name, last_name=person.last_name,
                role=person.role, bio=person.bio, linkedin=person.linkedin,
                source=SRC_INFERRED, verify_status=CATCHALL,
                verify_detail=(f"catch-all domain, unprovable guess at "
                               f"{person.first_name}'s address, volume lane only"),
                confidence=GUESS_CONFIDENCE, status=PENDING,
                provenance=PROV_GUESS, lane=VOLUME_LANE,
            ))

    # No shared-inbox fallback: hello@ and founders@ are refused at the send
    # gate, so a company with no person to write to is left without a contact.

    # Sendable first, so they get the cap ahead of anything the gate refuses.
    contacts.sort(key=lambda c: (not deliverable(c.verify_status, c.provenance),
                                 -c.confidence))
    note = "" if contacts else _why_empty(people, published, verifier, domain,
                                          unprobed)
    return EnrichResult(contacts=contacts[:cap], note=note)


def _why_empty(people, published, verifier: Verifier, domain: str,
               unprobed: bool = False) -> str:
    # Check MX first: a domain with no MX cannot receive mail at all, and
    # reporting that as "no pattern accepted" hides the real reason.
    #
    # Only when the resolver answered, though. A lookup that failed is not a
    # fact about the domain, and recording it as one retires the company
    # permanently over a minute of bad DNS.
    host, answered = verifier.mx_lookup(domain)
    if not answered:
        return SKIP_MX_UNRESOLVED
    if not host:
        return SKIP_NO_MX
    # Before the "no candidate accepted" verdict below, which would claim the
    # guesses were refused when in fact nobody was asked.
    if unprobed:
        return SKIP_PROBE_UNAVAILABLE
    if not people and not published:
        return "no founders listed and no published address"
    if people and verifier.is_catchall(domain):
        return SKIP_CATCHALL_UNPROVABLE
    if people:
        return "no candidate address accepted"
    return "no usable address"


def _match_person(email: str, people: list[Person]) -> tuple[str, str]:
    """Tie a published address back to a named founder when the local part fits."""
    local = email.split("@", 1)[0].lower()
    for person in people:
        first = person.first_name.lower()
        last = person.last_name.lower()
        if not first:
            continue
        if local == first or local.startswith(f"{first}.") or (
            last and local in {f"{first}{last}", f"{first}.{last}", f"{first[0]}{last}"}
        ):
            return person.first_name, person.last_name
    return "", ""


def _name_from_commit(email: str, author: str) -> tuple[str, str]:
    """The commit author's name, when it is a full name the address fits.

    The send gate only writes to people whose name we found, and commit
    authors outside the YC founder list were being kept nameless and then
    refused. A single-token author ("jacob17", "bot") is a handle, not a name.
    """
    parts = patterns.name_parts(author, email.split("@", 1)[1].split(".")[0])
    if len(parts) < 2:
        return "", ""
    person = Person(first_name=parts[0].capitalize(), last_name=parts[-1].capitalize())
    return _match_person(email, [person])


def _role_for(first: str, people: list[Person]) -> str:
    for person in people:
        if person.first_name == first and first:
            return person.role
    return ""


def _bio_for(first: str, people: list[Person]) -> str:
    for person in people:
        if person.first_name == first and first:
            return person.bio
    return ""
