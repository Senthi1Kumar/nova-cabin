from __future__ import annotations

import asyncio
import json
import re

import pytest
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import Field

from cabin.agents.base import AgentRequest
from cabin.agents.lc import pipeline as pl
from cabin.agents.lc.pipeline import PipelineUnavailable, ResearchPipeline
from cabin.config import Settings
from tests.lc_fakes import ScriptedChatModel


def _call(name, args, i="c1"):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": i}])


def _plan(*titles):
    return {"purpose": "general", "audience_note": "Driver.",
            "subtopics": [{"title": t, "queries": [t]} for t in titles]}


def _claim(text, urls):
    return {"text": text, "status": "confirmed", "sources": [{"url": u} for u in urls]}


class Planner(ScriptedChatModel):
    pass


class Worker(ScriptedChatModel):
    """Answers by the subtopic named in the prompt; order independent."""
    fail: set = Field(default_factory=set)
    urls: list = Field(default_factory=lambda: ["https://a.com/x", "https://b.org/y"])
    cost: float = 0.0

    def _next(self, messages):
        self.calls.append(list(messages))
        text = " ".join(str(m.content) for m in messages)
        title = re.search(r"Subtopic: (.+)", text).group(1).strip()
        if title in self.fail:
            raise RuntimeError("boom")
        if self.cost:
            Cost.cb.ledger.add(self.cost, "model")
        from langchain_core.outputs import ChatGeneration, ChatResult
        if not any(isinstance(m, ToolMessage) for m in messages):
            msg = _call("search", {"query": title})
        else:
            msg = _call("Findings", {"subtopic": title, "claims": [_claim(f"{title} fact", self.urls)]})
        return ChatResult(generations=[ChatGeneration(message=msg)])


class Cost:
    cb = None


class FakeCb(pl.SpanCallback):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        Cost.cb = self


class Verifier(ScriptedChatModel):
    pass


class Writer(ScriptedChatModel):
    pass


class FakeGate:
    def __init__(self, reply):
        self.reply, self.asked = reply, []

    async def ask(self, question, timeout_s):
        self.asked.append(question)
        return self.reply


class Tools:
    def __init__(self):
        self.ran = []

    async def run(self, name, args):
        self.ran.append(name)
        return {"known": True, "city": "Pune", "region": "MH", "country": "IN"}, None, None


class Engine:
    def __init__(self):
        self.cfg = Settings({"RESEARCH_CONCURRENCY": "1"})
        self.tools = Tools()



@pytest.fixture(autouse=True)
def _skip_claim_vetting(monkeypatch):
    # Placeholder claims in these tests are short and verbless, so the claim checks are bypassed here.
    monkeypatch.setattr(pl, "vet", lambda findings, seen_text, stats=None: findings)

SEEN = ["https://a.com/x", "https://b.org/y", "https://acme.com/a", "https://www.acme.com/b"]


def _search_tool():
    async def search(query: str, runtime: ToolRuntime) -> str:
        """search"""
        runtime.context.seen_urls.update(SEEN)
        runtime.context.seen_text.update(
            {u: "Alpha Beta Gamma fact: insurance covers theft" for u in SEEN})
        return "[]"
    return StructuredTool.from_function(coroutine=search, name="search", description="search")


def _brief_msg():
    return _call("WriterPlan", {"title": "T", "lead_claim_ids": [1],
                                "talking_point_ids": [], "questions_to_ask": []})


def _build(titles, *, gate_reply=None, worker=None, plan_script=None, writer=None):
    planner = Planner(plan_script or [_call("ResearchPlan", _plan(*titles))])
    models = {"planner": planner, "worker": worker or Worker(),
              "verifier": Verifier([_call("Verified", {"findings": []})]),
              "writer": writer or Writer([_brief_msg()])}
    gate = FakeGate(gate_reply)
    eng = Engine()
    p = ResearchPipeline(eng, models=models, tools=[_search_tool()], gate=gate)
    return p, models, gate, eng


def run(p, text="research x"):
    return asyncio.run(p.run(AgentRequest(text)))


def titles_run(worker):
    return {re.search(r"Subtopic: (.+)", " ".join(str(m.content) for m in c)).group(1).strip()
            for c in worker.calls}


def test_happy_path_brief():
    p, models, gate, _ = _build(["Alpha", "Beta", "Gamma"])
    data, overview = run(p)
    assert len(overview) <= 320
    assert data["searches_run"] >= 3 and data["degraded"] is False
    assert data["brief"]["not_covered"] == []
    assert gate.asked and "Alpha, Beta and Gamma" in gate.asked[0]
    assert titles_run(models["worker"]) == {"Alpha", "Beta", "Gamma"}


def test_checkpoint_add():
    p, models, _, _ = _build(["Alpha", "Beta", "Gamma"], gate_reply="add pricing")
    run(p)
    assert "pricing" in titles_run(models["worker"])


def test_checkpoint_drop():
    p, models, _, _ = _build(["History of x", "Beta", "Gamma", "Delta"], gate_reply="drop history")
    run(p)
    assert titles_run(models["worker"]) == {"Beta", "Gamma", "Delta"}


def test_silent_driver_continues():
    p, models, _, _ = _build(["Alpha", "Beta", "Gamma"], gate_reply=None)
    run(p)
    assert titles_run(models["worker"]) == {"Alpha", "Beta", "Gamma"}


def test_one_subtopic_fails():
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], worker=Worker(fail={"Beta"}))
    data, _ = run(p)
    assert data["brief"]["not_covered"] == ["Beta"]


def test_model_confirmed_same_site_downgraded():
    captured = {}

    class W(Writer):
        def _next(self, messages):
            captured["text"] = " ".join(str(m.content) for m in messages)
            return super()._next(messages)

    w = Worker(urls=["https://acme.com/a", "https://www.acme.com/b"])
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], worker=w, writer=W([_brief_msg()]))
    run(p)
    assert "; single_source)" in captured["text"] and "; confirmed)" not in captured["text"]


def test_planner_failure_raises_unavailable():
    p, _, _, _ = _build(["A", "B", "C"], plan_script=[AIMessage(content="no tool")] * 3)
    with pytest.raises(PipelineUnavailable):
        run(p)


def test_local_request_uses_region():
    p, models, _, eng = _build(["Alpha", "Beta", "Gamma"])
    run(p, "tractor prices near me")
    assert "get_current_location" in eng.tools.ran
    assert "Pune" in " ".join(str(m.content) for m in models["planner"].calls[0])


def test_cost_cap_marks_partial(monkeypatch):
    monkeypatch.setattr(pl, "SpanCallback", FakeCb)
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], worker=Worker(cost=0.9))
    data, overview = run(p)
    assert data["degraded"] is True
    assert overview == pl.NO_SOURCES
    assert len(data["brief"]["not_covered"]) >= 1


def test_inflight_budget_stops_parallel_workers(monkeypatch):
    monkeypatch.setattr(pl, "SpanCallback", FakeCb)
    w = Worker(cost=0.9)
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], worker=w)
    p.cfg = Settings({"RESEARCH_CONCURRENCY": "2"})
    data, _ = run(p)
    assert data["degraded"] is True
    assert len(w.calls) == 2          # one model call per first-batch worker, none after the cap passed


def test_report_failure_does_not_break_gather():
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"])

    async def go():
        async def bad(text):
            if text.startswith("Researching"):
                raise RuntimeError("x")
        return await p.run(AgentRequest("research x", progress=bad))

    data, _ = asyncio.run(go())
    assert data["brief"]["not_covered"] == []


def test_sources_only_from_covered(monkeypatch):
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], worker=Worker(fail={"Beta"}))
    data, _ = run(p)
    assert data["brief"]["not_covered"] == ["Beta"]
    assert all(s["url"] for s in data["brief"]["sources"])


def test_here_in_news_is_not_local():
    p, models, _, eng = _build(["Alpha", "Beta", "Gamma"])
    run(p, "what's here in the news about Nvidia")
    assert "get_current_location" in eng.tools.ran
    assert "Pune" not in " ".join(str(m.content) for m in models["planner"].calls[0])


def test_cancel_mid_gather_cancels_workers():
    started = []

    class Slow(Worker):
        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            started.append(1)
            await asyncio.sleep(30)

    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], worker=Slow())

    async def go():
        t = asyncio.create_task(p.run(AgentRequest("research x")))
        while not started:
            await asyncio.sleep(0.01)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(go())


def test_stats_counts():
    w = Worker(urls=["https://acme.com/a", "https://www.acme.com/b"])
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], worker=w)
    data, _ = run(p)
    st = data["stats"]
    assert st["plan_subtopics"] == 3
    assert st["claims"] == {"confirmed": 0, "single_source": 3, "conflicting": 0, "unverified": 0}
    assert st["model_calls"] >= 7 and st["tool_calls"] >= 3


def test_deadline_cuts_slow_workers_and_still_writes(monkeypatch):
    import time
    monkeypatch.setattr(pl, "WRITE_RESERVE_S", 0.4)

    async def search(query: str, runtime: ToolRuntime) -> str:
        """search"""
        runtime.context.seen_urls.update(SEEN)
        if query == "Slow":
            await asyncio.sleep(30)
        return "[]"
    tool = StructuredTool.from_function(coroutine=search, name="search", description="search")
    p = _build(["Alpha", "Beta", "Slow"])[0]
    p._tools = [tool]

    async def go():
        t0 = time.monotonic()
        res = await p.run(AgentRequest("research x"), deadline=time.monotonic() + 1.0)
        return res, time.monotonic() - t0
    (data, _overview), took = asyncio.run(go())
    assert took < 5 and data["degraded"] is True
    assert data["brief"]["not_covered"] == ["Slow"]
    assert len(data["brief"]["sources"]) >= 1


def test_close_open_ends_dangling_spans():
    from cabin.agents.lc.tracing import SpanCallback
    ended = []

    class S:
        def end(self):
            ended.append(1)

        def set_attribute(self, *a):
            pass
    cb = SpanCallback()
    cb._open["a"] = (S(), 0.0)
    cb.close_open()
    assert ended == [1] and not cb._open


def test_vision_model_only_requested_when_configured(monkeypatch):
    seen = []
    monkeypatch.setattr(pl, "make_research_tools", lambda eng, search, vision=None, delegate=False: seen.append(vision) or [])
    p, models, _g, _e = _build(["Alpha", "Beta", "Gamma"])
    p._tools = None
    p._model = lambda role: (_ for _ in ()).throw(AssertionError("vision asked")) if role == "vision" else models[role]
    run(p)
    assert seen == [None]


def test_unseen_url_claim_dropped_and_ledger_is_cost_source():
    w = Worker(urls=["https://invented.example/z"])
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], worker=w)
    data, _ = run(p)
    assert data["brief"]["not_covered"] == ["Alpha", "Beta", "Gamma"]
    assert data["brief"]["sources"] == []
    assert data["brief"]["sections"] == []
    assert data["cost_usd"] == 0.0


def test_worker_without_findings_is_rescued():
    class NoFind(Worker):
        def _next(self, messages):
            from langchain_core.outputs import ChatGeneration, ChatResult
            self.calls.append(list(messages))
            text = " ".join(str(m.content) for m in messages)
            if any(isinstance(m, ToolMessage) for m in messages) and "Tool output" not in text:
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])
            return super()._next(messages)

        def with_structured_output(self, schema, **kw):
            from langchain_core.runnables import RunnableLambda
            return RunnableLambda(lambda msgs: schema(subtopic="x", claims=[
                {"text": "rescued", "sources": [{"url": "https://a.com/x"}]}]))

    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], worker=NoFind())
    data, _ = run(p)
    assert data["brief"]["not_covered"] == []


HONEST = "I couldn't find reliable sources for this, so I won't guess. Want me to try a narrower question?"


def _urlless_search_tool():
    async def search(query: str, runtime: ToolRuntime) -> str:
        """search"""
        return json.dumps([{"title": "A page", "snippet": "Acme raised prices 40 percent", "url": ""}])
    return StructuredTool.from_function(coroutine=search, name="search", description="search")


def test_live_bug_regression_no_urls_no_invented_brief():
    writer = Writer([_brief_msg()])
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], writer=writer)
    p._tools = [_urlless_search_tool()]
    data, overview = run(p)
    assert writer.calls == []
    assert overview == HONEST
    brief = data["brief"]
    assert brief["overview"] == HONEST
    assert brief["sections"] == [] and brief["sources"] == []
    assert brief["talking_points"] == [] and brief["questions_to_ask"] == []
    assert brief["not_covered"] == ["Alpha", "Beta", "Gamma"]
    assert data["degraded"] is True


def _plan_call(overview=(1,), points=(), questions=(), title="T"):
    return _call("WriterPlan", {
        "title": title, "lead_claim_ids": list(overview),
        "talking_point_ids": list(points), "questions_to_ask": list(questions)})


def _run_plan(msg, worker=None):
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], worker=worker or Worker(), writer=Writer([msg]))
    return run(p)


def test_writer_ids_render_claim_text_verbatim():
    msg = _plan_call(overview=(1, 2), points=(3,), questions=("What about pricing?",))
    data, overview = _run_plan(msg)
    brief = data["brief"]
    assert [s["heading"] for s in brief["sections"]] == ["Alpha", "Beta", "Gamma"]
    assert [s["bullets"] for s in brief["sections"]] == [["Alpha fact"], ["Beta fact"], ["Gamma fact"]]
    assert brief["talking_points"] == ["Gamma fact"]
    assert overview == brief["overview"] == "Alpha fact. Beta fact."
    assert brief["questions_to_ask"] == ["What about pricing?"]
    assert {s["url"] for s in brief["sources"]} == {"https://a.com/x", "https://b.org/y"}


def test_unknown_and_duplicate_ids_ignored():
    data, _ = _run_plan(_plan_call(overview=(3, 99), points=(1, 1, 0, -3)))
    brief = data["brief"]
    assert brief["overview"] == "Gamma fact."
    assert brief["talking_points"] == ["Alpha fact"]


def test_sections_follow_plan_order_and_own_claims():
    findings = [pl.Findings(subtopic="Gamma", claims=[_fc("Gamma one is on offer", "https://a.com/x")]),
                pl.Findings(subtopic="Alpha", claims=[_fc("Alpha one is on offer", "https://a.com/x"),
                                                      _fc("Alpha two is on offer", "https://b.org/y")])]
    plan = pl.WriterPlan(title="T", lead_claim_ids=[1], talking_point_ids=[], questions_to_ask=[])
    stats: dict = {}
    brief = pl.render_brief(plan, findings, ["Alpha", "Beta", "Gamma"], "topic", stats)
    assert [s.heading for s in brief.sections] == ["Alpha", "Gamma"]
    assert brief.sections[0].bullets == ["Alpha one is on offer", "Alpha two is on offer"]
    assert [c.text for c in brief.sections[1].claims] == ["Gamma one is on offer"]
    assert brief.sections[0].claims[0].sources[0].url == "https://a.com/x"
    assert "More findings" not in [s.heading for s in brief.sections]
    assert stats["claims_unrendered"] == 0


def test_section_cap_counts_unrendered_and_confidence_from_status():
    many = [_fc(f"Alpha claim number {k} is true", "https://a.com/x") for k in range(8)]
    many[0] = many[0].model_copy(update={"status": "confirmed"})
    plan = pl.WriterPlan(title="T", lead_claim_ids=[1], talking_point_ids=[], questions_to_ask=[])
    stats: dict = {}
    brief = pl.render_brief(plan, [pl.Findings(subtopic="Alpha", claims=many)], ["Alpha"], "t", stats)
    assert len(brief.sections[0].bullets) == 6 and stats["claims_unrendered"] == 2
    assert brief.sections[0].confidence == "high"
    many[1] = many[1].model_copy(update={"status": "conflicting"})
    brief = pl.render_brief(plan, [pl.Findings(subtopic="Alpha", claims=many)], ["Alpha"], "t", {})
    assert brief.sections[0].confidence == "low"


def test_merged_claim_stays_in_kept_subtopic():
    a = pl.Findings(subtopic="Alpha", claims=[_fc("Subsidy is 50 percent on tractors", "https://a.com/x")])
    b = pl.Findings(subtopic="Beta", claims=[_fc("Subsidy is 50 percent on tractors", "https://b.org/y")])
    merged = pl._merge_claims([a, b], [[1, 2]])
    plan = pl.WriterPlan(title="T", lead_claim_ids=[1], talking_point_ids=[], questions_to_ask=[])
    brief = pl.render_brief(plan, [f for f in merged if f.claims], ["Alpha", "Beta"], "t", {})
    assert [s.heading for s in brief.sections] == ["Alpha"]
    assert {s.url for s in brief.sections[0].claims[0].sources} == {"https://a.com/x", "https://b.org/y"}


def test_spoken_overview_word_boundary_200():
    long = " ".join(f"word{k}" for k in range(80))
    plan = pl.WriterPlan(title="T", lead_claim_ids=[1], talking_point_ids=[], questions_to_ask=[])
    brief = pl.render_brief(plan, [pl.Findings(subtopic="Alpha", claims=[_fc(long, "https://a.com/x")])],
                            ["Alpha"], "t", {})
    assert len(brief.spoken) <= 200 and brief.spoken.endswith("\u2026")
    assert brief.spoken[:-1].split()[-1] in long.split()
    two = [_fc("First lead fact is here.", "https://a.com/x"), _fc("Second lead fact is here. More.", "https://a.com/x")]
    plan = pl.WriterPlan(title="T", lead_claim_ids=[1, 2], talking_point_ids=[], questions_to_ask=[])
    brief = pl.render_brief(plan, [pl.Findings(subtopic="Alpha", claims=two)], ["Alpha"], "t", {})
    assert brief.spoken == "First lead fact is here. Second lead fact is here."


def test_talking_points_word_boundary_ellipsis():
    long = " ".join(f"word{k}" for k in range(60))
    plan = pl.WriterPlan(title="T", lead_claim_ids=[1], talking_point_ids=[1], questions_to_ask=[])
    brief = pl.render_brief(plan, [pl.Findings(subtopic="Alpha", claims=[_fc(long, "https://a.com/x")])],
                            ["Alpha"], "t", {})
    tp = brief.talking_points[0]
    assert len(tp) <= 140 and tp.endswith("\u2026") and tp[:-1].split()[-1] in long.split()


def test_driver_directed_questions_dropped():
    msg = _plan_call(questions=("What is your budget?", "Do you think it is fair?", "How is your farm sized?",
                                "What warranty does the dealer give?"))
    data, _ = _run_plan(msg)
    assert data["brief"]["questions_to_ask"] == ["What warranty does the dealer give?"]


def test_title_with_number_falls_back_to_request_and_questions_filtered():
    long_q = "Why " + "x" * 130 + "?"
    msg = _plan_call(title="Top five picks", questions=("Ask now", "Is it twenty percent?", long_q, "Fine?"))
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], writer=Writer([msg]))
    data, _ = run(p, "tractors for farming")
    assert data["brief"]["title"] == "tractors for farming"
    assert data["brief"]["questions_to_ask"] == ["Fine?"]


def test_overlong_single_claim_overview_uses_first_sentence():
    long = "First sentence here. " + "More words " * 60
    class W(Worker):
        def _next(self, messages):
            res = super()._next(messages)
            m = res.generations[0].message
            if m.tool_calls[0]["name"] == "Findings":
                m.tool_calls[0]["args"]["claims"][0]["text"] = long
            return res
    _d, ov = _run_plan(_plan_call(overview=(1,)), W())
    assert ov == "First sentence here."


def test_no_bullets_removed_when_writer_uses_ids():
    data, _ = _run_plan(_plan_call())
    assert data["stats"]["bullets_removed"] == 0
    assert sum(len(s["bullets"]) for s in data["brief"]["sections"]) == 3


def test_no_valid_ids_falls_back_to_claim_overview_with_sources():
    data, overview = _run_plan(_plan_call(overview=(42,)))
    assert overview.startswith("Alpha fact") and data["brief"]["sources"]


def test_writer_output_pii_redacted():
    class W(Worker):
        def _next(self, messages):
            res = super()._next(messages)
            m = res.generations[0].message
            if m.tool_calls[0]["name"] == "Findings":
                m.tool_calls[0]["args"]["claims"][0]["text"] = "Mail jo@example.com or call +91 98765 43210"
            return res
    data, overview = _run_plan(_plan_call(), W())
    blob = json.dumps(data["brief"])
    assert "jo@example.com" not in blob and "98765" not in blob
    assert "jo@example.com" not in overview


def test_writer_input_lists_numbered_claims_with_domains_and_status():
    writer = Writer([_plan_call()])
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], writer=writer)
    run(p)
    payload = " ".join(str(m.content) for m in writer.calls[0])
    assert "[1] Alpha fact (sources: a.com, b.org; " in payload
    assert "[3] Gamma fact" in payload


def test_talking_points_capped_and_digit_questions_dropped():
    data, _ = _run_plan(_plan_call(points=(1, 2, 3), questions=("What about pricing?", "Is it 40 percent?")))
    assert data["brief"]["talking_points"] == ["Alpha fact", "Beta fact", "Gamma fact"]
    assert data["brief"]["questions_to_ask"] == ["What about pricing?"]


def test_phone_regex_scope():
    assert pl.redact_pii("On 2026-11-24 it cost Rs 1,20,000") == "On 2026-11-24 it cost Rs 1,20,000"
    out = pl.redact_pii("call +91 98765 43210 or 9876543210")
    assert "98765" not in out and "9876543210" not in out and out.endswith("3210")


def test_honest_brief_redacted_and_title_capped():
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"])
    p._tools = [_urlless_search_tool()]
    data, _ = run(p, "mail jo@example.com " + "x" * 200)
    assert "jo@example.com" not in data["brief"]["title"]
    assert len(data["brief"]["title"]) <= 80


def test_long_overview_with_pii_never_raises():
    class W(Worker):
        def _next(self, messages):
            res = super()._next(messages)
            m = res.generations[0].message
            if m.tool_calls[0]["name"] == "Findings":
                m.tool_calls[0]["args"]["claims"][0]["text"] = "Alpha fact. " + "jo@example.com " * 40
            return res
    _data, ov = _run_plan(_plan_call(overview=(1,)), W())
    assert len(ov) <= 320 and "jo@example.com" not in ov


SUFFIX = {"Alpha": ": insurance covers theft", "Beta": ": insurance covers theft"}


class _OneUrlWorker(Worker):
    """Each subtopic cites one page; the page comes from a title -> url map."""
    by_title: dict = Field(default_factory=dict)

    def _next(self, messages):
        self.calls.append(list(messages))
        text = " ".join(str(m.content) for m in messages)
        title = re.search(r"Subtopic: (.+)", text).group(1).strip()
        from langchain_core.outputs import ChatGeneration, ChatResult
        if not any(isinstance(m, ToolMessage) for m in messages):
            msg = _call("search", {"query": title})
        else:
            msg = _call("Findings", {"subtopic": title, "claims": [_claim(f"{title} fact{SUFFIX.get(title, '')}", [self.by_title[title]])]})
        return ChatResult(generations=[ChatGeneration(message=msg)])


def _merge_run(merges, verifier_findings=None):
    worker = _OneUrlWorker(by_title={"Alpha": "https://a.com/x", "Beta": "https://b.org/y",
                                     "Gamma": "https://a.com/x"})
    writer = Writer([_plan_call()])
    p, models, _, _ = _build(["Alpha", "Beta", "Gamma"], worker=worker, writer=writer)
    models["verifier"].script[:] = [_call("VerifiedFindings", {"findings": verifier_findings or [], "merges": merges})]
    run(p)
    return " ".join(str(m.content) for m in writer.calls[0])


def test_same_fact_across_subtopics_merges_and_confirms():
    payload = _merge_run([[1, 2]])
    assert "[1] Alpha fact: insurance covers theft (sources: a.com, b.org; confirmed)" in payload
    assert "Beta fact: insurance covers theft" not in payload
    assert "[2] Gamma fact (sources: a.com; single_source)" in payload


def test_merge_group_with_unknown_ids_ignored():
    payload = _merge_run([[1, 99], [2, 2]])
    assert "[1] Alpha fact: insurance covers theft (sources: a.com; single_source)" in payload
    assert "[2] Beta fact: insurance covers theft" in payload and "[3] Gamma fact" in payload


def test_merge_never_adds_unseen_sources():
    forged = [{"subtopic": "Alpha", "claims": [{"text": "Alpha fact", "status": "confirmed",
                                                 "sources": [{"url": "https://evil.example/z"}]}]}]
    payload = _merge_run([[1, 3]], forged)
    assert "evil.example" not in payload
    assert "[1] Alpha fact: insurance covers theft (sources: a.com; single_source)" in payload


def _fc(text, url):
    return pl.Claim(text=text, sources=[pl.Source(url=url)])


def _merged(texts, merges):
    urls = ["https://a.com/x", "https://b.org/y", "https://c.net/z"]
    f = [pl.Findings(subtopic=f"S{i}", claims=[_fc(t, urls[i])]) for i, t in enumerate(texts)]
    out = pl._merge_claims(f, merges)
    return [c for x in out for c in x.claims]


def test_lakh_and_grouped_number_merge():
    cs = _merged(["Fee is Rs 1.2 lakh yearly", "Annual fee Rs 1,20,000"], [[1, 2]])
    assert len(cs) == 1 and cs[0].status == "confirmed"


def test_different_numbers_stay_separate_and_conflicting():
    cs = _merged(["Tax is 40% of income", "Tax is 50% of income"], [[1, 2]])
    assert len(cs) == 2 and all(c.status == "conflicting" for c in cs)


def test_indian_grouping_equals_plain_number():
    cs = _merged(["Fee is Rs 1,20,000 yearly", "Annual fee Rs 120000"], [[1, 2]])
    assert len(cs) == 1 and cs[0].status == "confirmed"


def test_numbered_vs_unnumbered_stay_separate():
    cs = _merged(["Fee is Rs 5000 yearly", "Fee is charged yearly"], [[1, 2]])
    assert len(cs) == 2 and all(c.status != "conflicting" for c in cs)


def test_no_number_same_fact_merges_and_unrelated_does_not():
    assert len(_merged(["Insurance covers theft", "Theft is covered by insurance"], [[1, 2]])) == 1
    assert len(_merged(["Insurance covers theft", "Parking available nearby"], [[1, 2]])) == 2


def test_merge_keeps_lowest_id_regardless_of_order():
    cs = _merged(["Insurance covers theft", "Theft is covered by insurance"], [[2, 1]])
    assert [c.text for c in cs] == ["Insurance covers theft"]


def test_failing_member_left_out_others_merge():
    cs = _merged(["Fee is 40% yearly", "Fee is 50% yearly", "Yearly fee is 40%"], [[1, 2, 3]])
    assert len(cs) == 2 and {c.text for c in cs} == {"Fee is 40% yearly", "Fee is 50% yearly"}


def test_verifier_failure_means_no_merges():
    p, models, _, _ = _build(["Alpha", "Beta", "Gamma"])
    models["verifier"].script[:] = []
    data, _ = run(p)
    assert data["brief"]


def test_shared_single_word_does_not_merge_unrelated_claims():
    assert len(_merged(["Tata Nexon EV price is competitive", "Tata Punch has strong safety ratings"],
                       [[1, 2]])) == 2
    assert len(_merged(["Tata Nexon EV price is competitive", "Competitive price for Tata Nexon EV"],
                       [[1, 2]])) == 1


def test_title_redacted_before_truncation():
    request = "x" * 70 + " call 9876543210 now"
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"])
    p._tools = [_urlless_search_tool()]
    data, _ = run(p, request)
    title = data["brief"]["title"]
    assert len(title) <= 80 and "9876" not in title

    brief = pl.render_brief(pl.WriterPlan(title="", lead_claim_ids=[1], talking_point_ids=[],
                                          questions_to_ask=[]),
                            [pl.Findings(subtopic="S", claims=[_fc("Fact", "https://a.com/x")])], [], request)
    assert "9876" not in brief.title and len(brief.title) <= 80
    assert pl.redact_pii(brief.title) == brief.title


def test_plan_heading_with_number_not_used():
    msg = _plan_call()
    p, _, _, _ = _build(["Top 5 picks", "Twenty percent off", "Gamma"], writer=Writer([msg]))
    data, _ = run(p)
    heads = [s["heading"] for s in data["brief"]["sections"]]
    assert "Top 5 picks" not in heads and "Twenty percent off" not in heads
    assert "Findings" in heads


def test_claims_unrendered_counts_claims_beyond_section_cap():
    class W(Worker):
        def _next(self, messages):
            res = super()._next(messages)
            m = res.generations[0].message
            if m.tool_calls[0]["name"] == "Findings":
                t = m.tool_calls[0]["args"]["subtopic"]
                m.tool_calls[0]["args"]["claims"] = [
                    {"text": f"{t} claim {'x' * k}", "status": "confirmed",
                     "sources": [{"url": "https://a.com/x"}, {"url": "https://b.org/y"}]} for k in range(8)]
            return res
    data, _ = _run_plan(_plan_call(overview=(1,)), W())
    assert data["stats"]["claims_unrendered"] == 3 * 2


def test_free_mode_credit_exhaustion_marks_partial(monkeypatch):
    monkeypatch.setattr(pl, "SpanCallback", FakeCb)
    class W(Worker):
        def _next(self, messages):
            Cost.cb.ledger.add_credits(100, "tavily search")
            return super()._next(messages)
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], worker=W())
    data, overview = run(p)
    assert data["degraded"] is True and overview.endswith(pl.PARTIAL_NOTE)


def test_worker_applies_claim_checks_and_counts_drops(monkeypatch):
    from cabin.agents.lc.grounding import vet
    monkeypatch.setattr(pl, "vet", vet)
    page = "https://a.com/x"
    f = pl.Findings(subtopic="Alpha", covered=True, claims=[
        pl.Claim(text="The SMAM scheme gives a 40% subsidy on tractors for farmers.", sources=[pl.Source(url=page)]),
        pl.Claim(text="The KUSAN scheme (Kisan Udyog Anchal) gives a 40% subsidy on tractors.", sources=[pl.Source(url=page)]),
        pl.Claim(text="PM Kisan Tractor Subsidy: Eligibility & How It Works", sources=[pl.Source(url=page)])])
    stats = {}
    out = pl.vet(pl.ground(f, {page}, stats), {page: "The SMAM scheme gives a 40 percent subsidy on tractors."}, stats)
    assert len(out.claims) == 1 and stats["dropped_unsupported"] == 1 and stats["dropped_low_quality"] == 1


def test_worker_drops_unsupported_claim_with_real_vetting(monkeypatch):
    from langchain_core.callbacks import BaseCallbackHandler

    from cabin.agents.lc.grounding import vet
    from cabin.agents.lc.search import CostLedger
    from tests.test_lc_tools import _FakeSearch, _hit, _tools
    monkeypatch.setattr(pl, "vet", vet)
    hit = _hit(1, "The SMAM scheme gives a 40 percent subsidy on tractors for small farmers.")
    tools = _tools(lambda r: None, search=_FakeSearch(hits=[hit]))
    real = [t.tool for t in tools.values() if hasattr(t, "tool")]
    good = _claim("The SMAM scheme gives a 40% subsidy on tractors for small farmers.", [hit.url])
    bad = _claim("The KUSAN scheme (Kisan Udyog Anchal) gives a 40% subsidy on tractors.", [hit.url])
    model = ScriptedChatModel([_call("search", {"query": "q"}),
                               _call("Findings", {"subtopic": "Alpha", "claims": [good, bad]}, "c2")])
    p = ResearchPipeline(Engine(), models={"worker": model}, tools=real, gate=FakeGate(True))
    sub = pl.Subtopic(title="Alpha", queries=["q"])
    plan = pl.ResearchPlan(purpose="general", audience_note="Driver.", subtopics=[sub] * 3)
    stats = {}
    found, _, _, _ = asyncio.run(p._worker(AgentRequest("x"), sub, plan, "", "IN", real, BaseCallbackHandler(), None,
                                        CostLedger(1.0), stats))
    assert [c.text for c in found.claims] == [good["text"]] and stats["dropped_unsupported"] == 1


def test_partial_note_kept_in_spoken_line(monkeypatch):
    monkeypatch.setattr(pl, "SpanCallback", FakeCb)
    class W(Worker):
        def _next(self, messages):
            Cost.cb.ledger.add_credits(100, "tavily search")
            res = super()._next(messages)
            m = res.generations[0].message
            if m.tool_calls[0]["name"] == "Findings":
                m.tool_calls[0]["args"]["claims"][0]["text"] = " ".join(f"word{k}" for k in range(80))
            return res
    p, _, _, _ = _build(["Alpha", "Beta", "Gamma"], worker=W())
    data, _ = run(p)
    sp = data["brief"]["spoken"]
    assert sp.endswith("This is partial.") and len(sp) <= 200


def test_rendered_cut_talking_point_traceable_despite_length():
    claim = " ".join(f"word{k}" for k in range(60))
    cut = pl.cut_words(claim, 140)
    assert not pl.traceable(cut, [claim])
    assert pl.traceable(cut, [claim], True)
    assert not pl.traceable("invented text that is long enough here\u2026", [claim], True)


def test_merge_drops_sources_not_supporting_kept_text():
    from cabin.agents.lc.grounding import norm_url
    a = pl.Findings(subtopic="A", claims=[_fc("Subsidy is 50 percent on Swaraj tractors", "https://a.com/x")])
    b = pl.Findings(subtopic="B", claims=[_fc("Subsidy is 50 percent on Mahindra tractors", "https://b.org/y")])
    texts = {norm_url("https://a.com/x"): "Swaraj tractors get a 50 percent subsidy.",
             norm_url("https://b.org/y"): "Mahindra tractors get a 50 percent subsidy."}
    out = pl._merge_claims([a, b], [[1, 2]], texts)
    cs = [c for x in out for c in x.claims]
    assert len(cs) == 1 and [s.url for s in cs[0].sources] == ["https://a.com/x"]
    assert cs[0].status == "single_source"


def test_driver_asks_dropped():
    qs = ("Do you own a tractor?", "Would you like a loan?", "Are you in Kerala?", "Have you applied?",
          "What is your budget here?", "What are your needs?", "How much do you earn?", "Is it your plan to buy?",
          "What about your plans?", "Which models fit hill roads?")
    plan = pl.WriterPlan(title="T", lead_claim_ids=[1], talking_point_ids=[], questions_to_ask=list(qs))
    brief = pl.render_brief(plan, [pl.Findings(subtopic="Alpha", claims=[_fc("Alpha fact is here today", "https://a.com/x")])],
                            ["Alpha"], "t", {})
    assert brief.questions_to_ask == ["Which models fit hill roads?"]
