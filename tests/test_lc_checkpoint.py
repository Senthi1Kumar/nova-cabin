import asyncio

from cabin.agents.lc.checkpoint import CheckpointGate, apply_reply
from cabin.agents.lc.schemas import ResearchPlan, Subtopic


class FakeJobs:
    def __init__(self, engine=None):
        self.engine = engine
        self.said = []
        self._announce_q = []

    def _announce(self, text):
        self._announce_q.append(text)
        asyncio.get_running_loop().create_task(self._drain())

    def queued(self, text):
        return text in self._announce_q

    def withdraw(self, text):
        if text in self._announce_q:
            self._announce_q.remove(text)
            return True
        return False

    def _idle(self):
        return self.engine is None or self.engine.state == "idle"

    async def _drain(self):
        while self._announce_q:
            if self._idle():
                self.said.append(self._announce_q.pop(0))
            else:
                await asyncio.sleep(0.02)


class FakePay:
    def __init__(self, stage="closed"):
        self.stage = stage

    def snapshot(self):
        return {"stage": self.stage}


class FakeEngine:
    def __init__(self, stage="closed", state="idle", jobs=True):
        self.intercepts = []
        self.state = state
        self.payment = FakePay(stage)
        self.agent_jobs = FakeJobs(self) if jobs else None


def plan(n):
    subs = [Subtopic(title=t, queries=[t]) for t in
            ["pricing plans", "security audit", "customer reviews", "market share", "history"][:n]]
    return ResearchPlan(purpose="general", audience_note="x", subtopics=subs)


def test_timeout_returns_none_and_disarms():
    async def go():
        eng = FakeEngine()
        gate = CheckpointGate(eng)
        assert await gate.ask("Anything to add?", 0.1) is None
        assert eng.agent_jobs.said == ["Anything to add?"]
        return await eng.intercepts[0]("add pricing")
    assert asyncio.run(go()) is False


def test_reply_consumed_only_when_shaped():
    async def go():
        eng = FakeEngine()
        gate = CheckpointGate(eng)
        task = asyncio.create_task(gate.ask("Q?", 1.0))
        await asyncio.sleep(0.25)
        fn = eng.intercepts[-1]
        assert await fn("what's the weather") is False
        assert await fn("also add pricing") is True
        return await task
    assert asyncio.run(go()) == "also add pricing"


def test_second_ask_returns_none_at_once():
    async def go():
        gate = CheckpointGate(FakeEngine())
        t = asyncio.create_task(gate.ask("Q?", 0.3))
        await asyncio.sleep(0.02)
        assert await gate.ask("Q2?", 0.3) is None
        await t
    asyncio.run(go())


def test_no_agent_jobs_returns_none():
    assert asyncio.run(CheckpointGate(FakeEngine(jobs=False)).ask("Q?", 0.1)) is None


def test_waits_while_payment_busy():
    async def go():
        eng = FakeEngine(stage="otp")
        gate = CheckpointGate(eng)
        task = asyncio.create_task(gate.ask("Q?", 2.0))
        await asyncio.sleep(0.2)
        assert eng.agent_jobs.said == []
        eng.payment.stage = "closed"
        await asyncio.sleep(0.7)
        assert eng.agent_jobs.said == ["Q?"]
        await eng.intercepts[-1]("sounds good")
        return await task
    assert asyncio.run(go()) == "sounds good"


def test_busy_payment_consumes_timeout():
    async def go():
        gate = CheckpointGate(FakeEngine(stage="otp"))
        return await gate.ask("Q?", 0.2)
    assert asyncio.run(go()) is None


def test_question_queued_not_spoken_over_turn():
    async def go():
        eng = FakeEngine(state="speaking")
        gate = CheckpointGate(eng)
        task = asyncio.create_task(gate.ask("Q?", 0.3))
        await asyncio.sleep(0.15)
        assert eng.agent_jobs.said == [] and eng.agent_jobs._announce_q == ["Q?"]
        eng.state = "idle"
        await asyncio.sleep(0.2)
        assert eng.agent_jobs.said == ["Q?"]
        await eng.intercepts[-1]("sounds good")
        return await task
    assert asyncio.run(go()) == "sounds good"


def test_busy_longer_than_timeout_still_gets_reply_after_speaking():
    async def go():
        eng = FakeEngine(state="speaking")
        gate = CheckpointGate(eng)
        task = asyncio.create_task(gate.ask("Q?", 0.3))
        await asyncio.sleep(0.45)
        eng.state = "idle"
        await asyncio.sleep(0.25)
        assert eng.agent_jobs.said == ["Q?"]
        await eng.intercepts[-1]("also add pricing")
        return await task
    assert asyncio.run(go()) == "also add pricing"


def test_busy_past_cap_withdraws_question():
    async def go():
        eng = FakeEngine(state="speaking")
        gate = CheckpointGate(eng)
        res = await gate.ask("Q?", 0.1)
        eng.state = "idle"
        await asyncio.sleep(0.1)
        return res, eng.agent_jobs
    res, jobs = asyncio.run(go())
    assert res is None and jobs.said == [] and jobs._announce_q == []


def test_stray_no_while_question_queued_not_consumed():
    async def go():
        eng = FakeEngine(state="speaking")
        gate = CheckpointGate(eng)
        task = asyncio.create_task(gate.ask("Q?", 0.3))
        await asyncio.sleep(0.15)
        assert await eng.intercepts[-1]("no") is False
        await task
    asyncio.run(go())


def test_apply_reply_edit_after_yes_no():
    p4 = plan(4)
    out, _ = apply_reply(p4, "No, also add pricing")
    assert out.subtopics[-1].title == "pricing"
    out, _ = apply_reply(p4, "yes but drop market share")
    assert "market share" not in [s.title for s in out.subtopics]

    async def go():
        eng = FakeEngine()
        gate = CheckpointGate(eng)
        task = asyncio.create_task(gate.ask("Q?", 0.5))
        await asyncio.sleep(0.2)
        assert await eng.intercepts[-1]("No, also add pricing") is True
        await task
    asyncio.run(go())


def test_apply_reply_add_drop_keep_bounds():
    p3 = plan(3)
    out, hint = apply_reply(p3, "skip pricing")
    assert len(out.subtopics) == 3 and "pricing" in hint
    p4 = plan(4)
    out, hint = apply_reply(p4, "drop the market share")
    assert [s.title for s in out.subtopics] == ["pricing plans", "security audit", "customer reviews"]
    assert hint == ""
    p5 = plan(5)
    out, _ = apply_reply(p5, "also add warranty terms")
    assert len(out.subtopics) == 5 and out.subtopics[-1].title == "warranty terms"
    assert apply_reply(p5, "sounds good") == (p5, "")
    assert apply_reply(p5, None) == (p5, "")
    out, hint = apply_reply(p5, "focus on europe")
    assert out == p5 and hint == "focus on europe"


def test_ask_returns_none_when_announcement_never_queued():
    async def go():
        eng = FakeEngine()
        eng.agent_jobs._announce = lambda text: None
        gate = CheckpointGate(eng)
        task = asyncio.create_task(gate.ask("Anything?", 0.5))
        await asyncio.sleep(0.2)
        armed = gate._armed
        assert await task is None
        assert armed is False
    asyncio.run(go())


def test_one_gate_per_engine_registers_one_intercept():
    from cabin.agents.lc.pipeline import ResearchPipeline

    async def go():
        eng = FakeEngine()
        eng.cfg = None
        p1, p2 = ResearchPipeline(eng, models={}, tools=[]), ResearchPipeline(eng, models={}, tools=[])
        assert p1.gate is p2.gate
        await p1.gate.ask("one?", 0.05)
        await p2.gate.ask("two?", 0.05)
        assert len(eng.intercepts) == 1
    asyncio.run(go())


def _real_jobs_engine():
    from cabin.agents.jobs import AgentJobs
    from tests.test_agent_jobs import _Engine
    eng = _Engine()
    eng.intercepts = []
    eng.payment = None
    eng.agent_jobs = AgentJobs(eng)
    return eng


def test_gate_with_real_agent_jobs_queues_speaks_and_returns_reply():
    async def go():
        eng = _real_jobs_engine()
        gate = CheckpointGate(eng)
        task = asyncio.create_task(gate.ask("Add or drop anything?", 3))
        for _ in range(100):
            if eng.spoken:
                break
            await asyncio.sleep(0.02)
        assert eng.spoken == ["Add or drop anything?"]
        eng.state = "idle"
        for _ in range(100):
            if gate._armed:
                break
            await asyncio.sleep(0.02)
        assert await gate._intercept("no thanks") is True
        return await task

    assert asyncio.run(go()) == "no thanks"


def test_gate_with_real_agent_jobs_withdraws_on_timeout():
    async def go():
        eng = _real_jobs_engine()
        eng.state = "thinking"
        jobs = eng.agent_jobs
        task = asyncio.create_task(CheckpointGate(eng).ask("Q?", 0.05))
        await asyncio.sleep(0.05)
        assert jobs.queued("Q?") is True
        res = await task
        return res, jobs.queued("Q?"), jobs._announce_q, eng.spoken

    res, still, q, spoken = asyncio.run(go())
    assert res is None and still is False and q == [] and spoken == []
