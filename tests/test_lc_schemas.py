import pytest
from pydantic import ValidationError

from cabin.agents.lc.schemas import (
    Brief,
    Claim,
    ResearchPlan,
    Source,
    Subtopic,
    enforce_status,
    registrable_domain,
)


def _sub(n_queries=1):
    return Subtopic(title="t", queries=["q"] * n_queries)


def _plan(n):
    return ResearchPlan(
        purpose="general", audience_note="a", subtopics=[_sub() for _ in range(n)]
    )


def test_plan_bounds():
    with pytest.raises(ValidationError):
        _plan(2)
    with pytest.raises(ValidationError):
        _plan(6)
    with pytest.raises(ValidationError):
        _sub(4)
    with pytest.raises(ValidationError):
        _sub(0)
    assert len(_plan(3).subtopics) == 3
    assert len(_plan(5).subtopics) == 5


def test_overview_truncates_at_sentence():
    text = " ".join(f"This is sentence number {i} of the overview." for i in range(12))
    assert len(text) > 320
    b = Brief(title="t", overview=text, sections=[], talking_points=[],
              questions_to_ask=[], sources=[])
    assert len(b.overview) <= 320
    assert b.overview.endswith(".")


def test_overview_without_sentence_end_hard_cut():
    b = Brief(title="t", overview="x" * 500, sections=[], talking_points=[],
              questions_to_ask=[], sources=[])
    assert len(b.overview) <= 320


def test_same_site_is_single_source():
    c = Claim(
        text="x",
        sources=[Source(url="https://www.acme.com/a"), Source(url="https://acme.com/b")],
        status="confirmed",
    )
    assert enforce_status(c).status == "single_source"


def test_two_domains_confirm():
    c = Claim(
        text="x",
        sources=[Source(url="https://acme.com/a"), Source(url="https://reuters.com/b")],
        status="single_source",
    )
    assert enforce_status(c).status == "confirmed"
    p = Claim(text="x", sources=[Source(url="https://acme.gov.in/a", primary=True)],
              status="single_source")
    assert enforce_status(p).status == "confirmed"


def test_conflicting_kept():
    c = Claim(text="x", sources=[Source(url="https://a.com/1")], status="conflicting")
    assert enforce_status(c).status == "conflicting"


def test_registrable_domain_cc_tld():
    assert registrable_domain("https://news.bbc.co.uk/x") == "bbc.co.uk"
    assert registrable_domain("https://WWW.Acme.com/a") == "acme.com"
    assert registrable_domain("https://a.b.reuters.com") == "reuters.com"


def test_registrable_domain_never_raises():
    assert registrable_domain("http://[bad") == ""
    assert registrable_domain("") == ""


def test_ip_hosts_distinct():
    assert registrable_domain("http://10.0.0.1/a") == "10.0.0.1"
    assert registrable_domain("http://192.168.0.1/a") == "192.168.0.1"
    assert registrable_domain("http://[::1]/a") == "::1"
    c = Claim(text="x", sources=[Source(url="http://10.0.0.1/a"),
                                 Source(url="http://192.168.0.1/b")])
    assert enforce_status(c).status == "confirmed"


def test_cctld_allowlist():
    assert registrable_domain("https://news.bbc.co.uk/x") == "bbc.co.uk"
    assert registrable_domain("https://shop.bmw.de") == "bmw.de"
    assert registrable_domain("https://www.bmw.de") == "bmw.de"
    assert registrable_domain("https://x.gov.in") == "x.gov.in"
    assert registrable_domain("https://abc.com.au") == "abc.com.au"


def test_primary_needs_domain():
    c = Claim(text="x", sources=[Source(url="http://[bad", primary=True)])
    assert enforce_status(c).status == "single_source"
