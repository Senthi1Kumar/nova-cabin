from __future__ import annotations

import asyncio
import re

from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from pipecat.pipeline.job_context import JobStatus
from pydantic import Field

from cabin.agents.base import AgentRequest
from cabin.agents.jobs import Job
from cabin.agents.lc.pipeline import ResearchPipeline
from cabin.agents.plugin import install
from cabin.config import Settings
from tests.test_agent_jobs import _call as _tool_call
from tests.test_agent_jobs import _Engine, _setup, _Slow, _until
from tests.test_lc_pipeline import (
    SEEN,
    Engine,
    FakeGate,
    Planner,
    Verifier,
    Worker,
    Writer,
    _brief_msg,
    _skip_claim_vetting,  # noqa: F401
)
from tests.test_lc_pipeline import _call as _msg
from tests.test_lc_pipeline import _plan as _plan_args

JID = "job1"


class Gates:
    def __init__(self, *blocked):
        self.ev = {t: asyncio.Event() for t in blocked}

    def release(self, title):
        self.ev[title].set()


def _gated_search(gates: Gates):
    async def search(query: str, runtime: ToolRuntime) -> str:
        """search"""
        runtime.context.seen_urls.update(SEEN)
        ev = gates.ev.get(query)
        if ev is not None:
            await ev.wait()
        return "[]"
    return StructuredTool.from_function(coroutine=search, name="search", description="search")


class GatedWriter(Writer):
    entered: asyncio.Event | None = None
    gate: asyncio.Event | None = None

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        self.entered.set()
        await self.gate.wait()
        return self._next(messages)


def _pipe(first, second, gates, writer=None):
    planner = Planner([_msg("ResearchPlan", _plan_args(*first)), _msg("ResearchPlan", _plan_args(*second))])
    worker = Worker()
    models = {"planner": planner, "worker": worker, "verifier": Verifier([_msg("Verified", {"findings": []})]),
              "writer": writer or Writer([_brief_msg()])}
    eng = Engine()
    eng.cfg = Settings({"RESEARCH_CONCURRENCY": "4"})
    p = ResearchPipeline(eng, models=models, tools=[_gated_search(gates)], gate=FakeGate(None),
                         checkpointer=InMemorySaver())
    return p, models, eng


def _first_turns(worker):
    out: dict[str, int] = {}
    for c in worker.calls:
        if any(isinstance(m, ToolMessage) for m in c):
            continue
        t = re.search(r"Subtopic: (.+)", " ".join(str(m.content) for m in c)).group(1).strip()
        out[t] = out.get(t, 0) + 1
    return out


async def _wait(pred, limit=8.0):
    t0 = asyncio.get_running_loop().time()
    while not pred():
        assert asyncio.get_running_loop().time() - t0 < limit, "condition not met in time"
        await asyncio.sleep(0.01)


def test_steer_during_gather_keeps_finished_and_adds_new():
    async def go():
        gates = Gates("Gamma")
        p, models, eng = _pipe(["Alpha", "Beta", "Gamma"], ["Alpha", "Beta", "Gamma", "Dealers"], gates)
        task = asyncio.ensure_future(p.run(AgentRequest("research x", {"job_id": JID})))
        await _wait(lambda: {"Alpha", "Beta", "Gamma"} <= set(_first_turns(models["worker"])) and
                    sum(1 for c in models["worker"].calls if any(isinstance(m, ToolMessage) for m in c)) >= 2)
        assert eng._research_runs[JID].steer("also check dealers") is True
        await _wait(lambda: "Dealers" in _first_turns(models["worker"]))
        gates.release("Gamma")
        data, _ = await asyncio.wait_for(task, 10)
        return data, models, eng

    data, models, eng = asyncio.run(go())
    assert _first_turns(models["worker"]) == {"Alpha": 1, "Beta": 1, "Gamma": 1, "Dealers": 1}
    writer_in = " ".join(str(m.content) for c in models["writer"].calls for m in c)
    assert "Alpha fact" in writer_in and "Dealers fact" in writer_in and "Gamma fact" in writer_in
    assert data["brief"]["not_covered"] == [] and JID not in eng._research_runs


def test_steer_cancels_irrelevant_workers():
    async def go():
        gates = Gates("Gamma")
        p, models, eng = _pipe(["Alpha", "Beta", "Gamma"], ["Alpha", "Beta", "Dealers"], gates)
        task = asyncio.ensure_future(p.run(AgentRequest("research x", {"job_id": JID})))
        await _wait(lambda: "Gamma" in _first_turns(models["worker"]))
        await _wait(lambda: sum(1 for c in models["worker"].calls if any(isinstance(m, ToolMessage) for m in c)) >= 2)
        assert eng._research_runs[JID].steer("forget gamma, look at dealers") is True
        data, _ = await asyncio.wait_for(task, 10)
        return data, models

    data, models = asyncio.run(go())
    assert data["brief"]["not_covered"] == []
    writer_in = " ".join(str(m.content) for c in models["writer"].calls for m in c)
    assert "Gamma" not in writer_in and "Dealers fact" in writer_in


def test_steer_after_write_rejected():
    async def go():
        w = GatedWriter([_brief_msg()], entered=asyncio.Event(), gate=asyncio.Event())
        p, _models, eng = _pipe(["Alpha", "Beta", "Gamma"], ["Alpha", "Beta", "Gamma"], Gates(), writer=w)
        task = asyncio.ensure_future(p.run(AgentRequest("research x", {"job_id": JID})))
        await asyncio.wait_for(w.entered.wait(), 10)
        ok = eng._research_runs[JID].steer("too late")
        w.gate.set()
        await asyncio.wait_for(task, 10)
        return ok

    assert asyncio.run(go()) is False


def test_steer_unknown_job_returns_false():
    async def go():
        eng = _Engine()
        jobs = _setup(eng, _Slow(eng))
        return await jobs.steer("nope", "x"), jobs.steer_status("nope", "x")

    ok, status = asyncio.run(go())
    assert ok is False and status == "not_found"


def test_cancel_stops_job_no_followup_spoken():
    async def go():
        eng = _Engine()
        install(eng)
        eng.agents.register(_Slow(eng, delay=60.0))
        res, _card, _n = await _tool_call(eng)
        jobs = eng.agent_jobs
        await _until(lambda: jobs.jobs[res["job_id"]].bus_id)
        out, _c, _n2 = await eng.tools.run("research_cancel", {"job_id": res["job_id"]})
        await _until(lambda: jobs.jobs[res["job_id"]].finished)
        job = jobs.jobs[res["job_id"]]
        jobs.on_response(job.bus_id, JobStatus.COMPLETED, {"job": job.id, "summary": "late", "data": {}}, "")
        await asyncio.sleep(0.1)
        await jobs.close()
        return eng, job, out

    eng, job, out = asyncio.run(go())
    assert job.status == "cancelled" and eng.spoken == [] and out["status"] == "cancelled"
    assert eng.cards(job.id)[-1]["status"] == "cancelled"


def test_completion_racing_a_cancel_is_not_spoken():
    async def go():
        eng = _Engine()
        jobs = _setup(eng, _Slow(eng))
        job = Job("j9", "research", "q", {}, "Research: q", bus_id="b9")
        jobs.jobs["j9"] = job
        job.cancel_requested = True
        jobs.on_response("b9", JobStatus.COMPLETED, {"job": "j9", "summary": "late", "data": {}}, "")
        await asyncio.sleep(0.05)
        return eng, job

    eng, job = asyncio.run(go())
    assert job.status == "cancelled" and eng.spoken == []


def test_brain_sees_running_jobs_line():
    async def go():
        eng = _Engine()
        eng.system_extra = []
        install(eng)
        eng.agents.register(_Slow(eng, delay=60.0))
        before = list(eng.system_extra)
        res, _c, _n = await _tool_call(eng)
        jobs = eng.agent_jobs
        await _until(lambda: jobs.jobs[res["job_id"]].bus_id)
        during = [line for line in eng.system_extra if "Running research" in line]
        await jobs.cancel(res["job_id"])
        await _until(lambda: jobs.jobs[res["job_id"]].finished)
        after = [line for line in eng.system_extra if "Running research" in line]
        await jobs.close()
        return before, during, after, res["job_id"]

    before, during, after, jid = asyncio.run(go())
    assert not [x for x in before if "Running" in x] and after == []
    assert len(during) == 1 and during[0].startswith(f'Running research: {jid} "Research: ') and "(" in during[0]


def test_steer_tool_reports_queued_and_too_late():
    class FakeRun:
        def __init__(self, ok):
            self.ok, self.got = ok, []

        def steer(self, text):
            self.got.append(text)
            return self.ok

    async def go():
        eng = _Engine()
        install(eng)
        eng._research_runs = {"a": FakeRun(True), "b": FakeRun(False)}
        for jid in ("a", "b"):
            eng.agent_jobs.jobs[jid] = Job(jid, "research", "q", {}, "Research: q")
        ok = await eng.tools.run("research_steer", {"job_id": "a", "instruction": "dealers"})
        late = await eng.tools.run("research_steer", {"job_id": "b", "instruction": "x"})
        gone = await eng.tools.run("research_steer", {"job_id": "zz", "instruction": "x"})
        return ok[0], late[0], gone[0], eng._research_runs["a"].got

    ok, late, gone, got = asyncio.run(go())
    assert ok["status"] == "queued" and got == ["dealers"]
    assert late["status"] == "too_late" and "almost done" in late["instruction"]
    assert gone["status"] == "not_found"


# ── fix round 1 ──────────────────────────────────────────────
class GatedVerifier(Verifier):
    entered: asyncio.Event | None = None
    gate: asyncio.Event | None = None

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        if self.entered is not None and not self.entered.is_set():
            self.entered.set()
            await self.gate.wait()
        return self._next(messages)


class CostPlanner(Planner):
    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        res = self._next(messages)
        if len(self.calls) > 1:
            res.generations[0].message.response_metadata = {"cost": 0.02}
        return res


def _pipe2(first, second, gates, *, cfg=None, planner_cls=Planner, verifier=None, gate=None, worker=None):
    planner = planner_cls([_msg("ResearchPlan", _plan_args(*first)), _msg("ResearchPlan", _plan_args(*second))])
    worker = worker or Worker()
    models = {"planner": planner, "worker": worker,
              "verifier": verifier or Verifier([_msg("Verified", {"findings": []})] * 2),
              "writer": Writer([_brief_msg()])}
    eng = Engine()
    eng.cfg = Settings({"RESEARCH_CONCURRENCY": "4", **(cfg or {})})
    p = ResearchPipeline(eng, models=models, tools=[_gated_search(gates)], gate=gate or FakeGate(None),
                         checkpointer=InMemorySaver())
    return p, models, eng


def _plan_texts(planner):
    return [" ".join(str(m.content) for m in c) for c in planner.calls]


def test_steer_landing_during_verify_is_applied_never_dropped():
    async def go():
        ver = GatedVerifier([_msg("Verified", {"findings": []})] * 2, entered=asyncio.Event(), gate=asyncio.Event())
        p, models, eng = _pipe2(["Alpha", "Beta", "Gamma"], ["Alpha", "Beta", "Gamma", "Dealers"], Gates(), verifier=ver)
        task = asyncio.ensure_future(p.run(AgentRequest("research x", {"job_id": JID})))
        await asyncio.wait_for(ver.entered.wait(), 10)
        ok = eng._research_runs[JID].steer("add dealers")
        ver.gate.set()
        data, _ = await asyncio.wait_for(task, 10)
        return ok, models, data

    ok, models, _data = asyncio.run(go())
    applied = len(models["planner"].calls) == 2
    assert ok is applied                       # accepted means applied; refused means not applied
    assert applied and "Dealers fact" in " ".join(str(m.content) for c in models["writer"].calls for m in c)


def test_steer_status_not_ready_without_a_registered_run():
    async def go():
        out = []
        for has_attr in (False, True):
            eng = _Engine()
            install(eng)
            if has_attr:
                eng._research_runs = {}
            eng.agent_jobs.jobs["r1"] = Job("r1", "research", "q", {}, "Research: q")
            out.append((eng.agent_jobs.steer_status("r1", "x"),
                        (await eng.tools.run("research_steer", {"job_id": "r1", "instruction": "x"}))[0]))
        return out

    for status, res in asyncio.run(go()):
        assert status == "not_ready" and res["status"] == "not_ready"
        assert "can't change" in res["instruction"] and "cancel" in res["instruction"]


def test_renamed_inflight_worker_findings_use_new_title_and_progress_never_exceeds_total():
    got = []

    async def prog(text):
        got.append(text)

    async def go():
        gates = Gates("Gamma")
        p, models, eng = _pipe2(["Alpha", "Beta", "Gamma"], ["Alpha", "Beta", "Gamma prices"], gates)
        task = asyncio.ensure_future(p.run(AgentRequest("research x", {"job_id": JID}, progress=prog)))
        await _wait(lambda: sum(1 for c in models["worker"].calls if any(isinstance(m, ToolMessage) for m in c)) >= 2)
        assert eng._research_runs[JID].steer("gamma prices") is True
        await _wait(lambda: len(models["planner"].calls) == 2)
        await asyncio.sleep(0.05)
        gates.release("Gamma")
        data, _ = await asyncio.wait_for(task, 10)
        return data, models

    data, models = asyncio.run(go())
    writer_in = " ".join(str(m.content) for c in models["writer"].calls for m in c)
    assert "Subtopic: Gamma prices\n" in writer_in and "Subtopic: Gamma\n" not in writer_in
    assert data["brief"]["not_covered"] == []
    for t in got:
        m = re.match(r"Researching (\d+) of (\d+)", t)
        if m:
            assert int(m.group(1)) <= int(m.group(2))


def test_steer_cap_per_job_and_replan_cost_reaches_ledger():
    async def go():
        gates = Gates("Gamma")
        p, models, eng = _pipe2(["Alpha", "Beta", "Gamma"], ["Alpha", "Beta", "Gamma"], gates,
                                cfg={"RESEARCH_MAX_STEERS": "1"}, planner_cls=CostPlanner)
        task = asyncio.ensure_future(p.run(AgentRequest("research x", {"job_id": JID})))
        await _wait(lambda: sum(1 for c in models["worker"].calls if any(isinstance(m, ToolMessage) for m in c)) >= 2)
        run = eng._research_runs[JID]
        first, second = run.steer("one"), run.steer("two")
        await _wait(lambda: len(models["planner"].calls) == 2)
        gates.release("Gamma")
        data, _ = await asyncio.wait_for(task, 10)
        return first, second, data

    first, second, data = asyncio.run(go())
    assert (first, second) == (True, False) and data["cost_usd"] >= 0.02


def test_pair_titles_prefers_exact_matches():
    from cabin.agents.lc.pipeline import _pair_titles
    assert _pair_titles(["Pricing options", "Pricing"], ["Pricing", "Pricing options"]) == {
        "Pricing options": "Pricing options", "Pricing": "Pricing"}


def test_cancel_drops_the_jobs_queued_announcement():
    async def go():
        eng = _Engine()
        jobs = _setup(eng, _Slow(eng))
        jobs.jobs["d1"] = Job("d1", "research", "q", {}, "t", status="done")
        jobs._announce_q.extend([("d1", "Here's what I found."), ("other", "keep me")])
        ok = await jobs.cancel("d1")
        return ok, jobs._announce_q

    ok, q = asyncio.run(go())
    assert ok is False and q == [("other", "keep me")]


def test_steer_during_checkpoint_question_is_applied_after_the_reply():
    class SlowGate(FakeGate):
        def __init__(self):
            super().__init__(None)
            self.release = asyncio.Event()

        async def ask(self, question, timeout_s):
            self.asked.append(question)
            await self.release.wait()

    async def go():
        sg = SlowGate()
        p, models, eng = _pipe2(["Alpha", "Beta", "Gamma"], ["Alpha", "Beta", "Gamma", "Dealers"], Gates(), gate=sg)
        task = asyncio.ensure_future(p.run(AgentRequest("research x", {"job_id": JID})))
        await _wait(lambda: sg.asked)
        assert eng._research_runs[JID].steer("add dealers") is True
        sg.release.set()
        data, _ = await asyncio.wait_for(task, 10)
        return models, data

    models, _data = asyncio.run(go())
    assert len(models["planner"].calls) == 2 and "Dealers" in _first_turns(models["worker"])


def test_two_steers_back_to_back_replan_once_with_both():
    async def go():
        gates = Gates("Gamma")
        p, models, eng = _pipe2(["Alpha", "Beta", "Gamma"], ["Alpha", "Beta", "Gamma", "Dealers"], gates)
        task = asyncio.ensure_future(p.run(AgentRequest("research x", {"job_id": JID})))
        await _wait(lambda: sum(1 for c in models["worker"].calls if any(isinstance(m, ToolMessage) for m in c)) >= 2)
        run = eng._research_runs[JID]
        assert run.steer("add dealers") and run.steer("and warranties")
        await _wait(lambda: len(models["planner"].calls) == 2)
        gates.release("Gamma")
        await asyncio.wait_for(task, 10)
        return models

    models = asyncio.run(go())
    text = _plan_texts(models["planner"])[1]
    assert len(models["planner"].calls) == 2 and "add dealers" in text and "and warranties" in text


def test_steer_and_cancel_together_leave_a_quiet_cancelled_job():
    class FakeRun:
        def steer(self, text):
            return True

    async def go():
        eng = _Engine()
        install(eng)
        eng.agents.register(_Slow(eng, delay=60.0))
        res, _c, _n = await _tool_call(eng)
        jobs = eng.agent_jobs
        await _until(lambda: jobs.jobs[res["job_id"]].bus_id)
        eng._research_runs = {res["job_id"]: FakeRun()}
        steer = await eng.tools.run("research_steer", {"job_id": res["job_id"], "instruction": "dealers"})
        cancel = await eng.tools.run("research_cancel", {"job_id": res["job_id"]})
        late = await eng.tools.run("research_steer", {"job_id": res["job_id"], "instruction": "more"})
        await _until(lambda: jobs.jobs[res["job_id"]].finished)
        await jobs.close()
        return eng, steer[0], cancel[0], late[0], jobs.jobs[res["job_id"]]

    eng, steer, cancel, late, job = asyncio.run(go())
    assert steer["status"] == "queued" and cancel["status"] == "cancelled" and late["status"] == "not_found"
    assert job.status == "cancelled" and eng.spoken == []


def test_last_brief_line_set_on_finish_and_expires(monkeypatch):
    from cabin.agents import jobs as jobs_mod

    async def go():
        eng = _Engine()
        eng.system_extra = []
        jobs = _setup(eng, _Slow(eng))
        job = Job("jb1", "research", "q", {}, "Research: q", bus_id="bb1")
        jobs.jobs["jb1"] = job
        jobs.on_response("bb1", JobStatus.COMPLETED, {"job": "jb1", "summary": "s",
                                                      "data": {"brief": {"title": 'EV "subsidies"\n  line2', "overview": "o",
                                                                   "sources": [{"url": "https://a.com/x"}]}}}, "")
        now = [jobs_mod.time.monotonic()]
        shown = [x for x in eng.system_extra if "Last brief" in x]
        monkeypatch.setattr(jobs_mod.time, "monotonic", lambda: now[0] + jobs_mod.LAST_BRIEF_TTL_S + 1)
        jobs._refresh_line()
        return shown, [x for x in eng.system_extra if "Last brief" in x]

    shown, later = asyncio.run(go())
    assert shown == ['Last brief: jb1 "EV subsidies line2"'] and later == []


def test_last_brief_line_needs_sources():
    async def go():
        eng = _Engine()
        eng.system_extra = []
        jobs = _setup(eng, _Slow(eng))
        jobs.jobs["jb2"] = Job("jb2", "research", "q", {}, "Research: q", bus_id="bb2")
        jobs.on_response("bb2", JobStatus.COMPLETED, {"job": "jb2", "summary": "s",
                                                      "data": {"brief": {"title": "T", "overview": "o", "sources": []}}}, "")
        return [x for x in eng.system_extra if "Last brief" in x]
    assert asyncio.run(go()) == []


# ── topic states after a steer re-plan ───────────────────────
class _Topics:
    """Collects the topic lists a run reports through the job's structured updates."""

    def __init__(self):
        self.events: list[list[dict]] = []

    async def update(self, fields: dict) -> None:
        if "topics" in fields:
            self.events.append([dict(t) for t in fields["topics"]])

    @property
    def last(self) -> dict[str, str]:
        return {t["title"]: t["state"] for t in self.events[-1]}

    def ever(self) -> set[str]:
        return {t["title"] for ev in self.events for t in ev}


def _only_final_states(last: dict[str, str]) -> bool:
    return bool(last) and set(last.values()) <= {"done", "not_covered", "dropped"}


async def _run_rename(topics: _Topics):
    gates = Gates("Gamma")
    p, models, eng = _pipe2(["Alpha", "Beta", "Gamma"], ["Alpha", "Beta", "Gamma prices"], gates)
    task = asyncio.ensure_future(p.run(AgentRequest("research x", {"job_id": JID}, update=topics.update)))
    await _wait(lambda: sum(1 for c in models["worker"].calls if any(isinstance(m, ToolMessage) for m in c)) >= 2)
    assert eng._research_runs[JID].steer("gamma prices") is True
    await _wait(lambda: len(models["planner"].calls) == 2)
    await asyncio.sleep(0.05)
    gates.release("Gamma")
    await asyncio.wait_for(task, 10)


def test_renamed_running_topic_ends_done_under_its_new_title():
    topics = _Topics()
    asyncio.run(_run_rename(topics))
    assert topics.last["Gamma prices"] == "done"


def test_no_ghost_row_for_the_old_title_after_a_rename():
    topics = _Topics()
    asyncio.run(_run_rename(topics))
    assert "Gamma" not in topics.last


class _GatedFailWorker(Worker):
    gates: dict = Field(default_factory=dict)

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        import re as _re
        text = " ".join(str(m.content) for m in messages)
        title = _re.search(r"Subtopic: (.+)", text).group(1).strip()
        ev = self.gates.get(title)
        if ev is not None:
            await ev.wait()
        return self._next(messages)


class _GatedPlanner(Planner):
    gate: asyncio.Event | None = None

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        if len(self.calls) >= 1 and self.gate is not None:
            await self.gate.wait()
        return self._next(messages)


def test_topic_finished_uncovered_before_a_replan_is_not_left_active():
    topics = _Topics()

    async def go():
        beta, plan_gate = asyncio.Event(), asyncio.Event()
        worker = _GatedFailWorker(fail={"Beta"}, gates={"Beta": beta})
        gates = Gates("Gamma")
        p, models, eng = _pipe2(["Alpha", "Beta", "Gamma"], ["Alpha", "Beta", "Gamma"], gates,
                                planner_cls=_GatedPlanner, worker=worker)
        models["planner"].gate = plan_gate
        task = asyncio.ensure_future(p.run(AgentRequest("research x", {"job_id": JID}, update=topics.update)))
        await _wait(lambda: any(t["state"] == "done" for ev in topics.events for t in ev))
        assert eng._research_runs[JID].steer("check again") is True
        await _wait(lambda: len(models["planner"].calls) == 2 or any(
            t["title"] == "Beta" and t["state"] == "active" for ev in topics.events for t in ev))
        await asyncio.sleep(0.05)
        beta.set()                                  # Beta ends without findings while the re-plan is thinking
        await _wait(lambda: topics.events and topics.last.get("Beta") == "not_covered")
        plan_gate.set()
        await asyncio.sleep(0.05)
        gates.release("Gamma")
        await asyncio.wait_for(task, 10)
    asyncio.run(go())
    assert topics.last["Beta"] == "not_covered"
    assert _only_final_states(topics.last)


def test_final_topics_have_no_active_or_waiting_state():
    async def cancelled_scenario(topics):
        gates = Gates("Gamma")
        p, models, eng = _pipe2(["Alpha", "Beta", "Gamma"], ["Alpha", "Beta", "Dealers"], gates)
        task = asyncio.ensure_future(p.run(AgentRequest("research x", {"job_id": JID}, update=topics.update)))
        await _wait(lambda: "Gamma" in _first_turns(models["worker"]))
        await _wait(lambda: sum(1 for c in models["worker"].calls if any(isinstance(m, ToolMessage) for m in c)) >= 2)
        assert eng._research_runs[JID].steer("forget gamma, look at dealers") is True
        await asyncio.wait_for(task, 10)

    plain, steered, renamed = _Topics(), _Topics(), _Topics()

    async def plain_scenario():
        p, _m, _e = _pipe2(["Alpha", "Beta", "Gamma"], ["Alpha", "Beta", "Gamma"], Gates())
        await asyncio.wait_for(p.run(AgentRequest("research x", {"job_id": JID}, update=plain.update)), 10)
    asyncio.run(plain_scenario())
    asyncio.run(cancelled_scenario(steered))
    asyncio.run(_run_rename(renamed))
    for t in (plain, steered, renamed):
        assert _only_final_states(t.last), t.last
    assert steered.last["Gamma"] == "dropped"


def test_open_brief_tool_opens_latest_and_named():
    async def go():
        from tests.test_agent_jobs import _Brief
        eng = _Engine()
        install(eng)
        jobs = eng.agent_jobs
        eng.agents.register(_Brief(eng, delay=0.05))
        first, _c, _n = await _tool_call(eng)
        await _until(lambda: jobs.jobs[first["job_id"]].finished)
        second, _c, _n = await _tool_call(eng)
        await _until(lambda: jobs.jobs[second["job_id"]].finished)
        latest, _a, _b = await eng.tools.run("research_open_brief", {})
        named, _a, _b = await eng.tools.run("research_open_brief", {"job_id": first["job_id"]})
        await jobs.close()
        return first, second, latest, named, eng

    first, second, latest, named, eng = asyncio.run(go())
    assert latest["status"] == "opened" and latest["job_id"] == second["job_id"]
    assert named["status"] == "opened" and named["job_id"] == first["job_id"]
    assert [v["job_id"] for k, v in eng.events if k == "brief"] == [second["job_id"], first["job_id"]]


def test_open_brief_tool_not_found():
    async def go():
        eng = _Engine()
        install(eng)
        return (await eng.tools.run("research_open_brief", {}),
                await eng.tools.run("research_open_brief", {"job_id": "zzz"}))

    (empty, _a, _b), (bad, _c, _d) = asyncio.run(go())
    assert empty["status"] == "not_found" and bad["status"] == "not_found"
