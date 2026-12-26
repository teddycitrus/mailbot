"""Companies that hire interns: the public list, YC job posts, and the ranking."""

from __future__ import annotations

import html as html_mod
import json
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from src import leadscore
from src.database import Database
from src.intern_source import (
    OPEN, PAST, SEASON, InternPost, best_yc_post, board_site, clean_role,
    VISA_OPEN, VISA_US, discover, in_market, mentions_interns, opening_line,
    read_listings, site_in_jobs, visa_terms,
)
from src.models import CATCHALL, PENDING, Company, Contact
from src.pipeline import Pipeline
from src.scraper import parse_yc_jobs

TODAY = date(2026, 12, 26)
STAMP = int(datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp())


def listing(**over) -> dict:
    return {"company_name": "Acme", "title": "Software Engineer Intern",
            "category": "Software", "active": True, "terms": ["Summer 2027"],
            "url": "https://jobs.ashbyhq.com/acme/123", "locations": ["SF"],
            "date_posted": STAMP, "degrees": [], **over}


# ---------------------------------------------------------------- the feed

def test_an_open_role_for_the_target_summer_is_the_strongest_evidence():
    entry, = read_listings([listing()], 2027)
    assert entry.post == InternPost(SEASON, "Software Engineer Intern",
                                    "https://jobs.ashbyhq.com/acme/123", "2026-12-20")
    assert (entry.host, entry.token) == ("jobs.ashbyhq.com", "acme")


@pytest.mark.parametrize("over,state", [
    ({"terms": ["Winter 2027"]}, OPEN),
    ({"terms": ["N/A"]}, OPEN),
    ({"active": False}, PAST),
    ({"title": "Software Engineer Intern, Summer 2026", "terms": ["N/A"]}, PAST),
])
def test_weaker_evidence_is_labelled_as_such(over, state):
    assert read_listings([listing(**over)], 2027)[0].post.state == state


def test_one_entry_per_company_with_its_best_role_kept():
    rows = [listing(active=False, title="Machine Learning Intern"),
            listing(),
            listing(company_name="Beta", active=False,
                    url="https://jobs.lever.co/beta/1")]
    assert [(e.name, e.post.state) for e in read_listings(rows, 2027)] == [
        ("Acme", SEASON), ("Beta", PAST)]


@pytest.mark.parametrize("over", [
    {"title": "Mechanical Engineering Intern"},
    {"title": "Growth Engineer Intern"},
    {"title": "PhD Machine Learning Intern"},
    {"category": "Hardware"},
    {"degrees": ["Master's", "PhD"]},
    {"locations": ["London, UK"]},
    {"url": "https://nvidia.wd5.myworkdayjobs.com/x/1"},
    {"company_name": ""},
])
def test_roles_that_do_not_fit_are_dropped(over):
    assert read_listings([listing(**over)], 2027) == []


@pytest.mark.parametrize("text,places,terms", [
    ("US citizen/visa only", ["San Francisco, CA, US"], VISA_US),
    ("US citizenship/visa not required", ["San Francisco, CA, US"], VISA_OPEN),
    ("Will sponsor", ["SF"], VISA_OPEN),
    ("Does Not Offer Sponsorship", ["NYC"], VISA_US),
    ("U.S. Citizenship is Required", ["DC"], VISA_US),
    ("US citizen/visa only", ["Toronto, ON, CA"], VISA_OPEN),
    ("Other", ["Montreal, QC, Canada"], VISA_OPEN),
    ("Other", ["Pasadena, CA"], ""),
    (None, [], ""),
])
def test_visa_terms(text, places, terms):
    assert visa_terms(text, places) == terms


def test_of_two_open_roles_the_one_a_foreign_student_can_take_is_kept():
    rows = [listing(sponsorship="Does Not Offer Sponsorship"),
            listing(title="Backend Engineer Intern", locations=["Toronto, ON, Canada"],
                    date_posted=STAMP - 10**6)]
    entry, = read_listings(rows, 2027)
    assert (entry.post.role, entry.post.visa) == ("Backend Engineer Intern", VISA_OPEN)


def test_a_broken_feed_adds_nothing():
    assert read_listings(None, 2027) == []
    assert read_listings(["x", {}, {"title": None, "url": None}], 2027) == []


@pytest.mark.parametrize("places,expected", [
    (["Toronto, ON, Canada"], True), (["NYC"], True), (["Austin, TX"], True),
    (["Remote in USA"], True), ([], True), (["London, UK", "NYC"], True),
    (["London, UK"], False), (["Bengaluru, India"], False),
    (["Remote in UK"], False),
])
def test_market(places, expected):
    assert in_market(places) is expected


# ----------------------------------------------- board to company website

def test_ashby_names_the_company_site():
    page = '{"organization":{"publicWebsite":"https:\\/\\/www.acme.ai\\/"}}'
    assert board_site(page, "jobs.ashbyhq.com") == "acme.ai"


def test_lever_site_is_the_first_link_that_is_not_the_board_itself():
    page = ('<a href="https://jobs.lever.co/acme">jobs</a>'
            '<a href="https://www.linkedin.com/company/acme">in</a>'
            '<a href="https://www.acme.com/careers">Acme</a>')
    assert board_site(page, "jobs.lever.co") == "acme.com"


def test_a_board_that_names_no_site_gives_nothing():
    assert board_site("<html></html>", "jobs.ashbyhq.com") == ""
    assert board_site('<a href="https://acme.com">', "job-boards.greenhouse.io") == ""


def test_greenhouse_site_is_the_link_that_matches_the_name():
    jobs = {"jobs": [{"content": "&lt;a href=&quot;https://www.outlook.com&quot;&gt; "
                                 "https://outlook.com jobs@planet.com"}] * 3}
    assert site_in_jobs(jobs, "Planet Labs", "planetlabs") == "planet.com"
    assert site_in_jobs(jobs, "Acme", "acme") == ""
    assert site_in_jobs(None, "Acme", "acme") == ""


def test_workable_states_the_site(db):
    web = Web(None, {})
    web.get_json = lambda url: (
        [listing(company_name="Geo", url="https://apply.workable.com/geo/j/1")]
        if "Internships" in url else {"url": "https://geo.com/join-our-team"})
    web.pages = {"https://geo.com": "<html></html>"}
    assert [c.domain for c in discover(web, SETTINGS, db, Ranks())[0]] == ["geo.com"]


# ------------------------------------------------------------ YC job posts

def job(**over) -> dict:
    return {"title": "Software Engineering Intern", "type": "Internship",
            "role": "eng", "createdAt": "9 days", "lastActive": None,
            "url": "/companies/acme/jobs/1-intern", **over}


def test_a_recent_yc_internship_is_open():
    post = best_yc_post([job(type="Full-time"), job()], 2027, TODAY)
    assert post == InternPost(OPEN, "Software Engineering Intern",
                              "https://www.ycombinator.com/companies/acme/jobs/1-intern",
                              "2026-12-17")


def test_a_yc_post_naming_the_summer_beats_a_newer_one_that_does_not():
    post = best_yc_post([job(), job(title="Summer 2027 Intern (Any Team)",
                                    createdAt="about 2 months")], 2027, TODAY)
    assert post.state == SEASON and post.posted == "2026-10-27"


@pytest.mark.parametrize("over", [
    {"createdAt": "over 1 year"},
    {"createdAt": None},
    {"title": "Software Engineer Intern (Summer 2026)"},
])
def test_an_old_yc_post_only_says_they_took_interns(over):
    assert best_yc_post([job(**over)], 2027, TODAY).state == PAST


def test_recent_activity_keeps_an_old_yc_post_open():
    post = best_yc_post([job(createdAt="about 1 year", lastActive="about 22 hours")],
                        2027, TODAY)
    assert post.state == OPEN


def test_yc_internships_that_are_not_programming_are_ignored():
    assert best_yc_post([job(role="marketing"),
                         job(title="Electrical Engineering Intern")], 2027, TODAY) is None


def yc_page(jobs) -> str:
    data = html_mod.escape(json.dumps({"props": {"jobPostings": jobs}}))
    return f'<div data-page="{data}"></div>'


def test_yc_jobs_are_read_from_the_embedded_json():
    assert parse_yc_jobs(yc_page([job()]))[0]["type"] == "Internship"
    assert parse_yc_jobs(yc_page([])) == []


def test_an_unreadable_yc_page_is_not_a_page_without_jobs():
    assert parse_yc_jobs("<html>blocked</html>") is None


# ------------------------------------------------- what goes in the email

@pytest.mark.parametrize("title,role", [
    ("Software Engineer Intern - Platform (Summer 2027)", "software engineer intern"),
    ("Summer 2027 Machine Learning Internship", "machine learning intern"),
    ("AI/ML Engineer Intern", "ai/ml engineer intern"),
    ("Software Engineering Co-op, Fall", "software engineering co-op"),
    ("Platform Engineer Intern / Co-op", "platform engineer intern"),
    ("Computer Vision / Applied AI Intern", "computer vision/applied ai intern"),
    ("Thermal Engineering Intern", ""),
    ("BIM & VDC AI Automation Intern", ""),
    ("Clear Outcomes and Data Science Intern", ""),
    ("Summer 2027 Intern (Any Team)", ""),
    ("Intern", ""),
    ("Founding Engineer", ""),
    ("Growth Engineer Intern", ""),
    ("named interns in its HN hiring post", ""),
])
def test_clean_role(title, role):
    assert clean_role(title) == role


def test_the_line_names_a_post_seen_lately():
    line = opening_line(OPEN, "Software Engineer Intern", "2026-12-20", TODAY)
    assert line == "saw your software engineer intern post."


@pytest.mark.parametrize("state,checked", [
    (PAST, "2026-12-26"), ("", "2026-12-26"), (SEASON, "2026-12-01"),
    (SEASON, ""), (SEASON, "soon"),
])
def test_no_line_about_a_role_that_may_be_gone(state, checked):
    assert opening_line(state, "Software Engineer Intern", checked, TODAY) == ""


def test_text_that_rules_interns_out_is_not_an_offer():
    assert mentions_interns("Acme | Engineers and INTERNS | SF")
    assert not mentions_interns("Sorry, we cannot take interns this year")
    assert not mentions_interns("Work on our internal tools, international team")


# ---------------------------------------------------------------- database

@pytest.fixture()
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    yield database
    database.close()


def state_of(db, domain):
    row = db.conn.execute("SELECT * FROM companies WHERE domain = ?",
                          (domain,)).fetchone()
    return row["intern_state"], row["intern_url"], row["intern_checked"]


def test_a_new_company_keeps_the_evidence_it_was_found_by(db):
    db.upsert_company(Company(name="Acme", domain="acme.ai",
                              intern=InternPost(SEASON, "SWE Intern", "u1")))
    assert state_of(db, "acme.ai")[:2] == (SEASON, "u1")


def test_a_stale_post_elsewhere_does_not_hide_an_open_one(db):
    db.upsert_company(Company(name="Acme", domain="acme.ai"))
    assert db.record_intern_post("acme.ai", InternPost(SEASON, "SWE Intern", "list"),
                                 "2026-12-20") == 1
    assert db.record_intern_post("acme.ai", InternPost(PAST, "Old Intern", "yc"),
                                 "2026-12-26") == 0
    assert state_of(db, "acme.ai") == (SEASON, "list", "2026-12-20")
    # The same post closing is news, and so is anything once the evidence ages.
    db.record_intern_post("acme.ai", InternPost(PAST, "SWE Intern", "list"), "2026-12-26")
    assert state_of(db, "acme.ai")[0] == PAST


def test_a_post_taken_down_stops_counting_as_open(db):
    cid = db.upsert_company(Company(name="Acme", domain="acme.ai"))
    db.record_intern_post("acme.ai", InternPost(OPEN, "SWE Intern", "https://yc/1"))
    db.intern_post_gone(cid, "https://other/")
    assert state_of(db, "acme.ai")[0] == OPEN
    db.intern_post_gone(cid, "https://yc/")
    assert state_of(db, "acme.ai")[0] == PAST


def test_a_board_is_looked_up_once(db):
    assert db.board("jobs.lever.co", "Acme") is None
    db.remember_board("jobs.lever.co", "acme", "acme.com", 7)
    db.remember_board("jobs.lever.co", "ghost", "")
    assert db.board("jobs.lever.co", "Acme") == ("acme.com", 7)
    assert db.board("jobs.lever.co", "ghost") == ("", 0)
    db.conn.execute("UPDATE job_boards SET checked_at = '2020-01-01'")
    assert db.board("jobs.lever.co", "ghost") is None
    assert db.board("jobs.lever.co", "acme") == ("acme.com", 7)


def test_companies_hiring_interns_are_enriched_and_drafted_first(db):
    big = db.upsert_company(Company(name="Big", domain="big.ai", employees=150,
                                    is_hiring=True))
    tiny = db.upsert_company(Company(name="Tiny", domain="tiny.ai", employees=3,
                                     batch="Fall 2026"))
    hires = db.upsert_company(Company(name="Hires", domain="hires.ai",
                                      intern=InternPost(SEASON, "SWE Intern", "u")))
    for cid, domain in ((big, "big.ai"), (tiny, "tiny.ai"), (hires, "hires.ai")):
        db.upsert_contact(Contact(email=f"ana@{domain}", company_id=cid,
                                  first_name="Ana", status=PENDING))
    assert db.rescore() == 3 and db.rescore() == 0
    assert [r["name"] for r in db.companies_by_status("new")] == ["Hires", "Tiny", "Big"]
    assert [r["email"] for r in db.contacts_by_status(PENDING)] == [
        "ana@hires.ai", "ana@tiny.ai", "ana@big.ai"]


def test_old_commit_addresses_of_nobody_listed_lose_their_trust(tmp_path):
    path = tmp_path / "t.db"
    db = Database(path)
    cid = db.upsert_company(Company(name="Acme", domain="acme.ai"))
    for email, role in (("cto@acme.ai", "CTO"), ("gone@acme.ai", "")):
        db.upsert_contact(Contact(email=email, company_id=cid, role=role,
                                  verify_status=CATCHALL, provenance="git_commit"))
    db.close()
    db = Database(path)
    kept = dict(db.conn.execute("SELECT email, provenance FROM contacts").fetchall())
    assert kept == {"cto@acme.ai": "git_commit", "gone@acme.ai": "git_commit_unmatched"}
    db.close()


# ----------------------------------------------------------------- the run

class Web:
    """Serves the feed and pages from a dict and counts what was fetched."""

    def __init__(self, feed, pages):
        self.feed, self.pages, self.fetched = feed, pages, []
        self.budget = SimpleNamespace(exhausted=False)

    def get_json(self, _url):
        return self.feed

    def get(self, url, respect_robots=True):
        self.fetched.append(url)
        return self.pages.get(url)


class Ranks:
    max_rank = 100

    def load(self, _session=None):
        return True

    def is_big(self, domain):
        return domain == "huge.com"


FEED = [listing(),
        listing(company_name="Huge", url="https://jobs.lever.co/huge/1"),
        listing(company_name="Known", url="https://jobs.ashbyhq.com/known/1"),
        listing(company_name="Ghost", url="https://jobs.ashbyhq.com/ghost/1")]
PAGES = {
    "https://jobs.ashbyhq.com/acme": '"publicWebsite":"https://acme.ai"',
    "https://jobs.lever.co/huge": '<a href="https://huge.com">',
    "https://jobs.ashbyhq.com/known": '"publicWebsite":"https://known.dev"',
    "https://jobs.ashbyhq.com/ghost": "<html></html>",
    "https://acme.ai": '<meta name="description" content="Robots for bakeries">',
}
SETTINGS = SimpleNamespace(intern_year=2027)


def test_a_run_adds_new_companies_and_updates_known_ones(db):
    db.upsert_company(Company(name="Known", domain="known.dev"))
    web = Web(FEED, PAGES)
    found, stats = discover(web, SETTINGS, db, Ranks())
    assert [(c.name, c.domain, c.source, c.intern.state) for c in found] == [
        ("Acme", "acme.ai", "interns", SEASON)]
    assert found[0].one_liner == "Robots for bakeries"
    assert (stats.too_big, stats.no_site, stats.updated) == (1, 1, 1)
    assert state_of(db, "known.dev")[0] == SEASON


def test_a_big_company_on_file_is_not_moved_up(db):
    db.upsert_company(Company(name="Huge", domain="huge.com"))
    discover(Web(FEED, PAGES), SETTINGS, db, Ranks())
    assert state_of(db, "huge.com")[0] == ""


def test_boards_already_traced_cost_nothing_the_next_night(db):
    first = Web(FEED, PAGES)
    for company in discover(first, SETTINGS, db, Ranks())[0]:
        db.upsert_company(company)
    second = Web(FEED, PAGES)
    found, stats = discover(second, SETTINGS, db, Ranks())
    assert found == [] and stats.looked_up == 0
    assert not [u for u in second.fetched if "jobs." in u]


def test_a_board_full_of_jobs_is_a_company_too_big_to_write_to(db):
    pages = dict(PAGES)
    pages["https://jobs.ashbyhq.com/acme"] += '"employmentType"' * 51
    found, stats = discover(Web([listing()], pages), SETTINGS, db, Ranks())
    assert found == [] and stats.too_big == 1
    # Known the next night too, without reading the board again.
    again = Web([listing()], pages)
    assert discover(again, SETTINGS, db, Ranks())[0] == [] and again.fetched == []


def test_lookups_are_capped_per_night(db):
    web = Web(FEED, PAGES)
    _, stats = discover(web, SETTINGS, db, Ranks(), lookups=1)
    assert stats.looked_up == 1


def test_nothing_is_added_without_the_big_company_filter(db):
    ranks = Ranks()
    ranks.load = lambda _session=None: False
    web = Web(FEED, PAGES)
    assert discover(web, SETTINGS, db, ranks)[0] == [] and web.fetched == []


def bot(db, pages):
    obj = object.__new__(Pipeline)
    obj.db, obj.settings = db, SETTINGS
    obj.fetcher = Web([], pages)
    return obj


def test_yc_pages_are_re_read_longest_unread_first(db, capsys):
    for name in ("a", "b"):
        db.upsert_company(Company(name=name, domain=f"{name}.ai",
                                  yc_url=f"https://yc/{name}"))
    pages = {"https://yc/a": yc_page([job()]), "https://yc/b": yc_page([])}
    runner = bot(db, pages)
    assert runner.yc_jobs(limit=1) == 0 and runner.fetcher.fetched == ["https://yc/b"]
    assert runner.yc_jobs(limit=1) == 1 and runner.fetcher.fetched[-1] == "https://yc/a"
    assert state_of(db, "a.ai")[0] == OPEN


def test_leads_split_the_unwritten_from_the_unanswered(db, capsys):
    for name, employees in (("New", 3), ("Mailed", 4), ("Answered", 5)):
        cid = db.upsert_company(Company(
            name=name, domain=f"{name.lower()}.ai", employees=employees,
            intern=InternPost(SEASON, "Software Engineer Intern", f"https://j/{name}")))
        contact = db.upsert_contact(Contact(
            email=f"ana@{name.lower()}.ai", company_id=cid, first_name="Ana",
            status="replied" if name == "Answered" else PENDING))
        if name != "New":
            db.conn.execute(
                "INSERT INTO sends (contact_id, email, status, sent_at, local_date) "
                "VALUES (?, ?, 'sent', '2026-12-01', '2026-12-01')",
                (contact, f"ana@{name.lower()}.ai"))
    bot(db, {}).leads()
    fresh, mailed = capsys.readouterr().out.split("Already mailed once")
    assert "Not written to yet: 1" in fresh and "ana@new.ai" in fresh
    assert "ana@mailed.ai" in mailed and "answered.ai" not in mailed


# ------------------------------------------------------------- the ranking

def test_the_score_follows_the_counts_it_was_built_on():
    base = leadscore.score(25, "Winter 2022", "")
    assert base == 0.0
    assert leadscore.score(2, "Winter 2022", "") > base
    assert leadscore.score(150, "Winter 2022", "") < base
    assert leadscore.score(25, "Fall 2025", "") > base
    assert leadscore.score(None, None, None) == 0.0


def test_visa_terms_only_matter_where_there_is_a_role():
    assert (leadscore.score(3, "", OPEN, VISA_OPEN) > leadscore.score(3, "", OPEN)
            > leadscore.score(3, "", OPEN, VISA_US))
    assert leadscore.score(3, "", "", VISA_US) == leadscore.score(3, "", "")


def test_an_open_intern_role_outranks_size_and_batch_together():
    assert (leadscore.score(25, "", OPEN) > leadscore.score(2, "Fall 2026", "")
            > leadscore.score(25, "", PAST) > 0)
