import asyncio

from respond_rig import Rig, run


async def _settle(n=30):
    for _ in range(n):
        await asyncio.sleep(0)


def _rig(**kw):
    rig = Rig(**kw)
    rig.eng.voice_ok = True
    return rig


def test_listen_now_from_idle_starts_listening():
    async def go():
        rig = _rig()
        rig.eng.listen_now()
        assert rig.eng.state == "listening"
    run(go())


def test_listen_now_while_listening_keeps_the_same_listen():
    async def go():
        rig = _rig()
        eng = rig.eng
        eng._begin_listen(heard=False)
        started = eng._listen_started
        ended = []
        eng._end_listen = lambda: ended.append("end")
        eng._abort_listen = lambda toast="": ended.append("abort")
        eng.listen_now()
        await _settle()
        assert eng.state == "listening" and eng._listen_started == started and ended == []
    run(go())


def test_listen_now_while_speaking_cancels_the_turn_then_listens():
    async def go():
        rig = _rig(speak="hold")
        eng = rig.eng
        eng.submit_text("hello")
        for _ in range(200):
            await asyncio.sleep(0)
            if eng._turn is not None and eng.state != "thinking":
                break
        eng._set_state("speaking")
        turn = eng._turn
        eng.listen_now()
        await asyncio.sleep(0.05)
        assert eng.state == "listening"
        assert turn.done() and eng._turn is None
    run(go())


def test_listen_now_while_thinking_cancels_the_turn_then_listens():
    async def go():
        eng = _rig().eng
        eng._set_state("thinking")
        eng._turn = asyncio.ensure_future(asyncio.sleep(3600))
        turn = eng._turn
        eng.listen_now()
        await asyncio.sleep(0.05)
        assert eng.state == "listening" and turn.cancelled()
    run(go())


def test_listen_now_without_voice_opens_the_keyboard():
    async def go():
        rig = _rig()
        rig.eng.voice_ok = False
        rig.eng.listen_now()
        assert rig.eng.state == "idle"
        assert ("keyboard", True) in rig.events
    run(go())


def test_tap_behaviour_unchanged():
    async def go():
        eng = _rig().eng
        eng.tap()
        assert eng.state == "listening"
        eng.tap()                                  # no speech heard: the listen is dropped
        assert eng.state == "idle"
        eng._set_state("speaking")
        eng.tap()
        await asyncio.sleep(0.05)
        assert eng.state == "idle"
    run(go())


def test_two_quick_listen_now_calls_open_one_listen_session():
    async def go():
        eng = _rig().eng
        opened = []
        real = eng._begin_listen
        eng._begin_listen = lambda *a, **k: (opened.append(1), real(*a, **k))[1]
        eng._set_state("thinking")
        eng.listen_now()
        eng.listen_now()
        await asyncio.sleep(0.05)
        assert eng.state == "listening" and len(opened) == 1
    run(go())


def test_begin_listen_cancels_the_previous_stt_session():
    async def go():
        eng = _rig().eng
        cancelled = []

        class S:
            async def feed(self, p):
                pass

            async def cancel(self):
                cancelled.append(1)
        sessions = [S(), S()]
        eng.stt = type("T", (), {"session": staticmethod(lambda cb: sessions.pop(0))})()
        eng._begin_listen(heard=False)
        eng._begin_listen(heard=False)
        await _settle()
        assert cancelled == [1]
    run(go())


def test_two_quick_typed_messages_run_one_turn_at_a_time():
    async def go():
        rig = _rig()
        eng = rig.eng
        order = []

        async def respond(text):
            order.append(("start", text))
            await asyncio.sleep(0.05)
            order.append(("end", text))
        eng._respond = respond
        eng.submit_text("one")
        eng.submit_text("two")
        await asyncio.sleep(0.3)
        assert order == [("start", "one"), ("start", "two"), ("end", "two")] or \
               order == [("start", "two"), ("end", "two")]
    run(go())


def test_voice_claim_refuses_a_busy_engine_and_releases_only_its_own_state():
    async def go():
        eng = _rig().eng
        with eng.claim_voice() as ok:
            assert ok and eng.state == "speaking"
        assert eng.state == "idle"
        eng._set_state("listening")
        with eng.claim_voice() as ok:
            assert not ok
        assert eng.state == "listening"
        eng._set_state("idle")
        with eng.claim_voice() as ok:
            assert ok
            eng._set_state("listening")          # the driver took over mid-speech
        assert eng.state == "listening"
    run(go())
