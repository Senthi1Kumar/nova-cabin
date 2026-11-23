"""Session server core: tokens, admission, car priority, RTVI messages, idle and cleanup. Fake transports, no network."""
import asyncio
import functools
import json
import logging
import time
from types import SimpleNamespace

import pytest
from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    InputTransportMessageFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    OutputTransportMessageUrgentFrame,
    StartFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from cabin.pipeline.room import OUT_RATE
from cabin.server import auth
from cabin.server.session import AudioFanout, SessionManager, SessionRefused, SessionTurnGate
from test_pipeline_room import settle, sim_engine
from test_pipeline_room import settings as make_settings
from test_pipeline_speaker import LIVE

SECRET = "a-test-secret-that-is-at-least-32-characters-long"
SAID = "unlock the secret garage code seven seven"


# ── tokens ───────────────────────────────────────────────────────────────────────────

def test_token_roundtrip_carries_the_claims():
    token = auth.mint_token(SECRET, subject="phone", ttl_s=60, now=1000.0)
    claims = auth.verify_token(SECRET, token, now=1010.0)
    assert (claims.sub, claims.iat, claims.exp) == ("phone", 1000.0, 1060.0)
    assert SECRET not in token


@pytest.mark.parametrize("token", ["", "garbage", "n1.only.two.too.many", "n2.e30.AAAA", "n1.!!!.???"])
def test_malformed_tokens_are_refused(token):
    with pytest.raises(auth.AuthError) as e:
        auth.verify_token(SECRET, token)
    assert e.value.reason in ("malformed", "bad_signature")


def test_a_token_signed_with_another_secret_is_refused():
    token = auth.mint_token("another-secret-that-is-long-enough-too", ttl_s=60)
    with pytest.raises(auth.AuthError) as e:
        auth.verify_token(SECRET, token)
    assert e.value.reason == "bad_signature"


def test_a_tampered_payload_is_refused():
    head, body, sig = auth.mint_token(SECRET, subject="phone", ttl_s=60).split(".")
    forged = auth._b64(json.dumps({"sub": "root", "iat": 0, "exp": 9e12, "jti": "x"}).encode())
    with pytest.raises(auth.AuthError) as e:
        auth.verify_token(SECRET, f"{head}.{forged}.{sig}")
    assert e.value.reason == "bad_signature"


def test_an_expired_token_is_refused():
    token = auth.mint_token(SECRET, ttl_s=60, now=time.time() - 120)
    with pytest.raises(auth.AuthError) as e:
        auth.verify_token(SECRET, token)
    assert e.value.reason == "expired"


def test_weak_or_missing_secrets_cannot_mint_or_verify():
    assert auth.secret_problem("") and auth.secret_problem("short")
    assert auth.secret_problem(SECRET) == ""
    with pytest.raises(ValueError):
        auth.mint_token("short")
    with pytest.raises(auth.AuthError) as e:
        auth.verify_token("", "n1.a.b")
    assert e.value.reason == "server_not_configured"


def test_the_lifetime_is_capped():
    with pytest.raises(ValueError):
        auth.mint_token(SECRET, ttl_s=auth.MAX_TTL_S + 1)
    with pytest.raises(ValueError):
        auth.mint_token(SECRET, ttl_s=0)


def test_bearer_header_parsing():
    assert auth.bearer("Bearer abc") == "abc" and auth.bearer("bearer abc") == "abc"
    assert auth.bearer("Basic abc") == "" and auth.bearer(None) == ""


# ── rig ──────────────────────────────────────────────────────────────────────────────

MANAGERS: list[SessionManager] = []


def aio(fn):
    """Run an async test; whatever sessions it left open are closed first, so a failing test cannot hang the loop."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        async def run():
            try:
                return await fn(*a, **kw)
            finally:
                while MANAGERS:
                    await asyncio.wait_for(MANAGERS.pop().close_all(), 15)
                while LIVE:
                    await asyncio.wait_for(LIVE.pop().stop(), 10)
        return asyncio.run(run())
    return wrapper


def track(manager: SessionManager) -> SessionManager:
    MANAGERS.append(manager)
    return manager


class Recorder(FrameProcessor):
    """transport.output(): keeps what would reach the client."""

    def __init__(self):
        super().__init__()
        self.audio: list[bytes] = []
        self.interruptions = 0
        self.messages: list[dict] = []
        self.started = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, StartFrame):
            self.started = True
        elif isinstance(frame, OutputAudioRawFrame):
            self.audio.append(frame.audio)
        elif isinstance(frame, InterruptionFrame):
            self.interruptions += 1
        elif isinstance(frame, OutputTransportMessageUrgentFrame):
            self.messages.append(frame.message)
        await self.push_frame(frame, direction)

    def server(self, type_=None):
        out = [m["data"] for m in self.messages if m.get("type") == "server-message"]
        return [d for d in out if type_ is None or d.get("type") == type_]


class Passthrough(FrameProcessor):
    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class FakeTransport:
    def __init__(self):
        self._in, self.out = Passthrough(), Recorder()

    def input(self):
        return self._in

    def output(self):
        return self.out


def claims(sub="phone"):
    return auth.Claims(sub=sub, iat=0.0, exp=1e12, jti="j")


def no_front(_settings, **_kw):
    return SimpleNamespace(before_stt=[], after_stt=[])


def make_manager(eng, *, transcribe=lambda pcm: SAID, **kw):
    kw.setdefault("frontend_factory", no_front)
    return track(SessionManager(make_settings(), eng, transcribe=transcribe, **kw))


async def open_session(eng, manager=None, **kw):
    manager = manager or make_manager(eng, **kw)
    session = manager.admit(claims(), "test")
    transport = FakeTransport()
    task = manager.start(session, transport)
    await settle(lambda: transport.out.started)
    session.mark_connected()
    return manager, session, transport, task


async def close(session, task):
    await session.stop("test")
    await asyncio.wait_for(task, 10)


def remote_turn(eng, state):
    """The engine in ``state`` with a turn the remote client started."""
    eng.state = state
    eng._remote_turn = True


def speech(n=3):
    audio = InputAudioRawFrame(audio=(1000).to_bytes(2, "little", signed=True) * 1280, sample_rate=16000, num_channels=1)
    return [VADUserStartedSpeakingFrame(start_secs=0.2), *[audio] * n, VADUserStoppedSpeakingFrame(stop_secs=0.2)]


def rtvi_message(type_, data=None, id_="m1"):
    return InputTransportMessageFrame(message={"label": "rtvi-ai", "type": type_, "id": id_, "data": data or {}})


# ── admission ────────────────────────────────────────────────────────────────────────

@aio
async def test_a_second_session_is_refused_until_the_first_ends():
    eng = sim_engine()
    manager, first, _t, task = await open_session(eng)
    with pytest.raises(SessionRefused) as e:
        manager.admit(claims("tablet"), "test")
    assert e.value.reason == "busy"
    await close(first, task)
    assert manager.sessions == {}
    again = manager.admit(claims("tablet"), "test")
    again.manager.release(again)


@aio
async def test_the_client_handshake_gets_bot_ready():
    eng = sim_engine()
    _m, session, transport, task = await open_session(eng)
    await session.worker.queue_frame(rtvi_message("client-ready", {"version": "1.0.0", "about": {"library": "test"}}))
    await settle(lambda: any(m.get("type") == "bot-ready" for m in transport.out.messages))
    await close(session, task)


# ── turns and car priority ───────────────────────────────────────────────────────────

@aio
async def test_remote_speech_while_the_engine_is_idle_runs_a_turn():
    eng = sim_engine()
    _m, session, _t, task = await open_session(eng)
    await session.worker.queue_frames(speech())
    await settle(lambda: eng.said == [SAID])
    await close(session, task)


@aio
async def test_remote_speech_is_ignored_while_the_car_has_the_turn(caplog):
    eng = sim_engine()
    eng.state = "thinking"                                   # a car turn
    _m, session, _t, task = await open_session(eng)
    with caplog.at_level(logging.DEBUG):
        await session.worker.queue_frames(speech())
        await asyncio.sleep(0.4)
    assert eng.said == []
    assert SAID not in caplog.text
    await close(session, task)


@aio
async def test_typed_text_goes_through_the_gate_and_a_refusal_is_reported():
    eng = sim_engine()
    _m, session, transport, task = await open_session(eng)
    await session.worker.queue_frame(rtvi_message("send-text", {"content": "what time is it"}))
    await settle(lambda: eng.typed == ["what time is it"])
    eng.typed.clear()
    eng.state = "speaking"                                   # the car (or someone else) now owns the engine
    session.gate.release()
    await session.worker.queue_frame(rtvi_message("send-text", {"content": "and the weather"}, id_="m2"))
    await settle(lambda: transport.out.server("nova.refused"))
    assert eng.typed == []
    await close(session, task)


@aio
async def test_a_car_barge_in_over_a_remote_reply_takes_the_turn_and_cuts_the_audio():
    eng = sim_engine()
    manager, session, transport, task = await open_session(eng)
    await session.worker.queue_frames(speech())
    await settle(lambda: eng.said == [SAID])
    remote_turn(eng, "speaking")
    assert session.gate.owns_turn
    manager.publish_audio(b"\x01\x00" * 480)
    await settle(lambda: transport.out.audio)
    # the car driver speaks: the engine starts a turn that is not remote and cancels the reply
    eng._remote_turn = False
    assert not session.gate.owns_turn
    manager.publish_audio(b"\x01\x00" * 480)                  # no longer the session's turn: not delivered
    manager.clear_audio()
    await settle(lambda: transport.out.interruptions >= 1)
    assert len(transport.out.audio) == 1
    await close(session, task)


@aio
async def test_audio_reaches_the_client_only_for_the_sessions_own_turn():
    eng = sim_engine()
    manager, session, transport, task = await open_session(eng)
    eng.state = "speaking"                                   # a car reply
    manager.publish_audio(b"\x01\x00" * 480)
    await asyncio.sleep(0.1)
    assert transport.out.audio == []
    await close(session, task)


@aio
async def test_a_remote_reply_is_audible_to_the_client_at_the_published_rate():
    eng = sim_engine()
    manager, session, transport, task = await open_session(eng)
    await session.worker.queue_frames(speech())
    await settle(lambda: eng.said == [SAID])
    remote_turn(eng, "speaking")
    manager.publish_audio(b"\x02\x00" * 960)
    await settle(lambda: transport.out.audio)
    assert transport.out.audio == [b"\x02\x00" * 960]
    await close(session, task)
    assert OUT_RATE == 48000


# ── events to the client ─────────────────────────────────────────────────────────────

@aio
async def test_cards_and_captions_of_the_sessions_turn_reach_the_client():
    eng = sim_engine()
    _m, session, transport, task = await open_session(eng)
    await session.worker.queue_frames(speech())
    await settle(lambda: eng.said == [SAID])
    remote_turn(eng, "thinking")
    eng._emit_traced("user", {"text": "turn the heat up"})
    eng._emit_traced("card", {"title": "Climate", "rows": [["Temp", "21"]]})
    eng._emit_traced("checkout", {"secret": "card number"})   # never leaves the car
    eng._emit_traced("reply", "Done, 21 degrees.")
    eng._emit_traced("state", "idle")
    await settle(lambda: any(d.get("role") == "reply" and d["final"] for d in transport.out.server("nova.caption")))
    kinds = [(d["type"], d.get("kind") or d.get("role")) for d in transport.out.server()]
    assert ("nova.event", "card") in kinds and ("nova.caption", "user") in kinds
    assert ("nova.caption", "reply") in kinds
    assert not any(d.get("kind") == "checkout" for d in transport.out.server())
    final = [d for d in transport.out.server("nova.caption") if d["role"] == "reply"][-1]
    assert final["final"] is True and final["text"] == "Done, 21 degrees."
    await close(session, task)


@aio
async def test_the_cars_own_turn_is_never_shown_to_the_client():
    eng = sim_engine()
    _m, session, transport, task = await open_session(eng)
    eng.state = "thinking"                                   # the car's turn
    eng._emit_traced("user", {"text": "where is my car parked"})
    eng._emit_traced("card", {"title": "Parking"})
    eng._emit_traced("reply", "Level 2")
    await asyncio.sleep(0.2)
    assert transport.out.server() == []
    await close(session, task)


@aio
async def test_a_typed_claim_ends_when_the_engine_shows_other_text():
    eng = sim_engine()
    gate = SessionTurnGate(eng)
    gate.submit_text("hello there")
    eng.state = "thinking"
    assert gate.owns_turn
    gate.note_user_text("hello there")
    assert gate.owns_turn
    gate.note_user_text("something the driver typed")
    assert not gate.owns_turn


def test_oversized_and_unserialisable_messages_are_dropped():
    eng = sim_engine()
    session = make_manager(eng).admit(claims(), "test")
    session.notify("nova.event", kind="card", value="x" * 40000)
    assert session._outbox.empty()
    session.notify("nova.event", kind="card", value={"ok": object()})     # str() fallback keeps it JSON
    assert session._outbox.qsize() == 1


# ── lifetime ─────────────────────────────────────────────────────────────────────────

@aio
async def test_an_idle_session_is_closed_and_releases_its_slot():
    eng = sim_engine()
    manager, session, _t, task = await open_session(eng, idle_timeout_s=0.2)
    await asyncio.wait_for(task, 5)
    assert session.reason == "idle" and manager.sessions == {} and session.closed.is_set()


@aio
async def test_a_client_that_never_connects_loses_the_slot():
    eng = sim_engine()
    manager = make_manager(eng, connect_timeout_s=0.2)
    session = manager.admit(claims(), "test")
    task = manager.start(session, FakeTransport())
    await asyncio.wait_for(task, 5)
    assert session.reason == "connect_timeout" and manager.sessions == {}


@aio
async def test_a_session_that_ends_mid_turn_gives_the_engine_back():
    eng = sim_engine()
    _m, session, _t, task = await open_session(eng)
    session.gate.voice_started()
    assert eng.state == "listening" and session.gate.owns_turn
    await close(session, task)
    assert eng.state == "idle" and not session.gate.owns_turn


@aio
async def test_cleanup_leaves_no_tasks_and_no_event_tap():
    eng = sim_engine()
    await asyncio.sleep(0)
    before = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}
    taps = len(eng.event_taps)
    manager, session, transport, task = await open_session(eng)
    await session.worker.queue_frames(speech())
    await settle(lambda: eng.said == [SAID])
    eng._emit_traced("card", {"title": "x"})
    assert len(eng.event_taps) == taps + 1
    await close(session, task)
    await asyncio.sleep(0.05)
    leaked = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()} - before
    assert not leaked, leaked
    assert len(eng.event_taps) == taps and manager.sessions == {}


@aio
async def test_close_all_ends_a_running_session():
    eng = sim_engine()
    manager, session, _t, task = await open_session(eng)
    await manager.close_all()
    assert task.done() and manager.sessions == {} and session.reason == "server_stopping"


# ── logs ─────────────────────────────────────────────────────────────────────────────

@aio
async def test_no_message_text_reaches_the_logs(caplog):
    secret_words = "ZEBRA-PASSPHRASE-4471"
    eng = sim_engine()
    with caplog.at_level(logging.DEBUG):
        manager, session, transport, task = await open_session(eng, transcribe=lambda pcm: secret_words)
        await session.worker.queue_frames(speech())
        await settle(lambda: eng.said == [secret_words])
        remote_turn(eng, "thinking")
        eng._emit_traced("user", {"text": secret_words})
        eng._emit_traced("reply", f"you said {secret_words}")
        eng._emit_traced("card", {"title": secret_words})
        eng._emit_traced("state", "idle")
        await settle(lambda: transport.out.server("nova.caption"))
        session.gate.release()
        eng.state = "speaking"                               # a car turn now: remote text must be refused quietly
        session.gate.submit_text(secret_words)
        await close(session, task)
    assert secret_words not in caplog.text


# ── output fan-out ───────────────────────────────────────────────────────────────────

def test_fanout_reaches_every_output_and_skips_none():
    got = []

    class Out:
        def __init__(self, tag):
            self.tag = tag

        def publish_audio(self, pcm):
            got.append((self.tag, pcm))

        def clear_audio(self):
            got.append((self.tag, None))

    fan = AudioFanout(Out("a"), None, Out("b"))
    fan.publish_audio(b"x")
    fan.clear_audio()
    assert got == [("a", b"x"), ("b", b"x"), ("a", None), ("b", None)]
