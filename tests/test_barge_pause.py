"""Pause, verify, then resume or cancel: the rules, the player's pause/resume, and the engine on both turn loops."""
import asyncio
import logging
import time

import numpy as np
import pytest
from pipecat.frames.frames import InputAudioRawFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.tests.utils import SleepFrame, run_test

from cabin import audio
from cabin.brain.barge import is_false_interruption
from cabin.pipeline.echo import EchoGate
from cabin.pipeline.listener import EngineBridge
from respond_rig import FakePlayer, ScriptedLLM, run, text
from test_pipeline_listener import FakeEngine, aio, pcm


# ── the rules ────────────────────────────────────────────────────
@pytest.mark.parametrize("said", ["", "   ", "...", "a", "7", "hmm", "Hmm.", "okay", "uh-huh", "yeah", "mm-hmm",
                                  "um", "okay yeah", "uh huh", "Mm."])
def test_false_interruptions(said):
    assert is_false_interruption(said, 1.2)


@pytest.mark.parametrize("said", ["stop", "stop, navigate home", "navigate home", "what about the other one",
                                  "okay navigate home", "no", "wait", "cancel that"])
def test_real_interruptions(said):
    assert not is_false_interruption(said, 1.2)


def test_audio_shorter_than_half_a_second_is_false_unless_it_is_a_stop_word():
    assert is_false_interruption("tea", 0.3)
    assert is_false_interruption("navigate", 0.49)
    assert not is_false_interruption("navigate", 0.5)
    assert not is_false_interruption("stop", 0.2)
    assert not is_false_interruption("navigate home", None)


# ── the player ───────────────────────────────────────────────────
def pcm_s(seconds, sr=audio.TTS_SR):
    return (np.ones(int(sr * seconds)) * 2000).astype(np.int16).tobytes()


def test_pause_holds_the_position_and_resume_continues_from_it():
    p = audio.Player(None)
    p.enqueue(pcm_s(1.0))
    time.sleep(0.25)
    assert p.pause() and p.paused and p.playing
    at = p.position_s
    remaining = p.remaining_s
    assert 0.15 < at < 0.5
    time.sleep(0.3)
    assert p.paused and p.playing
    assert p.position_s == at and p.remaining_s == remaining                    # nothing was consumed while paused
    held = p.resume()
    assert held >= 0.25 and not p.paused
    time.sleep(0.15)
    assert p.position_s > at
    assert p.playing                                                            # most of the second is still to play
    deadline = time.monotonic() + 3
    while p.playing and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not p.playing and not p.paused


def test_pause_does_not_flush_and_a_pause_with_nothing_playing_is_refused():
    p = audio.Player(None)
    assert p.pause() is False
    p.enqueue(pcm_s(0.5))
    assert p.pause()
    assert p.pause() is False                                                    # already paused
    assert p.remaining_s > 0.4
    assert p.resume() >= 0 and p.resume() == 0.0


def test_flush_while_paused_clears_the_pause():
    p = audio.Player(None)
    p.enqueue(pcm_s(0.5))
    p.pause()
    p.flush()
    assert not p.paused and not p.playing


def test_chunks_queued_during_a_pause_keep_one_timeline_after_resume():
    p = audio.Player(None)
    first = p.enqueue(pcm_s(0.4))
    p.pause()
    time.sleep(0.3)
    p.enqueue(pcm_s(0.4))
    p.resume()
    start = p.enqueue(pcm_s(0.4))
    # the third chunk is audible after the 0.8 s still queued, from now
    assert abs(start - (time.monotonic() + p.remaining_s - 0.4)) < 0.1
    assert start > first + 0.7


def test_paused_player_outputs_silence_and_does_not_report_drained():
    p = audio.Player(None)
    drained = []
    p.on_drained = lambda: drained.append(1)
    p.enqueue(pcm_s(0.2), final=True)
    p.pause()
    time.sleep(0.4)
    assert not drained
    out = p._pull(480)
    assert not out.any()
    p.resume()
    time.sleep(0.5)
    assert drained


# ── the bridge ───────────────────────────────────────────────────
class HoldEngine(FakeEngine):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.state = "speaking"
        self.barge_holding = False
        self.calls = []

    def voice_barge_in(self):
        self.barged += 1
        self.barge_holding = True

    def voice_barge_stopped(self):
        self.calls.append("stopped")

    def voice_barge_final(self, text, audio_s=None):
        self.calls.append(("final", text, audio_s))
        self.barge_holding = False
        return True


@aio
async def test_bridge_passes_the_speech_length_and_the_final_text_to_the_held_reply(monkeypatch):
    import sys
    from test_pipeline_stt_transcribe import FakeTranscribe
    mod = FakeTranscribe()
    mod.scripts = [["hmm"]]
    monkeypatch.setitem(sys.modules, "transcribe_cpp", mod)
    from cabin.pipeline.stt_transcribe import TranscribeCppSTTService
    eng = HoldEngine()
    stt = TranscribeCppSTTService(model_path="m", warm_up=False)
    bridge = EngineBridge(eng, final_timeout_s=5)
    await run_test(Pipeline([stt, bridge]), frames_to_send=[
        VADUserStartedSpeakingFrame(start_secs=0.2), pcm(), SleepFrame(0.3), pcm(),
        VADUserStoppedSpeakingFrame(stop_secs=0.2), SleepFrame(0.2)])
    assert eng.barged == 1 and eng.calls[0] == "stopped"
    kind, said, audio_s = eng.calls[1]
    assert kind == "final" and said == "hmm" and 0.25 < audio_s < 1.5
    assert eng.responded == []                                                   # not handled as a normal turn


@aio
async def test_echo_still_withheld_so_no_pause_starts():
    eng = HoldEngine()
    gate = EchoGate(accepting=lambda: True)
    bridge = EngineBridge(eng)
    loud_playback = InputAudioRawFrame(audio=(np.random.default_rng(1).standard_normal(320) * 300).astype(np.int16).tobytes(),
                                       sample_rate=16000, num_channels=1)
    loud_playback.playback_db = -20.0
    await run_test(Pipeline([gate, bridge]), frames_to_send=[
        loud_playback, VADUserStartedSpeakingFrame(start_secs=0.2), SleepFrame(0.05),
        VADUserStoppedSpeakingFrame(stop_secs=0.2), SleepFrame(0.05)])
    assert eng.barged == 0 and eng.calls == [] and gate.suppressed == 1


# ── the engine, on both turn loops ───────────────────────────────
class HoldPlayer(FakePlayer):
    """A player that is audible until flushed, with the pause/resume surface of the real one."""

    def __init__(self):
        super().__init__()
        self.paused, self.pauses, self.resumes, self.position_s = False, 0, 0, 1.25

    @property
    def playing(self):
        return True

    def pause(self):
        if self.paused:
            return False
        self.paused, self.pauses = True, self.pauses + 1
        return True

    def resume(self):
        if not self.paused:
            return 0.0
        self.paused, self.resumes = False, self.resumes + 1
        return 0.1


async def speaking(brain, **kw):
    """A turn whose reply is being spoken (and never ends), on the given loop kind."""
    rig = brain(llm=ScriptedLLM([text("Here is a long answer for you. "), ("pause",), text("And it goes on and on.")],
                                [text("Heading home now.")]), speak="hold", **kw)
    eng = rig.eng
    eng.player = HoldPlayer()
    eng.barge_in, eng.voice_ok = True, True
    task = asyncio.ensure_future(rig.turn("tell me something long"))
    for _ in range(300):
        await asyncio.sleep(0.01)
        if eng.state == "speaking":
            break
    assert eng.state == "speaking"
    eng.player.flushes = 0                                  # the turn's own start flushes once
    return rig, task


async def finish(rig, task):
    await rig.eng._cancel_turn()
    try:
        await asyncio.wait_for(task, 5)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        pass


def test_speech_over_the_reply_pauses_it_and_leaves_the_turn_running(brain, caplog):
    async def go():
        rig, task = await speaking(brain)
        eng = rig.eng
        with caplog.at_level(logging.INFO, logger="engine"):
            eng.voice_barge_in()
        assert eng.player.paused and eng.player.flushes == 0 and eng.barge_holding
        assert eng.state == "speaking" and eng._turn is not None and not eng._turn.done()
        assert any("paused at 1.25s" in r.getMessage() for r in caplog.records)
        await finish(rig, task)
    run(go())


@pytest.mark.parametrize("said,audio_s", [("hmm", 1.0), ("", 0.8), ("a", 0.9), ("okay", 1.0), ("mm-hmm", 1.0),
                                          ("navigate", 0.3)])
def test_false_interruption_resumes_the_reply_from_where_it_paused(brain, said, audio_s):
    async def go():
        rig, task = await speaking(brain)
        eng = rig.eng
        eng.voice_barge_in()
        assert eng.voice_barge_final(said, audio_s) is True
        assert not eng.player.paused and eng.player.resumes == 1 and eng.player.flushes == 0
        assert not eng.barge_holding and eng.state == "speaking"
        assert eng._turn is not None and not eng._turn.done()
        assert len(rig.llm.seen) == 1                                            # no new turn
        await finish(rig, task)
    run(go())


def test_a_real_request_cancels_the_reply_and_becomes_the_next_turn(brain):
    async def go():
        rig, task = await speaking(brain)
        eng = rig.eng
        old = eng._turn
        eng.voice_barge_in()
        assert eng.voice_barge_final("stop, navigate home", 1.6) is True
        for _ in range(300):
            await asyncio.sleep(0.01)
            if len(rig.llm.seen) == 2:
                break
        assert old.done() or old.cancelled()
        assert eng.player.resumes == 0 and eng.player.flushes >= 1 and not eng.player.paused
        last_user = [m for m in rig.llm.seen[1] if m["role"] == "user"][-1]
        assert last_user["content"] == "stop, navigate home"
        assert ("user", {"text": "stop, navigate home", "partial": False}) in rig.events
        assert not eng.barge_holding
        await finish(rig, task)
        await finish(rig, task)
    run(go())


def test_no_transcript_within_the_timeout_after_speech_ends_resumes(brain):
    async def go():
        rig, task = await speaking(brain)
        eng = rig.eng
        eng.barge_verify_s = 0.1
        eng.voice_barge_in()
        await asyncio.sleep(0.3)
        assert eng.player.paused and eng.barge_holding                           # the driver is still talking
        eng.voice_barge_stopped()
        await asyncio.sleep(0.25)
        assert not eng.player.paused and eng.player.resumes == 1 and not eng.barge_holding
        await finish(rig, task)
    run(go())


def test_speech_again_before_the_transcript_stops_the_verification_clock(brain):
    async def go():
        rig, task = await speaking(brain)
        eng = rig.eng
        eng.barge_verify_s = 0.2
        eng.voice_barge_in()
        eng.voice_barge_stopped()
        await asyncio.sleep(0.1)
        eng.voice_barge_in()                                                     # the driver went on talking
        await asyncio.sleep(0.4)
        assert eng.player.paused and eng.barge_holding
        await finish(rig, task)
    run(go())


def test_without_audio_playing_or_with_verification_off_the_reply_is_cancelled_at_once(brain):
    async def go():
        rig, task = await speaking(brain)
        eng = rig.eng
        eng.barge_verify_s = 0
        eng.voice_barge_in()
        for _ in range(200):
            await asyncio.sleep(0.01)
            if eng.state == "listening":
                break
        assert eng.player.pauses == 0 and eng.player.flushes >= 1 and not eng.barge_holding
        assert eng.state == "listening"
        await finish(rig, task)
    run(go())


def test_speech_while_only_thinking_cancels_at_once(brain):
    async def go():
        rig = brain(llm=ScriptedLLM([("hang",)]))
        eng = rig.eng
        eng.player = HoldPlayer()
        eng.barge_in, eng.voice_ok = True, True
        task = asyncio.ensure_future(rig.turn("tell me something"))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if eng.state == "thinking":
                break
        eng.voice_barge_in()
        await asyncio.sleep(0.1)
        assert eng.player.pauses == 0 and not eng.barge_holding
        assert eng.state == "listening"
        await finish(rig, task)
    run(go())


def test_final_with_nothing_paused_is_left_to_the_normal_turn(brain):
    async def go():
        rig, task = await speaking(brain)
        assert rig.eng.voice_barge_final("hello", 1.0) is False
        await finish(rig, task)
    run(go())


def test_typing_over_a_paused_reply_drops_the_hold(brain):
    async def go():
        rig, task = await speaking(brain)
        eng = rig.eng
        eng.voice_barge_in()
        await eng._cancel_turn()
        assert not eng.barge_holding and eng.player.flushes >= 1
        await finish(rig, task)
    run(go())


def test_legacy_mic_path_pauses_recognises_and_resumes_on_a_filler(brain):
    """No listener pipeline: the engine's own VAD frames drive the hold and its own STT session decides."""
    async def go():
        rig, task = await speaking(brain)
        eng = rig.eng
        fed = []

        class Session:
            async def feed(self, pcm):
                fed.append(pcm)

            async def finish(self):
                return "hmm"
        eng.stt = type("S", (), {"session": staticmethod(lambda partial: Session())})()
        eng.listener = None
        ev = ["start"]
        eng.vad = type("V", (), {"update": lambda self, f, db: (ev[0], 0.5), "cfg": eng.vad.cfg,
                                  "last_onset_t": 0.0})()
        frame = np.zeros(320, np.float32)
        eng._on_frame(frame)
        assert eng.player.paused and eng._barge is not None and eng._barge.session is not None
        ev[0] = None
        eng._on_frame(frame)
        ev[0] = "end"
        eng._on_frame(frame)
        await asyncio.sleep(0.1)
        assert fed and not eng.player.paused and eng.player.resumes == 1 and not eng.barge_holding
        await finish(rig, task)
    run(go())
