import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

from cabin.agents.base import Agent, AgentRequest
from cabin.agents.jobs import APOLOGY, AgentJobs
from cabin.agents.plugin import install
from cabin.agents.registry import AgentRegistry
from cabin.agents.research import ResearchAgent
from cabin.config import Settings
from cabin.services.mcp_client import McpClient, McpError, result_text
from cabin.tools import Toolbox

FAKE = str(Path(__file__).parent / "fake_mcp_server.py")


class _Engine:
    """Just enough engine: events, state, a speaker that records what is said."""

    def __init__(self, **raw):
        self.cfg = Settings({"AGENT_JOB_TIMEOUT_S": "5", **raw})
        self.http = object()
        self.tools = Toolbox(self.cfg, None, None, None, None, None)
        self.events: list[tuple[str, object]] = []
        self.event_taps: list = []
        self.closers: list = []
        self.action_handlers: dict = {}
        self.state = "idle"
        self.last_card = None
        self.messages: list[dict] = []
        self.spoken: list[str] = []

    def emit(self, k, v):
        self.events.append((k, v))
        for tap in tuple(self.event_taps):
            tap(k, v)

    def _set_state(self, s, caption=None):
        self.state = s
        self.emit("state", s)

    async def _speak_loop(self, q):
        while (t := await q.get()) is not None:
            self.spoken.append(t)
            self.state = "speaking"

    def cards(self, job_id=None):
        out = [v for k, v in self.events if k == "card" and v]
        return [c for c in out if job_id is None or c.get("job_id") == job_id]


class _Slow(Agent):
    description = "slow job"

    def __init__(self, engine, name="research", delay=2.0, fail=None):
        super().__init__(name, engine)
        self.delay, self.fail = delay, fail

    async def execute(self, request):
        await request.report("step one")
        await asyncio.sleep(self.delay / 2)
        await request.report("step two")
        await asyncio.sleep(self.delay / 2)
        if self.fail:
            raise RuntimeError(self.fail)
        return {"searches": [{"source": "web_search", "results": [{"source": "example.org"}]}]}, f"{request.request} summary"


def _setup(eng, agent):
    eng.agents = AgentRegistry(eng)
    eng.agent_jobs = AgentJobs(eng)
    eng.agents.register(agent)
    return eng.agent_jobs


async def _call(eng, name="agent_research", request="deep research ev charging"):
    return await eng.tools.run(name, {"request": request, "context": {"deep": True}})


async def _until(pred, limit=8.0):
    t0 = time.monotonic()
    while not pred():
        assert time.monotonic() - t0 < limit, "condition not met in time"
        await asyncio.sleep(0.02)


def test_job_tool_returns_started_immediately_and_card_progresses_to_done():
    async def go():
        eng = _Engine()
        jobs = _setup(eng, _Slow(eng, delay=2.0))
        t0 = time.monotonic()
        res, card, nav = await _call(eng)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.1
        assert res["status"] == "started" and res["job_id"] and nav is None
        assert card["kind"] == "job" and card["status"] == "running" and card["job_id"] == res["job_id"]
        await _until(lambda: jobs.jobs[res["job_id"]].finished)
        await jobs.close()
        return eng, res["job_id"]

    eng, jid = asyncio.run(go())
    cards = eng.cards(jid)
    subtitles = [c["subtitle"] for c in cards]
    assert "step one" in subtitles and "step two" in subtitles
    running = [c for c in cards if c["status"] == "running"]
    assert running and all(c["rows"] and c["rows"][0]["value"] == c["subtitle"] for c in running if c["subtitle"])
    assert any(c["rows"][0]["value"] == "step two" for c in running)     # progress is visible as a row
    assert cards[-1]["status"] == "done" and cards[-1]["subtitle"] == "Done"
    assert cards[-1]["rows"][0]["value"] == "deep research ev charging summary"
    assert cards[-1]["sources"] == ["example.org"]
    assert eng.spoken and "deep research ev charging summary" in eng.spoken[0]


def test_follow_up_waits_for_an_active_turn_then_speaks_once_idle():
    async def go():
        eng = _Engine()
        eng.state = "thinking"
        jobs = _setup(eng, _Slow(eng, delay=0.1))
        res, _c, _n = await _call(eng)
        await _until(lambda: jobs.jobs[res["job_id"]].finished)
        await asyncio.sleep(0.2)
        assert eng.spoken == []                       # the driver's turn is still active
        eng._set_state("idle")
        await _until(lambda: eng.spoken)
        await jobs.close()
        return eng

    eng = asyncio.run(go())
    assert len(eng.spoken) == 1 and eng.messages[-1]["role"] == "assistant"


def test_follow_up_not_spoken_when_disabled():
    async def go():
        eng = _Engine(AGENT_JOB_ANNOUNCE="false")
        jobs = _setup(eng, _Slow(eng, delay=0.1))
        res, _c, _n = await _call(eng)
        await _until(lambda: jobs.jobs[res["job_id"]].finished)
        await asyncio.sleep(0.2)
        await jobs.close()
        return eng

    eng = asyncio.run(go())
    assert eng.spoken == [] and eng.cards()[-1]["status"] == "done"


def test_failure_marks_card_failed_and_apologises_once():
    async def go():
        eng = _Engine()
        jobs = _setup(eng, _Slow(eng, delay=0.1, fail="kaput"))
        res, _c, _n = await _call(eng)
        await _until(lambda: jobs.jobs[res["job_id"]].finished)
        await _until(lambda: eng.spoken)
        await asyncio.sleep(0.2)
        await jobs.close()
        return eng, res["job_id"]

    eng, jid = asyncio.run(go())
    assert eng.cards(jid)[-1]["status"] == "failed"
    assert eng.spoken == [APOLOGY]


def test_job_timeout_fails_the_card_with_a_single_apology():
    async def go():
        eng = _Engine(AGENT_JOB_TIMEOUT_S="1")
        jobs = _setup(eng, _Slow(eng, delay=30.0))
        res, _c, _n = await _call(eng)
        await _until(lambda: jobs.jobs[res["job_id"]].finished, limit=10)
        await _until(lambda: eng.spoken)
        await asyncio.sleep(0.2)
        await jobs.close()
        return eng, res["job_id"]

    eng, jid = asyncio.run(go())
    last = eng.cards(jid)[-1]
    assert last["status"] == "failed" and "timeout" in last["rows"][0]["value"]
    assert eng.spoken == [APOLOGY]


def test_app_stop_cancels_running_jobs_quietly():
    async def go():
        eng = _Engine()
        agent = _Slow(eng, delay=60.0)
        jobs = _setup(eng, agent)
        res, _c, _n = await _call(eng)
        await _until(lambda: jobs.jobs[res["job_id"]].bus_id and any(
            c["subtitle"] == "step one" for c in eng.cards(res["job_id"])))
        t0 = time.monotonic()
        await jobs.close()
        return eng, jobs.jobs[res["job_id"]], time.monotonic() - t0

    eng, job, took = asyncio.run(go())
    assert took < 5 and job.status == "cancelled" and eng.spoken == []


def test_cancel_action_cancels_one_job():
    async def go():
        eng = _Engine()
        install(eng)
        eng.agents.register(_Slow(eng, delay=60.0))
        res, card, _n = await _call(eng)
        assert card["actions"][0]["key"] == "job_cancel"
        jobs = eng.agent_jobs
        await _until(lambda: jobs.jobs[res["job_id"]].bus_id)
        await eng.action_handlers["job_cancel"](card["actions"][0]["payload"])
        await _until(lambda: jobs.jobs[res["job_id"]].finished)
        await jobs.close()
        return eng, res["job_id"]

    eng, jid = asyncio.run(go())
    assert eng.cards(jid)[-1]["status"] == "cancelled" and eng.spoken == []


def test_two_concurrent_jobs_keep_separate_cards():
    async def go():
        eng = _Engine()
        jobs = _setup(eng, _Slow(eng, delay=0.4))
        a, _c, _n = await _call(eng, request="deep research alpha")
        b, _c, _n = await _call(eng, request="deep research bravo")
        await _until(lambda: all(j.finished for j in jobs.jobs.values()))
        await jobs.close()
        return eng, a["job_id"], b["job_id"]

    eng, a, b = asyncio.run(go())
    assert a != b
    ca, cb = eng.cards(a), eng.cards(b)
    assert ca and cb and {c["job_id"] for c in ca} == {a} and {c["job_id"] for c in cb} == {b}
    assert "alpha" in ca[-1]["title"] and "alpha" in ca[-1]["rows"][0]["value"]
    assert "bravo" in cb[-1]["title"] and "bravo" in cb[-1]["rows"][0]["value"]


def test_sync_agents_and_quick_research_stay_inside_the_turn():
    async def go():
        eng = _Engine()
        jobs = _setup(eng, _Slow(eng, name="vehicle", delay=0.05))
        res, card, _n = await eng.tools.run("agent_vehicle", {"request": "battery"})
        assert res["ok"] is True and card is None and not jobs.jobs
        eng2 = _Engine()
        jobs2 = _setup(eng2, ResearchAgent(eng2))

        async def web_search(query, **_f):
            return {"answer": "quick answer", "results": []}, None, None
        eng2.tools.extend([], {"web_search": web_search})
        res2, card2, _n2 = await eng2.tools.run("agent_research", {"request": "chip news"})
        assert res2["ok"] is True and card2 is None and not jobs2.jobs
    asyncio.run(go())


def test_agents_stay_sync_when_not_listed_as_jobs():
    async def go():
        eng = _Engine(AGENT_JOB_AGENTS="nav")
        jobs = _setup(eng, _Slow(eng, delay=0.05))
        res, card, _n = await _call(eng)
        assert res["ok"] is True and card is None and not jobs.jobs
    asyncio.run(go())


def test_job_does_not_replace_a_card_of_another_kind():
    async def go():
        eng = _Engine()
        jobs = _setup(eng, _Slow(eng, delay=0.2))
        res, _c, _n = await _call(eng)
        eng.emit("card", {"kind": "checkout", "title": "pay"})
        await _until(lambda: jobs.jobs[res["job_id"]].finished)
        await jobs.close()
        return eng

    eng = asyncio.run(go())
    assert eng.cards()[-1]["kind"] == "checkout"


def test_plugin_wires_jobs_actions_and_closer():
    eng = _Engine()
    install(eng)
    assert isinstance(eng.agent_jobs, AgentJobs) and "job_cancel" in eng.action_handlers
    assert eng.agent_jobs.close in eng.closers


def test_research_reports_progress_and_uses_job_budget():
    async def go():
        eng = _Engine(EXA_MCP_CMD=f"{sys.executable} {FAKE}")
        seen: list[str] = []

        async def progress(t):
            seen.append(t)
        res = await ResearchAgent(eng).run(
            AgentRequest("deep dive on batteries", {"deep": True}, progress=progress, budget_s=20), timeout_s=20)
        return res, seen

    res, seen = asyncio.run(go())
    assert res.ok and res.data["searches_run"] == 3
    assert seen[0] == "Searching the web" and "Writing the summary" in seen
    assert any(s.startswith("Search ") for s in seen)


# ── MCP client robustness ─────────────────────────────────────
def test_mcp_client_reads_a_response_line_over_64k():
    async def go():
        return await McpClient([sys.executable, FAKE]).call("web_search_exa", {"query": "big"})
    assert len(result_text(asyncio.run(go()))) == 300_000


def test_mcp_call_timeout_can_be_overridden_per_call():
    async def go():
        with pytest.raises(McpError, match="timed out after 0.05s"):
            await McpClient([sys.executable, "-c", "import time; time.sleep(5)"]).call("t", {}, timeout_s=0.05)
    asyncio.run(go())


def test_mcp_error_result_falls_back_to_web_search(caplog):
    class _Bad(McpClient):
        async def call(self, tool, args, timeout_s=None):
            return {"isError": True, "content": [{"type": "text", "text": "rate limited"}]}

    async def go():
        eng = _Engine(EXA_MCP_CMD="x")

        async def web_search(query, **_f):
            return {"answer": "fallback", "results": []}, None, None
        eng.tools.extend([], {"web_search": web_search})
        agent = ResearchAgent(eng)
        agent.mcp = _Bad(["x"])
        return await agent.search("news")
    with caplog.at_level("WARNING"):
        res = asyncio.run(go())
    assert res.data["searches"][0]["source"] == "web_search" and "rate limited" in caplog.text


def test_bus_timeout_backstop_fails_the_job(monkeypatch):
    from cabin.agents import jobs as jobs_mod
    monkeypatch.setattr(jobs_mod, "BACKSTOP_S", -0.5)       # the bus times out before the agent's own budget

    async def go():
        eng = _Engine(AGENT_JOB_TIMEOUT_S="1")
        jobs = _setup(eng, _Slow(eng, delay=30.0))
        res, _c, _n = await _call(eng)
        await _until(lambda: jobs.jobs[res["job_id"]].finished, limit=10)
        await _until(lambda: eng.spoken)
        await jobs.close()
        return eng, jobs.jobs[res["job_id"]]

    eng, job = asyncio.run(go())
    assert job.status == "failed" and job.error == "timeout" and eng.spoken == [APOLOGY]


def test_follow_up_on_a_real_engine_is_spoken_once_and_remembered_once(brain):
    from respond_rig import ScriptedLLM, said, text
    from respond_rig import run as rig_run
    rig = brain(llm=ScriptedLLM([text("Fine, thanks.")]))
    eng = rig.eng
    jobs = AgentJobs(eng)

    async def go():
        await rig.ready()
        jobs._announce("Your research result is ready.")
        await _until(lambda: jobs._drain_task is not None and jobs._drain_task.done())
        await rig.turn("how are you")
        await jobs.close()
    rig_run(go())
    assert said(rig) == ["Your research result is ready.", "Fine, thanks."]
    assert [m["content"] for m in rig.messages].count("Your research result is ready.") == 1
    assert rig.llm.seen[0][-2]["content"] == "Your research result is ready." and eng.state == "idle"
