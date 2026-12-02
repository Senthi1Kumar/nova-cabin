import asyncio
import json

import httpx

from cabin.agents.lc.search import CostLedger, SearchClient
from cabin.agents.lc.search.base import tavily_country


class Cfg:
    def __init__(self, **kw):
        self.kw = kw

    def get(self, name, default=""):
        return self.kw.get(name, default)


def _client(handler, ledger=None, **cfg):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    led = ledger or CostLedger(1.0)
    return SearchClient(Cfg(**cfg), http, led, retry_cap=0.0, poll_interval=0.0, poll_limit=0.05), led


def _run(coro):
    return asyncio.run(coro)


TAV = {"TAVILY_API_KEY": "t", "EXA_API_KEY": "e"}


def test_tavily_hits_have_urls_and_content():
    seen = {}

    def h(req):
        seen["body"] = json.loads(req.content)
        seen["auth"] = req.headers["authorization"]
        return httpx.Response(200, json={"results": [
            {"url": f"https://a{i}.com", "title": "A", "content": "snip", "raw_content": "full " * 1000,
             "published_date": "2026-01-01"} for i in range(3)]})
    c, _ = _client(h, **TAV)
    hits = _run(c.search("ev range", k=3))
    assert hits[0].url == "https://a0.com" and hits[0].provider == "tavily" and len(hits[0].content) <= 3000
    assert seen["body"]["search_depth"] == "basic" and seen["auth"] == "Bearer t"


def test_hits_without_url_dropped():
    c, _ = _client(lambda r: httpx.Response(200, json={"results": [
        {"url": "", "title": "x", "content": "y"}, {"title": "z", "content": "q"},
        {"url": "https://ok.com", "title": "ok", "content": "c"}]}), **TAV)
    assert [h.url for h in _run(c.search("q"))] == ["https://ok.com"]


def test_failover_tavily_432_to_exa():
    def h(req):
        if "tavily" in req.url.host:
            return httpx.Response(432, json={})
        assert req.headers["x-api-key"] == "e"
        return httpx.Response(200, json={"results": [
            {"url": "https://e.com", "title": "E", "text": "body", "publishedDate": "2026"}]})
    c, led = _client(h, **TAV)
    hits = _run(c.search("q"))
    assert hits[0].provider == "exa" and hits[0].content == "body"
    assert led.spent == 0.005


def test_429_retry_once():
    calls = []

    def h(req):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"results": [{"url": f"https://a{i}.com", "title": "A", "content": "c"} for i in range(3)]})
    c, _ = _client(h, **TAV)
    assert _run(c.search("q"))[0].provider == "tavily" and len(calls) == 2


def test_extract_reports_failed_urls():
    def h(req):
        return httpx.Response(200, json={"results": [{"url": "https://a.com", "raw_content": "text"}],
                                         "failed_results": [{"url": "https://b.com", "error": "x"}]})
    c, _ = _client(h, **TAV)
    pages = _run(c.extract(["https://a.com", "https://b.com"], "q"))
    assert [p.url for p in pages] == ["https://a.com"]
    assert c.failed_urls == ["https://b.com"]


def test_ledger_counts_credits():
    def h(req):
        return httpx.Response(200, json={"results": [{"url": f"https://a{i}.com", "title": "A", "content": "c"} for i in range(3)]})
    c, led = _client(h, SEARCH_BILLING="paid", **TAV)
    _run(c.search("q"))
    assert abs(led.spent - 0.008) < 1e-9 and not led.over()
    small = CostLedger(0.01)
    small.add(0.016, "x")
    assert small.over() and small.left == 0


def test_keyless_keenable_header():
    seen = []

    def h(req):
        seen.append(req)
        return httpx.Response(200, json={"results": [{"url": "https://k.com", "title": "K", "snippet": "s"}]})
    c, led = _client(h)
    hits = _run(c.search("q"))
    assert hits[0].provider == "keenable" and hits[0].content == "s"
    assert seen[0].url.path == "/v1/search/public" and seen[0].headers["x-keenable-title"] == "nova-cabin"
    assert led.spent == 0
    c2, _ = _client(h, KEENABLE_API_KEY="k")
    _run(c2.search("q"))
    assert seen[-1].url.path == "/v1/search" and seen[-1].headers["x-api-key"] == "k"


def test_delegate_exa_agent_polls_and_returns_structured():
    state = {"n": 0}

    def h(req):
        if req.method == "POST":
            return httpx.Response(200, json={"id": "run1"})
        state["n"] += 1
        if state["n"] < 2:
            return httpx.Response(200, json={"status": "running"})
        return httpx.Response(200, json={"status": "completed", "output": {"structured": {"a": 1}, "grounding": []},
                                         "costDollars": {"total": 0.03}})
    c, led = _client(h, **TAV)
    c.poll_limit = 5.0
    out = _run(c.delegate("q", {"type": "object"}))
    assert out["structured"] == {"a": 1} and out["provider"] == "exa" and abs(led.spent - 0.03) < 1e-9


def test_country_mapping():
    assert tavily_country("IN") == "india" and tavily_country("us") == "united states"
    assert tavily_country("ZZ") == "" and tavily_country("") == ""


def _hit(u="https://a.com"):
    return {"results": [{"url": u, "title": "A", "content": "c"}]}


def test_over_cap_ledger_skips_paid_providers():
    hosts = []

    def h(req):
        hosts.append(req.url.host)
        return httpx.Response(200, json={"results": [{"url": "https://k.com", "title": "K", "snippet": "s"}]})
    c, led = _client(h, ledger=CostLedger(0.001), **TAV)
    led.add(0.01, "x")
    assert _run(c.search("q"))[0].provider == "keenable"
    _run(c.extract(["https://a.com"], "q"))
    assert not any("tavily" in x or "exa" in x for x in hosts)


def test_delegate_skipped_when_ledger_short():
    hosts = []
    c, _ = _client(lambda r: hosts.append(1) or httpx.Response(200, json={}), ledger=CostLedger(0.02), **TAV)
    assert _run(c.delegate("q", {})) == {} and not hosts


def test_odd_response_shapes_do_not_crash():
    shapes = [
        {"results": ["junk", 3, None, {"url": "https://a.com", "title": None, "content": 5, "raw_content": ["x"]}]},
        [{"url": "https://l.com", "title": "L", "snippet": "s"}],
        {"results": "nope"},
    ]
    for s in shapes:
        c, _ = _client(lambda r, s=s: httpx.Response(200, json=s), **TAV)
        _run(c.search("q"))
        _run(c.extract(["https://a.com"], "q"))
        _run(c.map_site("https://a.com", ""))
        _run(c.crawl_site("https://a.com", ""))


def test_string_credits_and_cost_do_not_crash():
    def h(req):
        if req.method == "POST" and "tavily" in req.url.host:
            return httpx.Response(200, json={"request_id": "r"})
        return httpx.Response(200, json={"status": "completed", "usage": {"credits": "5"}, "content": "x"})
    c, led = _client(h, TAVILY_API_KEY="t")
    c.poll_limit = 5
    assert _run(c.delegate("q", {}))["provider"] == "tavily"
    assert abs(led.spent - 0.04) < 1e-9


def test_page_content_and_urls_capped():
    seen = {}

    def h(req):
        seen["n"] = len(json.loads(req.content)["urls"])
        return httpx.Response(200, json={"results": [{"url": "https://a.com", "raw_content": "x" * 20000}]})
    c, led = _client(h, **TAV)
    pages = _run(c.extract([f"https://a.com/{i}" for i in range(30)], "q"))
    assert len(pages[0].content) == 6000 and seen["n"] == 20
    assert abs(led.spent - 0.008 * 4) < 1e-9


def test_delegate_deadline_bounds_total_time_and_bills_exa_run():
    import time

    async def h(req):
        await asyncio.sleep(0.15)
        if req.method == "POST":
            return httpx.Response(200, json={"id": "r"})
        return httpx.Response(200, json={"status": "running"})
    http = httpx.AsyncClient(transport=httpx.MockTransport(h))
    led = CostLedger(1.0)
    c = SearchClient(Cfg(**TAV), http, led, poll_interval=0.05, poll_limit=0.4)
    t = time.monotonic()
    assert _run(c.delegate("q", {})) == {}
    assert time.monotonic() - t < 1.0
    assert abs(led.spent - 0.025) < 1e-9


def test_delegate_cancel_propagates():
    async def h(req):
        await asyncio.sleep(10)

    async def go():
        http = httpx.AsyncClient(transport=httpx.MockTransport(h))
        c = SearchClient(Cfg(**TAV), http, CostLedger(1.0))
        t = asyncio.create_task(c.delegate("q", {}))
        await asyncio.sleep(0.05)
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            return True
        return False
    assert _run(go())


def test_empty_results_fail_over():
    def h(req):
        if "tavily" in req.url.host:
            return httpx.Response(200, json={"results": [{"url": "", "title": "x"}]})
        return httpx.Response(200, json={"results": [{"url": "https://e.com", "title": "E", "text": "b"}]})
    c, _ = _client(h, **TAV)
    assert _run(c.search("q"))[0].provider == "exa"

    def h2(req):
        if "tavily" in req.url.host:
            return httpx.Response(200, json={"results": []})
        return httpx.Response(200, json={"results": [{"url": "https://e.com", "text": "b"}]})
    c, _ = _client(h2, **TAV)
    assert _run(c.extract(["https://e.com"]))[0].provider == "exa"


def test_long_retry_after_fails_over_without_waiting():
    calls = []

    def h(req):
        calls.append(req.url.host)
        if "tavily" in req.url.host:
            return httpx.Response(429, headers={"Retry-After": "30"})
        return httpx.Response(200, json={"results": [{"url": "https://e.com", "title": "E", "text": "b"}]})
    http = httpx.AsyncClient(transport=httpx.MockTransport(h))
    c = SearchClient(Cfg(**TAV), http, CostLedger(1.0))
    import time
    t = time.monotonic()
    assert _run(c.search("q"))[0].provider == "exa"
    assert time.monotonic() - t < 1 and calls.count("api.tavily.com") == 1
    assert c.degraded == ["tavily"]


def test_country_accepts_english_names():
    assert tavily_country("India") == "india" and tavily_country("united states") == "united states"


def _tav_hits(n, host="a"):
    return {"results": [{"url": f"https://{host}{i}.com", "title": "T", "content": "c"} for i in range(n)]}


def test_free_billing_adds_no_dollars_and_counts_credits():
    c, led = _client(lambda r: httpx.Response(200, json=_tav_hits(5)),
                     ledger=CostLedger(1.0, credits_cap=40), SEARCH_BILLING="free", **TAV)
    _run(c.search("q"))
    assert led.spent == 0 and led.credits == 1 and not led.credits_over()
    led.add_credits(50, "x")
    assert led.credits_over()


def test_credit_budget_skips_paid_providers_keeps_keenable():
    hosts = []

    def h(req):
        hosts.append(req.url.host)
        return httpx.Response(200, json={"results": [{"url": "https://k.com", "title": "K", "snippet": "s"}]})
    led = CostLedger(1.0, credits_cap=2)
    led.add_credits(2, "x")
    c, _ = _client(h, ledger=led, SEARCH_BILLING="free", **TAV)
    assert _run(c.search("q"))[0].provider == "keenable"
    assert not any("tavily" in x or "exa" in x for x in hosts)


def test_basic_first_advanced_retry_when_thin():
    depths = []

    def h(req):
        b = json.loads(req.content)
        depths.append(b["search_depth"])
        return httpx.Response(200, json=_tav_hits(1 if b["search_depth"] == "basic" else 4))
    c, led = _client(h, ledger=CostLedger(1.0, credits_cap=40), SEARCH_BILLING="free", **TAV)
    assert len(_run(c.search("q"))) == 4
    assert depths == ["basic", "advanced"] and led.credits == 3
    depths.clear()
    c2, led2 = _client(lambda r: (depths.append(json.loads(r.content)["search_depth"]),
                                  httpx.Response(200, json=_tav_hits(5)))[1],
                       ledger=CostLedger(1.0, credits_cap=40), SEARCH_BILLING="free", **TAV)
    _run(c2.search("q"))
    assert depths == ["basic"] and led2.credits == 1


def test_prefer_and_exclude_domains_sent_and_filtered():
    seen = {}

    def h(req):
        seen["tavily"] = json.loads(req.content)
        return httpx.Response(200, json={"results": [
            {"url": "https://www.youtube.com/watch?v=1", "title": "Y", "content": "c"},
            {"url": "https://a.gov.in/x", "title": "G", "content": "c"},
            {"url": "https://b.com/x", "title": "B", "content": "c"},
            {"url": "https://c.com/x", "title": "C", "content": "c"}]})
    c, _ = _client(h, SEARCH_BILLING="free", **TAV)
    hits = _run(c.search("q", country="IN"))
    b = seen["tavily"]
    assert b["include_domains"] == ["gov.in", "nic.in"] and b["include_domains_mode"] == "prefer"
    assert "youtube.com" in b["exclude_domains"]
    assert all("youtube" not in h.url for h in hits) and len(hits) == 3

    def he(req):
        if "tavily" in req.url.host:
            return httpx.Response(432, json={})
        seen["exa"] = json.loads(req.content)
        return httpx.Response(200, json={"results": [{"url": "https://reddit.com/r", "text": "t"},
                                                     {"url": "https://e.com", "text": "t"}]})
    c, _ = _client(he, SEARCH_BILLING="free", **TAV)
    hits = _run(c.search("q"))
    assert "reddit.com" in seen["exa"]["excludeDomains"] and [h.url for h in hits] == ["https://e.com"]
    c, _ = _client(h, RESEARCH_PREFER_DOMAINS="x.org", RESEARCH_EXCLUDE_DOMAINS="none", **TAV)
    _run(c.search("q", country="IN"))
    assert seen["tavily"]["include_domains"] == ["x.org"] and "exclude_domains" not in seen["tavily"]


def test_paid_billing_unchanged():
    c, led = _client(lambda r: httpx.Response(200, json=_tav_hits(5)), SEARCH_BILLING="paid", **TAV)
    _run(c.search("q"))
    assert abs(led.spent - 0.008) < 1e-9 and led.credits == 0


def test_advanced_retry_skipped_when_credits_cannot_afford_it():
    depths = []

    def h(req):
        depths.append(json.loads(req.content)["search_depth"])
        return httpx.Response(200, json={"results": [{"url": "https://a.com", "title": "A", "content": "c"}]})
    led = CostLedger(1.0, credits_cap=2.0, billing="free")
    c, _ = _client(h, ledger=led, **TAV)
    assert len(_run(c.search("q", k=3))) == 1
    assert depths == ["basic"]

    depths.clear()
    c, _ = _client(h, ledger=CostLedger(1.0, credits_cap=40.0, billing="free"), **TAV)
    _run(c.search("q", k=3))
    assert depths == ["basic", "advanced"]
