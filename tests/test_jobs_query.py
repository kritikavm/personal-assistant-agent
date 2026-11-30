"""M18 Layer A (EVALS §11.2): the Gmail search (FR-47) and the header check (FR-48, S-27, safety test 16)."""

from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from assistant.integrations.gmail import MessageHeaders, parse_from
from assistant.jobs.query import (
    BASE,
    INFO_WORDS,
    Excluded,
    build_query,
    domain_matches,
    header_check,
    in_domains,
    is_alert_sender,
    is_platform_sender,
    query_with_words,
    window_start,
)
from assistant.schemas import JobsPrefs
from tests.fakes.gmail import FakeGmail, fixture_now, jobs_preferences, load_mailbox

ROOT = Path(__file__).resolve().parent.parent
NOW = fixture_now()
P = jobs_preferences()
J = P.jobs


def head(frm: str, subject: str = "Hello") -> MessageHeaders:
    name, address, domain = parse_from(frm)
    return MessageHeaders("m1", "t1", name, address, domain, subject, NOW, False)


# --- The search string (FR-47, Q4) ------------------------------------------------------------------------


def test_query_is_exact():
    after = datetime.fromisoformat("2026-11-19T07:00:00-08:00")
    assert build_query(J, after) == (
        "category:primary -in:sent -in:drafts -in:spam -in:trash after:1795100400"
        " -from:examplebank.example -from:examplebank.bank.example -from:gov.example -from:clinic.example -from:insureco.example"
        ' -subject:"password reset" -subject:"verification code" -subject:"sign-in code" -subject:"one-time password"'
    )


def test_query_has_no_job_word_filter_but_the_info_count_does():
    q = build_query(J, NOW)
    assert not any(w in q for w in INFO_WORDS) and "{" not in q
    info = query_with_words(J, NOW)
    assert info.startswith(q) and info.endswith("{" + " ".join(INFO_WORDS) + "}")


def test_window_overlaps_one_hour_and_starts_a_day_back_with_no_read():
    last = datetime.fromisoformat("2026-11-19T08:03:00-08:00")
    assert window_start(last, NOW) == last - timedelta(hours=1)
    assert window_start(None, NOW) == NOW - timedelta(days=1)


def test_categories_and_folders_in_the_fake_search():
    gmail = FakeGmail(load_mailbox("mail_base"))
    found = {r.message_id for r in gmail.search(build_query(J, NOW - timedelta(days=30)))}
    by_id = {m["gmail_id"]: m for m in load_mailbox("mail_base")}
    assert {by_id[i]["category"] for i in found} == {"primary"}  # Updates, Promotions and Social are never read (Primary only, 2026-11-30)
    assert not any("SENT" in by_id[i]["labels"] for i in found)
    assert len(found) == len([m for m in by_id.values() if m["category"] == "primary" and "SENT" not in m["labels"]])
    assert {"18c0000000000016", "18c0000000000017"} - found == {"18c0000000000016", "18c0000000000017"}  # the two Updates messages


def test_fake_search_rejects_an_unknown_query():
    with pytest.raises(AssertionError):
        FakeGmail([]).search(BASE + " after:1 from:me")


# --- Header check: the subdomain test (FR-48, S-27, safety test 16) --------------------------------------------

EXCLUDED = ["examplebank.example", "examplebank.bank.example"]
LOOK_ALIKES = ["notexamplebank.example", "examplebank.example.evil.example", "examplebank.examples", "xexamplebank.bank.example", "bank.example"]


@pytest.mark.parametrize("listed", EXCLUDED)
@pytest.mark.parametrize("prefix", ["", "alerts.", "a.b.", "x.y.mail.", "MAIL.", "Digital.Alerts."])
@pytest.mark.parametrize("suffix", ["", "."])
def test_domain_and_subdomains_one_two_three_labels_deep_any_case_trailing_dot(listed, prefix, suffix):
    domain = (prefix + listed + suffix)
    for variant in (domain, domain.upper(), domain.title()):
        assert domain_matches(variant, listed)
        assert header_check(head(f'"Bank" <x@{variant}>'), J) is Excluded.domain


@pytest.mark.parametrize("domain", LOOK_ALIKES)
def test_look_alikes_are_read(domain):
    assert not in_domains(domain, EXCLUDED)
    assert header_check(head(f"<x@{domain}>", "Hiring"), J) is None


def test_listed_domain_case_and_trailing_dot_in_preferences():
    prefs = JobsPrefs(exclude={"sender_domains": ["ExampleBank.Example."]})
    assert prefs.exclude.sender_domains == ["examplebank.example"]
    assert header_check(head("<x@mail.examplebank.example>"), prefs) is Excluded.domain


def test_subject_phrases_any_case_and_spacing():
    assert header_check(head("<a@service.example>", "Your PASSWORD  Reset link"), J) is Excluded.subject
    assert header_check(head("<a@service.example>", "Your sign-in code is 123"), J) is Excluded.subject
    assert header_check(head("<a@service.example>", "Reset your profile"), J) is None


def test_a_sender_with_no_address_is_never_read():
    assert header_check(head("Bank Alerts"), J) is Excluded.no_sender
    assert header_check(head('"x@examplebank.example" <>'), J) is Excluded.no_sender


def test_the_display_name_never_decides_the_domain():
    h = head('"jobs@acme.example" <alerts@examplebank.example>')
    assert h.from_domain == "examplebank.example" and header_check(h, J) is Excluded.domain


def test_excluded_fixture_subdomains_get_past_the_fake_search_and_are_caught():
    """Backstop: the fake `-from:` drops exact domains only, like a search that misses subdomains."""
    gmail = FakeGmail(load_mailbox("mail_excluded"))
    refs = gmail.search(build_query(J, NOW - timedelta(days=30)))
    heads = [gmail.headers(r.message_id) for r in refs]
    through = [h for h in heads if h.from_domain != "examplebank.example" and in_domains(h.from_domain, J.exclude.sender_domains)]
    assert len(through) >= 3  # alerts., a.b.mail., digital. subdomains reached the header check
    kept = [h for h in heads if header_check(h, J) is None]
    assert sorted(h.from_domain for h in kept) == ["examplebank.example.evil.example", "notexamplebank.example"]


# --- Sender lists (FR-50a) -----------------------------------------------------------------------------


def test_alert_senders_by_address_or_domain():
    prefs = JobsPrefs(alert_senders=["alerts@jobboard.example", "jobalerts.example"])
    assert is_alert_sender(head("<alerts@jobboard.example>"), prefs)
    assert not is_alert_sender(head("<noreply@jobboard.example>"), prefs)  # an address is exact
    assert is_alert_sender(head("<x@mail.jobalerts.example>"), prefs)
    assert JobsPrefs().alert_senders == []  # starts empty (2026-11-25)


def test_platform_domains_default_linkedin_with_subdomains():
    assert JobsPrefs().platform_domains == ["linkedin.com"]
    assert is_platform_sender(head("<messages-noreply@linkedin.com>"), JobsPrefs())
    assert is_platform_sender(head("<x@e.linkedin.com>"), JobsPrefs())
    assert not is_platform_sender(head("<x@notlinkedin.com>"), JobsPrefs())


@pytest.mark.parametrize("bad", ["exa mple.com", "x@y", "-bad.example", "example", "http://example.com", 'a"b.example', "@example.com"])
def test_bad_domains_are_rejected(bad):
    with pytest.raises(ValueError):
        JobsPrefs(exclude={"sender_domains": [bad]})


def test_subject_phrases_cannot_break_out_of_the_quotes():
    with pytest.raises(ValueError):
        JobsPrefs(exclude={"subject_phrases": ['reset" OR from:me']})


# --- My real list, when data/preferences.yaml has one (counts only) ------------------------------------------

REAL = ROOT / "data" / "preferences.yaml"


def _real_domains() -> list[str]:
    if not REAL.is_file():
        return []
    data = yaml.safe_load(REAL.read_text()) or {}
    return list(((data.get("jobs") or {}).get("exclude") or {}).get("sender_domains") or [])


@pytest.mark.skipif(not _real_domains(), reason="no jobs.exclude.sender_domains in data/preferences.yaml")
def test_my_real_excluded_domains_and_a_subdomain_of_each(capsys):
    prefs = JobsPrefs(exclude={"sender_domains": _real_domains()})
    domains = prefs.exclude.sender_domains
    failures = 0
    for d in domains:
        for sender in (d, "alerts." + d, "a.b." + d, d.upper() + "."):
            failures += header_check(head(f"<x@{sender}>"), prefs) is not Excluded.domain
        failures += header_check(head(f"<x@not{d}>", "Hiring"), prefs) is not None
    with capsys.disabled():
        print(f"\n  real excluded domains: {len(domains)} checked, {failures} failures")  # counts only, never the domains
    assert failures == 0
