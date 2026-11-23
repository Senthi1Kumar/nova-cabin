"""Filler phrase on a slow tool: one short phrase when a tool call runs long with nothing said yet, on both turn loops."""
import asyncio
import logging

from respond_rig import FakePlayer, FakeTTS, ScriptedLLM, run, said, text, call

from cabin.brain.filler import Filler, all_phrases, allowed, pick

SLOW_S, AFTER_MS = 0.4, 80


# ── pure rules ───────────────────────────────────────────────────
def test_phrase_follows_the_tool_kind():
    assert pick("web_search") in ("Let me look that up.", "Looking that up.")
    assert pick("shop_find_places") in ("Looking for that.", "Let me find that.")
    assert pick("navigate_to") in ("One moment.", "Working on the route.")
    assert pick("something_else") in ("Let me check.", "One moment.")


def test_every_phrase_is_short_and_listed_for_pre_synthesis():
    phrases = all_phrases()
    assert len(phrases) == len(set(phrases))
    assert pick("web_search") in phrases and pick("zzz") in phrases
    assert all(len(p.split()) <= 5 for p in phrases)


def test_payment_otp_checkout_and_job_tools_get_no_filler():
    for name in ("pay_confirm", "pay_request_otp", "shop_request_checkout", "agent_book_table", "verify_otp", "wallet_balance"):
        assert not allowed(name), name
    for name in ("web_search", "navigate_to", "shop_find_places", "get_datetime"):
        assert allowed(name), name


def test_watch_is_off_outside_a_turn_when_disabled_and_after_one_filler():
    async def go():
        calls = []

        async def speak(t):
            calls.append(t)
            return True
        f = Filler(10)
        assert f.watch("web_search", said=lambda: False, speak=speak) is None       # no turn running
        f.begin()
        assert Filler(0).watch("web_search", said=lambda: False, speak=speak) is None
        w = f.watch("web_search", said=lambda: False, speak=speak)
        await asyncio.sleep(0.06)
        assert len(calls) == 1 and f.fired
        assert f.watch("web_search", said=lambda: False, speak=speak) is None       # once per turn
        await w
        f.begin()
        assert f.watch("web_search", said=lambda: False, speak=speak) is not None   # next turn
    asyncio.run(go())


def test_tool_returning_first_cancels_the_timer_and_a_phrase_still_in_synthesis():
    async def go():
        started = asyncio.Event()

        async def slow_speak(t):
            started.set()
            await asyncio.sleep(10)
            return True
        f = Filler(10)
        f.begin()
        w = f.watch("web_search", said=lambda: False, speak=slow_speak)
        await asyncio.wait_for(started.wait(), 1)
        w.cancel()
        try:
            await w
        except asyncio.CancelledError:
            pass
        assert not f.fired                                                           # nothing was heard
        quick = f.watch("web_search", said=lambda: False, speak=slow_speak)
        quick.cancel()
    asyncio.run(go())


# ── both turn loops ──────────────────────────────────────────────
def armed(rig, after_ms=AFTER_MS):
    """Give the rig a TTS and player the filler can use, and record the phrases that were played."""
    eng = rig.eng
    if rig.kind == "engine":
        eng.tts, eng.player = FakeTTS(), FakePlayer()
    eng.filler = Filler(after_ms)
    rig.fillers = []
    real = eng._speak_filler

    async def spy(t):
        ok = await real(t)
        if ok:
            rig.fillers.append(t)
        return ok
    eng._speak_filler = spy
    return rig


def slow(delay):
    async def tool(name, args):
        await asyncio.sleep(delay)
        return {"ok": True}, None, None
    return tool


def test_fast_tool_gets_no_filler(brain):
    rig = armed(brain(llm=ScriptedLLM([call("web_search", {"query": "x"})], [text("It is sunny today.")]),
                      run=slow(0.0)))
    run(rig.turn("what is the weather"))
    assert rig.fillers == []
    assert said(rig)[-1] == "It is sunny today."


def test_slow_tool_gets_exactly_one_filler_and_it_stays_out_of_history(brain, caplog):
    rig = armed(brain(llm=ScriptedLLM([call("web_search", {"query": "x"})], [text("It is sunny today.")]),
                      run=slow(SLOW_S)))
    with caplog.at_level(logging.INFO, logger="filler"):
        run(rig.turn("what is the weather"))
    assert len(rig.fillers) == 1 and rig.fillers[0] in all_phrases()
    msgs = [m.get("content") for m in rig.messages if isinstance(m.get("content"), str)]
    assert not any(rig.fillers[0] in m for m in msgs)
    assert rig.fillers[0] not in rig.eng._spoken
    assert said(rig)[-1] == "It is sunny today."
    logs = [r.getMessage() for r in caplog.records]
    assert len(logs) == 1 and logs[0].startswith("filler spoken after ") and logs[0].endswith("tool=web_search")
    ms = int(logs[0].split()[3])
    assert AFTER_MS - 20 <= ms < SLOW_S * 1000


def test_two_slow_tool_rounds_still_give_one_filler(brain):
    rig = armed(brain(llm=ScriptedLLM([call("web_search", {"query": "a"})], [call("find_places", {"query": "b"})],
                                      [text("Here you go.")]), run=slow(SLOW_S)))
    run(rig.turn("find me something"))
    assert len(rig.fillers) == 1


def test_parallel_slow_tools_give_one_filler(brain):
    from respond_rig import calls
    rig = armed(brain(llm=ScriptedLLM([calls(("web_search", {"query": "a"}), ("find_places", {"query": "b"}))],
                                      [text("Here you go.")]), run=slow(SLOW_S)))
    run(rig.turn("find me something"))
    assert len(rig.fillers) == 1


def test_text_already_spoken_means_no_filler(brain):
    rig = armed(brain(llm=ScriptedLLM([text("One moment please. "), ("pause",), call("web_search", {"query": "x"})],
                                      [text("It is sunny today.")]), run=slow(SLOW_S)))
    run(rig.turn("what is the weather"))
    assert rig.fillers == []
    assert said(rig)[0] == "One moment please."


def test_payment_tool_gets_no_filler(brain):
    rig = armed(brain(llm=ScriptedLLM([call("pay_confirm", {})], [text("Done.")]), run=slow(SLOW_S)))
    run(rig.turn("yes pay"))
    assert rig.fillers == []


def test_filler_off_with_zero(brain):
    rig = armed(brain(llm=ScriptedLLM([call("web_search", {"query": "x"})], [text("Sunny.")]), run=slow(SLOW_S)),
                after_ms=0)
    run(rig.turn("weather"))
    assert rig.fillers == []


def test_filler_audio_is_the_kept_synthesis_not_a_new_one(brain):
    rig = armed(brain(llm=ScriptedLLM([call("web_search", {"query": "x"})], [text("Sunny.")]), run=slow(SLOW_S)))
    eng = rig.eng
    pcm = b"\x01\x00" * 2400
    for p in all_phrases():
        eng._filler_pcm[p] = pcm
    before = list(eng.tts.texts)
    run(rig.turn("weather"))
    assert len(rig.fillers) == 1
    assert not set(eng.tts.texts[len(before):]) & set(all_phrases())
