"""Typed records passed between pipeline stages."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# Company.status
NEW = "new"
ENRICHED = "enriched"
NO_CONTACTS = "no_contacts"
SKIPPED = "skipped"

# Contact.status
PENDING = "pending"
QUEUED = "queued"
SENT = "sent"
REPLIED = "replied"
BOUNCED = "bounced"
SUPPRESSED = "suppressed"

# Contact.verify_status
UNVERIFIED = "unverified"
VERIFIED = "verified"          # mailbox confirmed by SMTP RCPT
CATCHALL = "catchall"          # domain accepts everything; cannot confirm
UNDELIVERABLE = "undeliverable"
NO_MX = "no_mx"


# Contact.provenance: how the address was come by. On a catch-all domain the
# SMTP probe proves nothing, so this is the only evidence the address is real.
PROV_HN_POST = "hn_post"                      # the person posted it on HN
PROV_FOUNDER_PUBLISHED = "founder_published"  # published, local part fits a named founder
PROV_GIT_COMMIT = "git_commit"                # commit address that fits a listed founder
PROV_GIT_UNMATCHED = "git_commit_unmatched"   # commit address of nobody the company lists
PROV_HOUSE_PATTERN = "house_pattern"          # founder name + convention proven on the domain
PROV_SITE = "site_unattributed"               # published on the site, tied to nobody
PROV_GUESS = "guess"                          # a permutation of a founder's name
PROV_GUESS_RETRY = "guess_retry"              # the next permutation, after a guess bounced
PROV_APOLLO = "apollo"                        # from an Apollo export; see apollo.py
# Sources good enough to send to on a catch-all domain: the person published
# the address, or it is on a commit and belongs to somebody the company lists.
# On the main account's first 1,361 people these bounced 1 in 148. Across both
# accounts a commit address of nobody listed bounced 24 in 208 (people leave,
# their commits stay) and a house pattern 15 in 99. Neither drew a reply on
# main, so both are out, which would have cut its bounces from 4.0% to 1.2%.
TRUSTED_PROVENANCE = frozenset({
    PROV_HN_POST, PROV_FOUNDER_PUBLISHED, PROV_GIT_COMMIT,
})
# The strongest of those: the person wrote the address down themselves.
# What is left of catch-all sending when the bounce rate climbs (0 bounces
# in 49 so far); inferred addresses go first. See Settings.catchall_provenance.
SELF_PUBLISHED = frozenset({PROV_HN_POST, PROV_FOUNDER_PUBLISHED})


def deliverable(verify_status: str, provenance: str) -> bool:
    """Mail goes only to a mailbox that accepted an SMTP RCPT, or, on a
    catch-all domain where no probe can tell, to an address from a trusted
    source."""
    if verify_status == VERIFIED:
        return True
    return verify_status == CATCHALL and provenance in TRUSTED_PROVENANCE


# Sending lanes. Each lane is one sending account with its own cap, ramp and
# bounce brake, over one shared database: a person is mailed by one lane at
# most, ever, and a suppression or reply in either closes them for both.
MAIN_LANE = "main"
# The second account. It takes whatever main leaves in the queue, plus the
# addresses only it may send: unprovable guesses on catch-all domains, which
# the main account never risks. See Pipeline._guess_rule.
VOLUME_LANE = "volume"
# Catch-all addresses with no evidence behind them beyond a name and a
# convention, or published on the site but tied to nobody. Reserved for the
# volume lane, where a bad run costs a throwaway account instead of the
# main one.
VOLUME_PROVENANCE = frozenset({PROV_GUESS, PROV_GUESS_RETRY, PROV_APOLLO, PROV_SITE})
# The two that are permutations of a name, which is what a retry works from.
GUESS_PROVENANCE = frozenset({PROV_GUESS, PROV_GUESS_RETRY})
# Addresses tried per person: the first guess, and one retry after it
# hard-bounces. A bounce proves only that one convention is wrong there, so a
# second try is worth one more bounce; a third would be spraying.
GUESS_ATTEMPTS = 2


def volume_tier(verify_status: str, provenance: str) -> bool:
    """An address only the volume lane's guess tier may send."""
    return verify_status == CATCHALL and provenance in VOLUME_PROVENANCE


def lane_deliverable(verify_status: str, provenance: str,
                     reserved_for: str = "", lane: str = MAIN_LANE) -> bool:
    """deliverable(), seen from one lane.

    A contact reserved for a lane goes from that lane only. The volume lane
    may also send its own guess tier; every other address faces exactly the
    main gate, whichever account sends it.
    """
    if reserved_for and reserved_for != lane:
        return False
    if deliverable(verify_status, provenance):
        return True
    return (lane == VOLUME_LANE and reserved_for == VOLUME_LANE
            and volume_tier(verify_status, provenance))


# Company.skip_reason. Only the ones the rest of the code has to match on: the
# first is a finding about the domain, the others record a lookup or probe
# that never answered, and telling them apart is what keeps an outage from
# retiring a company for good. See Database.RETRYABLE_SKIPS.
SKIP_NO_MX = "domain has no MX record, cannot receive mail"
SKIP_MX_UNRESOLVED = "MX lookup failed, DNS did not answer"
# Founders were found but no mail server answered a single probe: port 25
# was unreachable, or a configured relay was down. Nothing was learned about
# the addresses.
SKIP_PROBE_UNAVAILABLE = "SMTP probing unavailable, retry when it is back"
# Addresses were found, but no mailbox among them accepted an SMTP RCPT.
SKIP_NOT_VERIFIED = "no verified or trusted address"
# Founders are known, but the domain accepts every address, so no guess at
# theirs can be proved. The volume lane's guess tier reopens these.
SKIP_CATCHALL_UNPROVABLE = "catch-all domain, guesses unprovable"

# Where an address came from, best first.
SRC_SCRAPED = "scraped"        # literally published on the site or YC page
SRC_INFERRED = "inferred"      # built from a founder name plus a domain pattern


@dataclass
class Company:
    name: str
    domain: str
    website: str = ""
    location: str = ""
    industry: str = ""
    one_liner: str = ""
    description: str = ""
    batch: str = ""
    founded_year: Optional[int] = None
    employees: Optional[int] = None
    is_hiring: bool = False
    yc_url: str = ""
    github_org: str = ""
    # Named in config/priority.txt: skips the size and age gates, and sorts
    # ahead of everything else from enrichment onward.
    priority: int = 0
    # Evidence that it hires interns, an intern_source.InternPost or None.
    intern: Optional[object] = None
    source: str = "yc"
    status: str = NEW
    skip_reason: str = ""
    id: Optional[int] = None


@dataclass
class Contact:
    email: str
    company_id: Optional[int] = None
    first_name: str = ""
    last_name: str = ""
    role: str = ""
    bio: str = ""
    linkedin: str = ""
    confidence: int = 0
    source: str = SRC_SCRAPED
    verify_status: str = UNVERIFIED
    verify_detail: str = ""
    status: str = PENDING
    provenance: str = ""
    # The only lane allowed to send to this contact, "" for any.
    lane: str = ""
    id: Optional[int] = None

    @property
    def full_name(self) -> str:
        return " ".join(part for part in (self.first_name, self.last_name) if part)

    @property
    def display_name(self) -> str:
        return self.first_name or self.email.split("@", 1)[0]

    @property
    def domain(self) -> str:
        return self.email.split("@", 1)[1].lower() if "@" in self.email else ""

    @property
    def is_role_account(self) -> bool:
        local = self.email.split("@", 1)[0].lower()
        return local in ROLE_LOCALS


ROLE_LOCALS = {
    "hello", "hi", "info", "contact", "support", "sales", "team", "founders",
    "admin", "help", "careers", "jobs", "press", "hiring", "recruiting",
    "people", "talent", "general", "inquiries", "office",
    # Shared inboxes that read like a person but are not one.
    "join", "apply", "work", "hr", "recruit", "opportunities", "hey",
    "welcome", "reachus", "connect", "email", "mail", "enquiries",
}


@dataclass
class Draft:
    contact_id: int
    subject: str
    body: str
    to_email: str
    to_name: str = ""
    attachments: list[str] = field(default_factory=list)
    id: Optional[int] = None


@dataclass
class SendResult:
    ok: bool
    message_id: str = ""
    error: str = ""
    backend: str = ""
