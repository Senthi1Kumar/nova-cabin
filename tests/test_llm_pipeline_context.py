"""Context ownership, intercepts and out-of-turn speech on the turn loops (``LLM_PIPELINE=pipecat`` and the engine's own)."""
import asyncio
import time
import uuid
from types import SimpleNamespace

import pytest
from respond_rig import ScriptedLLM, run, said, text

from cabin.agents.jobs import AgentJobs
from cabin.memory import Memory
from cabin.payment import Payment
from cabin.pipeline.room import RoomTurnGate

ORIGINS = ["typed", "voice", "room"]


async def drive(rig, origin, words):
    """One turn the way each entry point starts it: typed, the listening pipeline's final, or a room participant."""
    await rig.ready()
    eng = rig.eng
    if origin == "typed":
        return await rig.turn(words)
    await until(lambda: eng.state == "idle", 3)                      # speech that is still playing would be a barge-in
    eng.listener, eng.voice_ok, eng._turn = SimpleNamespace(), True, None
    gate = RoomTurnGate(eng) if origin == "room" else eng
    gate.voice_started()
    gate.voice_stopped()
    assert gate.voice_respond(words) is True
    await eng._turn


async def until(pred, limit=8.0):
    t0 = time.monotonic()
    while not pred():
        assert time.monotonic() - t0 < limit, "condition not met in time"
        await asyncio.sleep(0.02)


def with_payment(rig):
    eng = rig.eng
    eng.tools.extend = lambda *a, **k: None
    pay = Payment(eng)
    pay.install()
    return pay


def cart():
    """A cart at a merchant no earlier checkout paid (the ledger is shared by the test session), so a code is asked."""
    return {**_CART, "place": {"id": f"p_{uuid.uuid4().hex[:8]}", "name": "Blue Bottle"}}


_CART = {"lines": [{"item_id": "i1", "name": "Latte", "qty": 2, "unit_price": 200.0, "options": {}}],
        "total": 400.0, "currency": "USD", "place": {}}


# ── intercepts ───────────────────────────────────────────────────
@pytest.mark.parametrize("origin", ORIGINS)
def test_payment_code_and_read_back_never_reach_the_model(brain, origin):
    rig = brain(llm=ScriptedLLM([text("The model must not be asked.")]), PAY_SIM_STEP_S="0.01")
    eng = rig.eng
    codes = []

    async def go():
        await rig.ready()
        pay = with_payment(rig)
        await pay.begin(cart())
        await drive(rig, origin, "approve")
        await until(lambda: pay.co is not None and pay.co.stage == "otp" and pay.co.phone_note)
        codes.append(pay.co.phone_note)
        await drive(rig, origin, "what's the weather")               # nothing reaches the model while a code is awaited
        digits = " ".join(codes[-1])
        await drive(rig, origin, digits)
        await drive(rig, origin, "yes")
        await until(lambda: pay.co is None, 10)
        await asyncio.sleep(0.5)
        await until(lambda: eng.state == "idle", 10)
    run(go())
    assert rig.llm.seen == [] and rig.messages == []
    spoken = " ".join(said(rig))
    assert "I heard" in spoken and "code" in spoken
    assert not any(codes[-1] in str(m) for m in rig.llm.seen)
    assert eng.state == "idle"


@pytest.mark.parametrize("origin", ORIGINS)
def test_intercepts_end_the_turn_before_any_model_call_on_every_origin(brain, origin, tmp_path):
    rig = brain(llm=ScriptedLLM([text("The model must not be asked.")]))
    eng = rig.eng
    eng.memory = Memory(eng, tmp_path / "m.db", driver_id="d")
    pay = with_payment(rig)
    seen = []

    async def mine(words):
        seen.append(words)
        return words == "custom phrase"
    eng.intercepts.append(mine)

    async def go():
        await rig.ready()
        await drive(rig, origin, "custom phrase")
        pay._drive, pay._drive_at = {"name": "Cafe", "lat": 1.0, "lon": 2.0}, time.monotonic()
        await drive(rig, origin, "no thanks")                        # a declined drive-there offer
        assert pay._drive is None
        await drive(rig, origin, "forget my home")
        await eng.memory.flush()
    run(go())
    assert rig.llm.seen == [] and rig.messages == []
    assert seen[0] == "custom phrase" and eng.state == "idle"
    assert any("forget" in s.lower() or "home" in s.lower() or "okay" in s.lower() for s in said(rig))


def test_a_turn_that_is_not_intercepted_still_reaches_the_model(brain):
    rig = brain(llm=ScriptedLLM([text("Fine, thanks for asking.")]))
    with_payment(rig)
    run(rig.turn("how are you"))
    assert len(rig.llm.seen) == 1 and [m["role"] for m in rig.messages] == ["user", "assistant"]


# ── context ownership ────────────────────────────────────────────
def test_forgetting_empties_the_live_history_through_the_alias(brain, tmp_path):
    rig = brain(llm=ScriptedLLM([text("Noted, it is a nice day.")]))
    eng = rig.eng
    eng.memory = Memory(eng, tmp_path / "m.db", driver_id="d")

    async def go():
        await rig.turn("tell me about the day")
        assert len(eng.messages) == 2
        await rig.turn("forget everything about me")
        await rig.turn("yes")
        assert eng.messages == []
        if getattr(rig, "turn_loop", None) is not None:
            assert rig.turn_loop.context.messages == []
        await rig.turn("and now?")
    run(go())
    assert [m["content"] for m in rig.llm.seen[-1][1:]] == ["and now?"]


def test_memory_survives_a_restart_with_the_history_a_turn_wrote(brain, tmp_path):
    db = tmp_path / "m.db"
    first = brain(llm=ScriptedLLM([text("Blue Bottle is two blocks away.")]))
    first.eng.memory = Memory(first.eng, db, driver_id="d")

    async def one():
        await first.turn("where is the coffee shop")
        await first.eng.memory.flush()
    run(one())
    second = brain(llm=ScriptedLLM([text("Anytime.")]))
    second.eng.memory = Memory(second.eng, db, driver_id="d")
    assert [m["role"] for m in second.eng.messages] == ["user", "assistant"]

    async def two():
        await second.turn("thanks")
        await second.eng.memory.flush()
    run(two())
    sent = second.llm.seen[0][1:]
    assert [m["content"] for m in sent] == ["where is the coffee shop", "Blue Bottle is two blocks away.", "thanks"]
    rows = second.eng.memory.store.load_messages(second.eng.memory.session.id)
    assert [m["role"] for m in rows] == ["user", "assistant", "user", "assistant"]


def test_a_failed_model_call_leaves_an_error_note_and_the_next_turn_works(brain, tmp_path):
    rig = brain(llm=ScriptedLLM(RuntimeError("provider down"), [text("Back again.")]))
    eng = rig.eng
    eng.memory = Memory(eng, tmp_path / "m.db", driver_id="d")

    async def go():
        await rig.turn("hello")
        assert eng.state == "idle"
        await rig.turn("hello again")
        await eng.memory.flush()
    run(go())
    assert [(m["role"], m["content"]) for m in rig.messages][:2] == [("user", "hello"), ("assistant", "(error)")]
    assert rig.messages[-1]["content"].startswith("Back again")
    assert any(k == "toast" for k, _ in rig.events) and rig.eng.state == "idle"
    rows = eng.memory.store.load_messages(eng.memory.session.id)
    assert [(r["role"], r["content"]) for r in rows][:2] == [("user", "hello"), ("user", "hello again")]
    assert all(r["content"] != "(error)" for r in rows)     # the failure marker stays out of long-term memory


# ── out-of-turn speech ───────────────────────────────────────────
def test_a_job_follow_up_that_arrives_mid_turn_is_spoken_after_the_turn_once(brain):
    rig = brain(llm=ScriptedLLM([text("First sentence of the reply. "), ("pause",), text("Second sentence follows it. "),
                                 ("pause",), text("Third and last one.")]))
    eng = rig.eng
    jobs = AgentJobs(eng)
    sent = []

    def tap(kind, value):
        if kind == "state" and value == "thinking" and not sent:
            sent.append(1)
            jobs._announce("Your research result is ready.")
    eng.event_taps.append(tap)

    async def go():
        await rig.turn("tell me something")
        await until(lambda: jobs._drain_task is not None and jobs._drain_task.done())
        await jobs.close()
    run(go())
    spoken = said(rig)
    assert spoken.count("Your research result is ready.") == 1
    assert spoken[-1] == "Your research result is ready." and len(spoken) >= 3
    msgs = [m for m in rig.messages if m["role"] == "assistant"]
    assert msgs[-1]["content"] == "Your research result is ready."
    assert [m["content"] for m in msgs].count("Your research result is ready.") == 1
    assert eng.state == "idle"


def test_out_of_turn_speech_is_not_added_to_the_history_and_waits_for_a_running_turn(brain):
    rig = brain(llm=ScriptedLLM([text("First sentence of the reply. "), ("pause",), text("Second sentence follows it. "),
                                 ("pause",), text("Third and last one.")]))
    eng = rig.eng
    started = []

    async def ask(q):
        try:
            await eng._speak_loop(q)
        finally:
            if eng.state == "speaking":                              # what every caller of out-of-turn speech does
                eng._set_state("idle", "")

    def tap(kind, value):
        if kind == "reply" and value and not started:
            started.append(1)
            q = asyncio.Queue()
            q.put_nowait("Out of turn line.")
            q.put_nowait(None)
            asyncio.ensure_future(ask(q))
    eng.event_taps.append(tap)

    async def go():
        await rig.turn("tell me something")
        await until(lambda: "Out of turn line." in said(rig))
        await asyncio.sleep(0.1)
    run(go())
    spoken = said(rig)
    assert spoken.count("Out of turn line.") == 1
    if rig.kind == "pipecat":
        assert spoken[-1] == "Out of turn line." and len(spoken) >= 4         # never between the turn's sentences
    assert all("Out of turn" not in str(m.get("content")) for m in rig.messages)
    assert eng.state == "idle"


def test_pipecat_out_of_turn_speech_goes_through_the_speaker_pipeline_outside_a_turn():
    from respond_rig import make_rig
    rig = make_rig("pipecat", llm=ScriptedLLM([text("Hello there.")]))
    eng = rig.eng

    async def go():
        await rig.ready()
        q = asyncio.Queue()
        q.put_nowait("Payment line.")
        q.put_nowait(None)
        await eng._speak_loop(q)
        assert said(rig) == ["Payment line."] and eng.messages == []
        await rig.turn("hi")
    run(go())
    assert said(rig) == ["Payment line.", "Hello there."]
    assert all("Payment line" not in str(m) for m in rig.llm.seen[0])


def test_two_out_of_turn_utterances_play_in_the_order_they_were_asked_for():
    from respond_rig import make_rig
    rig = make_rig("pipecat", llm=ScriptedLLM([text("Hello there.")]))
    eng = rig.eng

    async def say(words):
        q = asyncio.Queue()
        q.put_nowait(words)
        q.put_nowait(None)
        await eng._speak_loop(q)

    async def go():
        await rig.ready()
        await asyncio.gather(say("First line."), say("Second line."), say("Third line."))
    run(go())
    assert said(rig) == ["First line.", "Second line.", "Third line."]


def test_barge_in_during_out_of_turn_speech_drops_it_and_the_new_turn_speaks():
    from respond_rig import make_rig
    rig = make_rig("pipecat", llm=ScriptedLLM([text("Here is the answer.")]), speak="hold")
    eng = rig.eng

    async def go():
        await rig.ready()
        q = asyncio.Queue()
        q.put_nowait("A long announcement that is cut off.")
        q.put_nowait(None)
        talking = asyncio.ensure_future(eng._speak_loop(q))
        await until(lambda: eng.state == "speaking")
        rig.tts.hold = False
        await rig.turn("stop, what time is it")
        await asyncio.wait_for(talking, 5)
        assert eng.state == "idle" and eng.pipe_speaker.active
    run(go())
    assert said(rig)[-1] == "Here is the answer."
    assert [m["role"] for m in rig.messages][-2:] == ["user", "assistant"]
    assert rig.eng.pipe_speaker.interrupts >= 1


def test_barge_in_during_a_turn_leaves_queued_out_of_turn_speech_for_after_it(brain):
    rig = brain(llm=ScriptedLLM([text("A reply that will be cut off. "), ("pause",), text("More of it. "), ("hang",)]))
    eng = rig.eng
    jobs = AgentJobs(eng)

    async def go():
        await rig.ready()
        eng._turn = t = asyncio.ensure_future(eng._respond("tell me a story"))
        eng.state = "thinking"
        await until(lambda: any(k == "reply" and v for k, v in rig.events))
        jobs._announce("Queued follow-up.")                           # the turn is active: it waits
        await asyncio.sleep(0.1)
        assert "Queued follow-up." not in said(rig)
        await eng._cancel_turn()
        await asyncio.gather(t, return_exceptions=True)
        eng._set_state("idle")
        await until(lambda: "Queued follow-up." in said(rig))
        await jobs.close()
    run(go())
    assert said(rig).count("Queued follow-up.") == 1
    assert "interrupted by the driver" in [m for m in rig.messages if m["role"] == "assistant"][0]["content"]
