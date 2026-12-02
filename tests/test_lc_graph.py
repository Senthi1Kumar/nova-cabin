from __future__ import annotations

import asyncio

from langgraph.checkpoint.memory import InMemorySaver

from cabin.agents.base import AgentRequest
from cabin.agents.lc import store
from cabin.agents.lc.pipeline import ResearchPipeline
from tests.test_lc_pipeline import (
    _build,
    _search_tool,
    _skip_claim_vetting,  # noqa: F401
)


def _pipe(titles, saver, **kw):
    _p, models, gate, eng = _build(titles, **kw)
    p2 = ResearchPipeline(eng, models=models, tools=[_search_tool()], gate=gate, checkpointer=saver)
    return p2, models, gate


def test_graph_happy_path_same_brief_as_before():
    p, _, gate = _pipe(["Alpha", "Beta", "Gamma"], InMemorySaver())
    data, overview = asyncio.run(p.run(AgentRequest("research x")))
    assert len(overview) <= 320 and data["degraded"] is False
    assert data["brief"]["not_covered"] == [] and data["searches_run"] >= 3
    assert gate.asked and "Alpha, Beta and Gamma" in gate.asked[0]


def test_checkpoint_interrupt_resumes_with_reply():
    p, models, gate = _pipe(["Alpha", "Beta", "Gamma"], InMemorySaver(), gate_reply="add pricing")
    asyncio.run(p.run(AgentRequest("research x")))
    assert len(gate.asked) == 1
    seen = {" ".join(str(m.content) for m in c) for c in models["worker"].calls}
    assert any("Subtopic: pricing" in s for s in seen)


def test_state_saved_per_node(tmp_path):
    db = tmp_path / "r.sqlite"

    async def go():
        async with store.open_checkpointer(db) as saver:
            p, _, _ = _pipe(["Alpha", "Beta", "Gamma"], saver)
            await p.run(AgentRequest("research x", {"job_id": "j1"}))
            steps = [t async for t in saver.alist({"configurable": {"thread_id": "j1"}})]
            last = await saver.aget_tuple({"configurable": {"thread_id": "j1"}})
            return steps, last
    steps, last = asyncio.run(go())
    assert len(steps) >= 5
    assert {t.config["configurable"]["checkpoint_ns"] for t in steps} == {""}
    vals = last.checkpoint["channel_values"]
    assert vals.get("plan") and vals.get("findings") and vals.get("brief")


def test_orphan_threads_marked_failed_on_start(tmp_path):
    db = tmp_path / "r.sqlite"

    async def go():
        async with store.open_checkpointer(db) as saver:
            p, _, _ = _pipe(["Alpha", "Beta", "Gamma"], saver)
            await p.run(AgentRequest("research x", {"job_id": "done"}))
            from typing import TypedDict

            from langgraph.graph import END, START, StateGraph

            class S(TypedDict, total=False):
                region: str
            g = StateGraph(S)
            g.add_node("plan", lambda s: {"region": "x"})
            g.add_edge(START, "plan")
            g.add_edge("plan", END)
            await g.compile(checkpointer=saver).ainvoke({}, {"configurable": {"thread_id": "orph"}})
        async with store.open_checkpointer(db) as saver:
            failed = await store.mark_orphans_failed(saver)
            again = await store.mark_orphans_failed(saver)
            return failed, again
    failed, again = asyncio.run(go())
    assert failed == ["orph"] and again == []

    async def threads():
        async with store.open_checkpointer(db) as saver:
            return await store._threads(saver)
    assert asyncio.run(threads()) == ["done"]


def test_prune_removes_old_threads(tmp_path):
    async def go():
        async with store.open_checkpointer(tmp_path / "r.sqlite") as saver:
            p, _, _ = _pipe(["Alpha", "Beta", "Gamma"], saver)
            await p.run(AgentRequest("research x", {"job_id": "j"}))
            assert await store.prune(saver, days=7) == []
            return await store.prune(saver, days=-1)
    assert asyncio.run(go()) == ["j"]


def test_progress_custom_events_reach_report():
    p, _, _ = _pipe(["Alpha", "Beta", "Gamma"], InMemorySaver())
    got = []

    async def prog(text):
        got.append(text)
    asyncio.run(p.run(AgentRequest("research x", progress=prog)))
    assert got[0] == "Planning" and "Plan set" in got and "Writing the brief" in got
    assert got.index("Waiting for you") < got.index("Plan set") < got.index("Writing the brief")


def _follow_pipe(saver, titles, follow):
    from tests.test_lc_pipeline import _call as call
    return _pipe(titles, saver, plan_script=[call("FollowUpPlan", follow)])


def _first_run(saver, job_id="old1"):
    p, _, _ = _pipe(["Alpha", "Beta", "Gamma"], saver)
    asyncio.run(p.run(AgentRequest("research subsidies", {"job_id": job_id})))


def test_follow_up_answers_from_stored_findings_without_search():
    saver = InMemorySaver()
    _first_run(saver)
    p, models, gate = _follow_pipe(saver, ["x"], {"mode": "answer_from_findings", "focus": "Beta"})
    data, overview = asyncio.run(p.run(AgentRequest("tell me more about beta", {"job_id": "new1", "follow_up_of": "old1"})))
    assert models["worker"].calls == [] and gate.asked == []
    assert "Beta fact" in overview or "Alpha fact" in overview
    assert data["degraded"] is False and data["brief"]["sources"]
    assert asyncio.run(saver.aget_tuple({"configurable": {"thread_id": "new1"}})) is not None


def test_follow_up_gap_runs_one_subtopic():
    from tests.test_lc_pipeline import titles_run
    saver = InMemorySaver()
    _first_run(saver)
    gap = {"title": "Rebates", "queries": ["rebates"]}
    p, models, gate = _follow_pipe(saver, ["x"], {"mode": "research_gap", "focus": "rebates", "gap_subtopic": gap})
    data, _ = asyncio.run(p.run(AgentRequest("what about rebates", {"job_id": "new2", "follow_up_of": "old1"})))
    assert titles_run(models["worker"]) == {"Rebates"}
    assert gate.asked == [] and data["brief"]["not_covered"] == []


def test_follow_up_unknown_thread_falls_back_to_new_research():
    from tests.test_lc_pipeline import titles_run
    saver = InMemorySaver()
    p, models, gate = _pipe(["Alpha", "Beta", "Gamma"], saver)
    data, _ = asyncio.run(p.run(AgentRequest("more on subsidies", {"job_id": "n3", "follow_up_of": "nope"})))
    assert titles_run(models["worker"]) == {"Alpha", "Beta", "Gamma"} and gate.asked
    assert data["brief"]["not_covered"] == []


def test_follow_up_leaves_old_thread_untouched():
    saver = InMemorySaver()
    _first_run(saver)
    conf = {"configurable": {"thread_id": "old1"}}
    before = asyncio.run(saver.aget_tuple(conf)).config["configurable"]["checkpoint_id"]
    p, _, _ = _follow_pipe(saver, ["x"], {"mode": "answer_from_findings", "focus": "Beta"})
    asyncio.run(p.run(AgentRequest("more", {"job_id": "new4", "follow_up_of": "old1"})))
    assert asyncio.run(saver.aget_tuple(conf)).config["configurable"]["checkpoint_id"] == before


def _thread_without_brief(saver, tid, with_findings=True):
    from typing import TypedDict

    from langgraph.graph import END, START, StateGraph

    class S(TypedDict, total=False):
        plan: dict
        findings: dict
    from tests.test_lc_pipeline import _plan
    g = StateGraph(S)
    fnd = {"Alpha": {"subtopic": "Alpha", "covered": True, "claims": [
        {"text": "Alpha fact", "status": "confirmed", "sources": [{"url": "https://a.com/x"}]}]}}
    g.add_node("n", lambda s: {"plan": _plan("Alpha", "Beta", "Gamma"), "findings": fnd if with_findings else {}})
    g.add_edge(START, "n")
    g.add_edge("n", END)
    asyncio.run(g.compile(checkpointer=saver).ainvoke({}, {"configurable": {"thread_id": tid}}))


def _falls_back(saver, old):
    from tests.test_lc_pipeline import titles_run
    p, models, gate = _pipe(["Alpha", "Beta", "Gamma"], saver)
    asyncio.run(p.run(AgentRequest("more", {"job_id": "nx", "follow_up_of": old})))
    assert titles_run(models["worker"]) == {"Alpha", "Beta", "Gamma"} and gate.asked


def test_follow_up_of_running_or_failed_thread_starts_new_research():
    saver = InMemorySaver()
    _thread_without_brief(saver, "running1")
    _falls_back(saver, "running1")


def test_follow_up_of_brief_without_covered_findings_starts_new_research():
    from tests.test_lc_pipeline import Worker
    saver = InMemorySaver()
    p, _, _ = _pipe(["Alpha", "Beta", "Gamma"], saver, worker=Worker(fail={"Alpha", "Beta", "Gamma"}))
    asyncio.run(p.run(AgentRequest("research x", {"job_id": "empty1"})))
    _falls_back(saver, "empty1")


def test_follow_up_gap_keeps_all_stored_findings_and_plan_is_only_the_gap():
    from tests.test_lc_pipeline import titles_run
    saver = InMemorySaver()
    _first_run(saver)
    gap = {"title": "Rebates", "queries": ["rebates"]}
    p, models, _ = _follow_pipe(saver, ["x"], {"mode": "research_gap", "focus": "rebates", "gap_subtopic": gap})
    asyncio.run(p.run(AgentRequest("rebates?", {"job_id": "g1", "follow_up_of": "old1"})))
    vals = asyncio.run(saver.aget_tuple({"configurable": {"thread_id": "g1"}})).checkpoint["channel_values"]
    assert set(vals["findings"]) == {"Alpha", "Beta", "Gamma", "Rebates"}
    assert [s["title"] for s in vals["plan"]["subtopics"]] == ["Rebates"]
    assert titles_run(models["worker"]) == {"Rebates"}


def test_follow_up_gap_title_collision_is_renamed_and_researched():
    from tests.test_lc_pipeline import titles_run
    saver = InMemorySaver()
    _first_run(saver)
    gap = {"title": "Beta", "queries": ["beta again"]}
    p, models, _ = _follow_pipe(saver, ["x"], {"mode": "research_gap", "focus": "beta", "gap_subtopic": gap})
    asyncio.run(p.run(AgentRequest("beta more", {"job_id": "g2", "follow_up_of": "old1"})))
    assert titles_run(models["worker"]) == {"Beta (more)"}


def test_follow_up_answer_carries_old_degraded_flag():
    from typing import TypedDict

    from langgraph.graph import END, START, StateGraph

    from tests.test_lc_pipeline import _plan

    class S(TypedDict, total=False):
        plan: dict
        findings: dict
        brief: dict
        degraded: bool
    saver = InMemorySaver()
    fnd = {"Alpha": {"subtopic": "Alpha", "covered": True, "claims": [
        {"text": "Alpha fact", "status": "confirmed", "sources": [{"url": "https://a.com/x"}]}]}}
    g = StateGraph(S)
    g.add_node("n", lambda s: {"plan": _plan("Alpha", "Beta", "Gamma"), "findings": fnd,
                               "brief": {"title": "T"}, "degraded": True})
    g.add_edge(START, "n")
    g.add_edge("n", END)
    asyncio.run(g.compile(checkpointer=saver).ainvoke({}, {"configurable": {"thread_id": "deg1"}}))
    p, _, _ = _follow_pipe(saver, ["x"], {"mode": "answer_from_findings", "focus": "Alpha"})
    data, _ = asyncio.run(p.run(AgentRequest("more", {"job_id": "d2", "follow_up_of": "deg1"})))
    assert data["degraded"] is True


def test_follow_up_leaves_old_thread_untouched_with_sqlite(tmp_path):
    async def go():
        async with store.open_checkpointer(tmp_path / "r.sqlite") as saver:
            p0, _, _ = _pipe(["Alpha", "Beta", "Gamma"], saver)
            await p0.run(AgentRequest("research x", {"job_id": "o1"}))
            conf = {"configurable": {"thread_id": "o1"}}
            before = [t.config["configurable"]["checkpoint_id"] async for t in saver.alist(conf)]
            p, _, _ = _follow_pipe(saver, ["x"], {"mode": "answer_from_findings", "focus": "Beta"})
            await p.run(AgentRequest("more", {"job_id": "o2", "follow_up_of": "o1"}))
            after = [t.config["configurable"]["checkpoint_id"] async for t in saver.alist(conf)]
            return before, after
    before, after = asyncio.run(go())
    assert before == after


def test_rerun_of_a_finished_thread_starts_with_no_stale_findings():
    saver = InMemorySaver()
    p1, _, _ = _pipe(["Alpha", "Beta", "Gamma"], saver)
    asyncio.run(p1.run(AgentRequest("research x", {"job_id": "same"})))
    p2, models, _ = _pipe(["Delta", "Epsilon", "Zeta"], saver)
    data, _ = asyncio.run(p2.run(AgentRequest("research y", {"job_id": "same"})))
    writer_in = " ".join(str(m.content) for m in models["writer"].calls[0])
    assert "Alpha" not in writer_in and "Delta" in writer_in
    assert data["searches_run"] == 3


def test_steer_during_the_follow_up_planner_is_not_lost():
    from tests.test_lc_pipeline import Planner, _plan
    from tests.test_lc_pipeline import _call as call
    saver = InMemorySaver()
    _first_run(saver)
    p, models, _ = _pipe(["x"], saver, plan_script=[
        call("FollowUpPlan", {"mode": "answer_from_findings", "focus": "Beta"}),
        call("ResearchPlan", _plan("Alpha", "Beta", "Gamma"))])
    planner: Planner = models["planner"]
    orig, state = planner._next, {"n": 0}

    def steering(messages):
        state["n"] += 1
        if state["n"] == 1:
            assert p.engine._research_runs["fu"].steer("also check dealers") is True
        return orig(messages)
    object.__setattr__(planner, "_next", steering)
    asyncio.run(p.run(AgentRequest("more", {"job_id": "fu", "follow_up_of": "old1"})))
    assert len(planner.calls) == 2


def test_topics_events_follow_the_plan():
    p, _, _ = _pipe(["Alpha", "Beta", "Gamma"], InMemorySaver())
    got = []
    asked = []

    async def upd(fields):
        got.append(fields)
    asyncio.run(p.run(AgentRequest("research x", update=upd)))
    topic_events = [f["topics"] for f in got if "topics" in f]
    assert [t["title"] for t in topic_events[0]] == ["Alpha", "Beta", "Gamma"]
    assert {t["state"] for t in topic_events[0]} == {"waiting"}
    assert any(any(t["state"] == "active" for t in ev) for ev in topic_events)
    assert {t["state"] for t in topic_events[-1]} == {"done"}
    assert "not_covered" not in {t["state"] for ev in topic_events for t in ev}
    questions = [f["question"] for f in got if "question" in f]
    assert questions[0].startswith("I'll cover Alpha, Beta and Gamma") and questions[-1] == "" and not asked


def test_credits_text_free_billing():
    from cabin.agents.lc.pipeline import _credits_text
    from cabin.agents.lc.search.costs import CostLedger
    free = CostLedger(0.5, credits_cap=40, billing="free")
    free.add_credits(11, "x")
    assert _credits_text(free) == "11 of 40 credits"
    assert _credits_text(CostLedger(0.5, credits_cap=40, billing="paid")) == ""


def _gate_flow(mode):
    class Gate:
        def __init__(self):
            self.asked = []

        async def ask(self, question, timeout_s):
            self.asked.append(question)
            if mode == "timeout":
                return None
            if mode == "cancel":
                raise asyncio.CancelledError
            return "sounds good"

    p, _, _ = _pipe(["Alpha", "Beta", "Gamma"], InMemorySaver())
    p.gate = gate = Gate()
    got = []

    async def upd(fields):
        if "question" in fields:
            got.append(fields["question"])
    try:
        asyncio.run(p.run(AgentRequest("research x", update=upd)))
    except BaseException as e:      # noqa: BLE001
        got.append(type(e).__name__)
    return gate, got


def test_question_is_cleared_after_gate_timeout():
    gate, got = _gate_flow("timeout")
    assert got == [gate.asked[0], ""]


def test_question_is_cleared_after_gate_reply():
    gate, got = _gate_flow("reply")
    assert got == [gate.asked[0], ""]


def test_question_is_cleared_when_gate_is_cancelled():
    gate, got = _gate_flow("cancel")
    assert got[:2] == [gate.asked[0], ""]
