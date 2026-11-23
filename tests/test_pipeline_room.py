"""LiveKit room beside the car: join and retry, car priority, text, audio out, captions, token script. No network."""
import asyncio
import functools
import importlib.util
import json
import logging
import tempfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from pipecat.frames.frames import (
    InputAudioRawFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.tests.utils import SleepFrame, run_test

from cabin.audio import TTS_SR
from cabin.config import Settings
from cabin.engine import Engine
from cabin.pipeline import room as rm
from cabin.pipeline.listener import EngineBridge
from cabin.pipeline.room import RoomService, RoomSTT, RoomTurnGate, build_room
from test_pipeline_speaker import LIVE, FakeTTS, SpeakerHost, started

ROOT = Path(__file__).resolve().parent.parent
SECRET = "s3cr3t-value-that-must-never-be-printed"
KEYS = {"LIVEKIT_URL": "wss://example.livekit.cloud", "LIVEKIT_API_KEY": "APIkeyForTests", "LIVEKIT_API_SECRET": SECRET}


def aio(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        async def run():
            try:
                return await fn(*a, **kw)
            finally:
                while LIVE:
                    await asyncio.wait_for(LIVE.pop().stop(), 10)
        return asyncio.run(run())
    return wrapper


def settings(**env) -> Settings:
    return Settings({**Settings.load(ROOT / "tests" / "empty.env").raw, **env})


def sim_engine(**env):
    eng = Engine(settings(**env), lambda k, v: eng.emitted.append((k, v)), Path(tempfile.mkdtemp()), sim=True)
    eng.emitted, eng.said, eng.typed = [], [], []
    eng.voice_ok = True
    eng.player = SimpleNamespace(playing=False, level_db=-90.0, flush=lambda: None)

    async def respond(text):
        eng.said.append(text)
    eng._respond = respond
    eng.submit_text = eng.typed.append
    return eng


class FakeLink:
    """Records what the service sends; ``fail`` makes ``connect`` raise."""

    def __init__(self, fail=False) -> None:
        self.fail, self.connected = fail, False
        self.audio, self.data, self.clears, self.disconnects = [], [], 0, 0
        self.on_audio = self.on_text = self.on_gone = self.on_disconnected = None

    async def connect(self):
        if self.fail:
            raise ConnectionError("no route to host")
        self.connected = True

    async def disconnect(self):
        self.disconnects += 1

    async def publish_audio(self, pcm):
        self.audio.append(pcm)

    def clear_audio(self):
        self.clears += 1

    async def send_data(self, payload, *, reliable):
        self.data.append((json.loads(payload), reliable))


class Links:
    """A link factory handing out ``plan`` links in order, then healthy ones."""

    def __init__(self, *plan) -> None:
        self.plan, self.made = list(plan), []

    def __call__(self, _settings):
        link = FakeLink(fail=self.plan.pop(0) if self.plan else False)
        self.made.append(link)
        return link


async def settle(cond, tries=200):
    for _ in range(tries):
        if cond():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


async def no_sleep(_s):
    await asyncio.sleep(0)


async def joined(eng, links=None, **kw) -> tuple[RoomService, Links]:
    links = links or Links()
    svc = RoomService(settings(**KEYS), eng, link_factory=links, sleep=no_sleep, **kw)
    await svc.start()
    await settle(lambda: svc.connected)
    return svc, links


# ── switches and joining ────────────────────────────────────────────────────────────

def test_disabled_builds_nothing():
    assert build_room(settings(**KEYS), sim_engine()) is None
    assert build_room(settings(LIVEKIT_ROOM_ENABLED="false", **KEYS), sim_engine()) is None


def test_enabled_without_keys_builds_nothing(caplog):
    assert build_room(settings(LIVEKIT_ROOM_ENABLED="true"), sim_engine()) is None
    assert "LIVEKIT_URL" in caplog.text


@aio
async def test_engine_does_not_start_a_room_when_disabled():
    made = []
    eng = sim_engine()
    eng.room_link_factory = lambda s: made.append(s)
    await eng._start_room()
    assert eng.room is None and made == [] and eng.event_taps == []


@aio
async def test_engine_starts_and_closes_the_room_when_enabled():
    links = Links()
    eng = sim_engine(LIVEKIT_ROOM_ENABLED="true", **KEYS)
    eng.room_link_factory = links
    await eng._start_room()
    assert eng.room is not None and eng.room.stop in eng.closers
    await settle(lambda: eng.room.connected)
    await eng.room.stop()
    assert links.made[0].disconnects == 1 and eng.event_taps == []


@aio
async def test_join_failure_leaves_the_car_alone_and_retries_with_backoff():
    eng = sim_engine()
    links = Links(True, True, False)
    delays = []

    async def sleep(s):
        delays.append(s)
        await asyncio.sleep(0)
    svc = RoomService(settings(**KEYS), eng, link_factory=links, sleep=sleep)
    await svc.start()
    await settle(lambda: svc.connected)
    assert delays == [1.0, 2.0] and svc.retry_delays == [1.0, 2.0]
    assert [k for k, _ in eng.emitted if k == "toast"] == ["toast"]          # once, not per attempt
    assert eng.state == "idle" and eng.said == [] and svc.joins == 1
    await svc.stop()


@aio
async def test_a_lost_connection_rejoins():
    eng = sim_engine()
    svc, links = await joined(eng)
    links.made[0].on_disconnected()
    await settle(lambda: len(links.made) == 2 and svc.connected and svc.link is links.made[1])
    assert links.made[0].disconnects >= 1 and svc.joins == 2
    await svc.stop()


# ── input and car priority ──────────────────────────────────────────────────────────

def speech(n=3):
    audio = InputAudioRawFrame(audio=(1000).to_bytes(2, "little", signed=True) * 1280, sample_rate=16000, num_channels=1)
    return [VADUserStartedSpeakingFrame(start_secs=0.2), *[audio] * n, VADUserStoppedSpeakingFrame(stop_secs=0.2),
            SleepFrame(0.3)]


async def run_room_speech(eng, text="turn the heat up", frames=None, **gate_kw):
    gate = RoomTurnGate(eng, **gate_kw)
    stt = RoomSTT(lambda pcm: text)
    await run_test(Pipeline([stt, EngineBridge(gate)]), frames_to_send=frames or speech())
    return gate


@aio
async def test_remote_speech_while_idle_runs_respond_once():
    eng = sim_engine()
    await run_room_speech(eng)
    assert eng.said == ["turn the heat up"] and eng._listen_session is None
    assert ("user", {"text": "turn the heat up", "partial": False}) in eng.emitted


@aio
async def test_remote_speech_is_ignored_while_the_car_has_a_turn(caplog):
    caplog.set_level(logging.INFO, logger="pipeline.room")
    for state in ("listening", "thinking", "speaking"):
        eng = sim_engine()
        eng.state = state
        await run_room_speech(eng)
        assert eng.said == [] and eng.state == state, state
        assert eng.emitted == [], state                                  # no partials, no user line
    assert "room speech ignored" in caplog.text


@aio
async def test_car_turn_is_not_cut_by_room_speech_even_with_barge_in():
    eng = sim_engine()
    eng.state, eng.barge_in = "speaking", True
    barged = []
    eng.voice_barge_in = lambda remote=False: barged.append(remote)
    await run_room_speech(eng)
    assert barged == [] and eng.said == []


@aio
async def test_room_barge_in_over_a_room_reply_needs_barge_in():
    for barge_in, expect in ((True, [True]), (False, [])):
        eng = sim_engine()
        eng.barge_in = barge_in
        barged = []
        eng.voice_barge_in = lambda remote=False, log=barged: log.append(remote)
        gate = RoomTurnGate(eng)
        gate.voice_started()                                             # the room starts a turn
        eng.state = "speaking"
        await run_test(Pipeline([EngineBridge(gate)]), frames_to_send=[VADUserStartedSpeakingFrame(start_secs=0.2),
                                                                      SleepFrame(0.1)])
        assert barged == expect, barge_in


@aio
async def test_second_room_speech_joins_the_listening_turn():
    eng = sim_engine()
    gate = RoomTurnGate(eng)
    gate.voice_started()
    assert eng.state == "listening" and gate.state == "listening"
    gate.voice_started()
    assert eng.state == "listening"
    gate.voice_stopped()
    assert gate.voice_respond("find coffee") is True
    await eng._turn
    assert eng.said == ["find coffee"]


@aio
async def test_a_finished_room_turn_gives_the_engine_back():
    eng = sim_engine()
    gate = RoomTurnGate(eng)
    gate.voice_started()
    eng._set_state("idle", "")
    assert gate.state == "idle" and not gate.owns_turn
    eng.state = "thinking"                                               # a car turn now
    assert gate.state == "busy" and gate.voice_respond("hello") is False


@aio
async def test_only_the_first_remote_microphone_is_heard():
    eng = sim_engine()
    heard = []
    stub = SimpleNamespace(push_pcm=lambda b, db=None: heard.append(b), start=None, stop=None)

    async def start():
        return True

    async def stop():
        pass
    stub.start, stub.stop = start, stop
    svc, links = await joined(eng, listener_factory=lambda gate: stub)
    link = links.made[0]
    link.on_audio("phone", b"a")
    link.on_audio("other", b"b")
    link.on_audio("phone", b"c")
    assert heard == [b"a", b"c"]
    link.on_gone("phone")
    link.on_audio("other", b"d")
    assert heard == [b"a", b"c", b"d"]
    await svc.stop()


@aio
async def test_data_channel_text_becomes_a_typed_turn():
    eng = sim_engine()
    svc, links = await joined(eng)
    links.made[0].on_text("phone", "where is the nearest charger")
    assert eng.typed == ["where is the nearest charger"] and svc.gate.owns_turn
    await svc.stop()


@aio
async def test_text_is_ignored_while_the_car_has_a_turn_and_from_nova_itself(caplog):
    caplog.set_level(logging.INFO, logger="pipeline.room")
    eng = sim_engine()
    svc, links = await joined(eng)
    links.made[0].on_text(rm.IDENTITY, "echo of ourselves")
    eng.state = "thinking"
    links.made[0].on_text("phone", "hello")
    assert eng.typed == [] and "room text ignored" in caplog.text
    await svc.stop()


def test_text_messages_parse_plain_and_json():
    assert rm.parse_text_message(b" hello ") == "hello"
    assert rm.parse_text_message(b'{"type":"text","text":"hi there"}') == "hi there"
    assert rm.parse_text_message(b'{"type":"user","text":"our own caption"}') == ""
    assert rm.parse_text_message(b"\xff\xfe") == ""


# ── output ──────────────────────────────────────────────────────────────────────────

class FakeRoomOut:
    def __init__(self) -> None:
        self.audio, self.clears = [], 0

    def publish_audio(self, pcm):
        self.audio.append(pcm)

    def clear_audio(self):
        self.clears += 1


@aio
async def test_tts_audio_reaches_the_player_and_the_room_resampled():
    host, out = SpeakerHost(FakeTTS()), FakeRoomOut()
    sp = await started(host, room=out)
    await sp.say("Hello there.")
    assert await sp.wait_done(5)
    played = sum(n for n, sr in host.player.calls)
    assert all(sr == TTS_SR for _, sr in host.player.calls)
    published = sum(len(b) for b in out.audio)
    assert published > 0 and abs(published - 2 * played) < 0.05 * 2 * played      # 24 kHz in, 48 kHz out
    samples = np.frombuffer(b"".join(out.audio), dtype=np.int16)
    assert abs(float(np.median(samples[len(samples) // 4: 3 * len(samples) // 4])) - 1000) < 60   # level kept


@aio
async def test_interrupt_flushes_the_room_output():
    gate = asyncio.Event()
    host, out = SpeakerHost(FakeTTS(gate)), FakeRoomOut()
    sp = await started(host, room=out)
    await sp.say("A long first sentence.")
    await settle(lambda: out.audio)
    before = sum(len(b) for b in out.audio)
    await sp.interrupt()
    await settle(lambda: out.clears >= 1)
    gate.set()
    await asyncio.sleep(0.2)
    assert sum(len(b) for b in out.audio) == before                       # stale audio never reached the room


@aio
async def test_cancel_turn_clears_the_room_track():
    eng = sim_engine()
    svc, links = await joined(eng)
    eng.room = svc
    await eng._cancel_turn()
    assert links.made[0].clears >= 1
    await svc.stop()


@aio
async def test_published_audio_is_cut_into_20ms_frames_and_dropped_on_clear():
    eng = sim_engine()
    svc, links = await joined(eng)
    link = links.made[0]
    svc.publish_audio(b"\x01\x00" * 960 * 3)
    await settle(lambda: len(link.audio) == 3)
    assert {len(b) for b in link.audio} == {1920}
    svc.clear_audio()
    svc.publish_audio(b"\x02\x00" * 960)
    await settle(lambda: len(link.audio) == 4)
    await svc.stop()


@aio
async def test_audio_is_not_queued_while_the_room_is_down():
    eng = sim_engine()
    svc = RoomService(settings(**KEYS), eng, link_factory=Links(True, True, True, True), sleep=no_sleep)
    svc.publish_audio(b"\x00\x00" * 100)
    assert not svc._out


# ── captions ────────────────────────────────────────────────────────────────────────

@aio
async def test_user_and_reply_captions_are_published():
    eng = sim_engine()
    svc, links = await joined(eng, clock=iter(range(0, 1000, 10)).__next__)
    eng.event_taps[0]("user", {"text": "turn the", "partial": True})
    eng.event_taps[0]("user", {"text": "turn the heat up", "partial": False})
    eng.event_taps[0]("reply", "Sure, setting")
    eng.event_taps[0]("reply", "Sure, setting it to 72.")
    eng.event_taps[0]("state", "idle")
    await svc.drain()
    msgs = [m for m, _ in links.made[0].data]
    assert msgs[0] == {"type": "user", "text": "turn the", "final": False}
    assert {"type": "user", "text": "turn the heat up", "final": True} in msgs
    assert msgs[-1] == {"type": "reply", "text": "Sure, setting it to 72.", "final": True}
    assert any(m["type"] == "reply" and not m["final"] for m in msgs)
    assert [r for m, r in links.made[0].data if m["final"]] == [True, True]       # finals go reliably
    await svc.stop()


@aio
async def test_engine_events_reach_the_room_through_the_tap():
    eng = sim_engine()
    svc, links = await joined(eng)
    eng.emit("user", {"text": "hello", "partial": False})
    await svc.drain()
    assert links.made[0].data[0][0] == {"type": "user", "text": "hello", "final": True}
    await svc.stop()


# ── token script ────────────────────────────────────────────────────────────────────

def load_script():
    spec = importlib.util.spec_from_file_location("livekit_token", ROOT / "scripts" / "livekit_token.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_token_script_prints_a_join_link_and_never_the_secret(capsys):
    lines = []
    code = load_script().main(["--identity", "phone", "--room", "demo"], settings(**KEYS), out=lines.append)
    text = "\n".join(lines) + capsys.readouterr().out
    assert code == 0 and "meet.livekit.io/custom" in text and "token:" in text
    assert SECRET not in text and KEYS["LIVEKIT_API_KEY"] not in text
    import base64
    token = next(line.split(":", 1)[1].strip() for line in lines if line.startswith("token:"))
    claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
    assert claims["sub"] == "phone" and claims["video"]["room"] == "demo" and claims["video"]["roomJoin"]


def test_token_script_without_keys_fails_without_printing(capsys):
    assert load_script().main([], settings()) == 2
    assert "LIVEKIT_API_SECRET" in capsys.readouterr().err


def test_room_turn_reaches_the_model_and_speaks_its_reply(brain):
    from respond_rig import ScriptedLLM, said, text
    from respond_rig import run as rig_run
    rig = brain(llm=ScriptedLLM([text("Good morning to you.")]))
    eng = rig.eng
    eng.listener, eng.voice_ok = SimpleNamespace(), True
    gate = RoomTurnGate(eng)

    async def go():
        await rig.ready()
        gate.voice_started()
        gate.voice_stopped()
        assert gate.voice_respond("good morning") is True
        await eng._turn
    rig_run(go())
    assert said(rig) == ["Good morning to you."] and eng.state == "idle" and len(rig.llm.seen) == 1
