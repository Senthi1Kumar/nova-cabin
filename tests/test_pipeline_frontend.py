"""VAD front end: enhanced-copy wrapper, engine switch, wake gate, fixture replay."""
import asyncio
import functools
import json
import sys
import types
import wave
from pathlib import Path

import numpy as np
import pytest
from pipecat.audio.vad.vad_analyzer import VADAnalyzer, VADParams
from pipecat.frames.frames import (
    BotStoppedSpeakingFrame,
    CancelFrame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.tests.utils import SleepFrame, run_test

from cabin.config import Settings
from cabin.pipeline import frontend as fe
from cabin.pipeline.enhance import BlockStream, float_to_pcm, pcm_to_float
from cabin.pipeline.vad import EnhancedVADAnalyzer, FrontendVADProcessor, SileroOnnxVADAnalyzer
from cabin.pipeline.wake_gate import WakeDetectedFrame, WakeGate
from cabin.providers.wake import WakeMatcher

FIXTURES = Path(__file__).parent / "fixtures" / "audio" / "XVF3800"
SR = 16000


def aio(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        return asyncio.run(fn(*a, **kw))
    return wrapper


def pcm_frame(n=320, value=1000):
    return InputAudioRawFrame(audio=np.full(n, value, np.int16).tobytes(), sample_rate=SR, num_channels=1)


# ── block buffering ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("size", [160, 240, 512, 1024])
def test_block_stream_returns_every_sample_with_a_fixed_delay(size):
    blocks = []
    stream = BlockStream(240, lambda b: blocks.append(len(b)) or b * 2)
    x = np.arange(1, 5001, dtype=np.float32) / 5000
    out = np.concatenate([stream.process(x[i:i + size]) for i in range(0, len(x), size)])
    assert len(out) == len(x) and set(blocks) == {240}
    delay = 239
    assert np.allclose(out[delay:], 2 * x[:len(x) - delay], atol=1e-6)
    assert not out[:delay].any()


def test_block_stream_reset_forgets_pending_samples():
    stream = BlockStream(240, lambda b: b)
    stream.process(np.ones(100, np.float32))
    stream.reset()
    out = stream.process(np.full(240, 0.5, np.float32))
    assert not out[:-1].any() and out[-1] == 0.5          # nothing from the 100 dropped samples survives
    assert len(stream._pending) == 0


# ── enhanced-copy wrapper ───────────────────────────────────────────────────────────

class FakeInner(VADAnalyzer):
    def __init__(self, window=512):
        super().__init__(sample_rate=SR, params=VADParams(confidence=0.5, start_secs=0.032, stop_secs=0.064, min_volume=0))
        self.window, self.seen, self.resets = window, [], 0

    def num_frames_required(self):
        return self.window

    def voice_confidence(self, buffer):
        self.seen.append(buffer)
        return 1.0 if np.abs(np.frombuffer(buffer, np.int16)).max() > 5000 else 0.0


class FakeEnhancer:
    """Gains the audio by 10, so enhanced samples are distinguishable from the raw ones."""
    def __init__(self):
        self.rate, self.resets, self.fed = None, 0, 0

    def configure(self, rate):
        self.rate = rate

    def process(self, pcm):
        self.fed += len(pcm)
        return (np.frombuffer(pcm, np.int16).astype(np.int32) * 10).clip(-32768, 32767).astype(np.int16).tobytes()

    def reset(self):
        self.resets += 1


@aio
async def test_inner_sees_enhanced_audio_and_frames_pass_through_unchanged():
    inner, enh = FakeInner(), FakeEnhancer()
    proc = FrontendVADProcessor(vad_analyzer=EnhancedVADAnalyzer(inner, enh))
    raw = [pcm_frame(320, 1000) for _ in range(40)]            # raw level 1000: below the fake detector's 5000
    sent = [f.audio for f in raw]
    down, _ = await run_test(proc, frames_to_send=raw)
    assert [f.audio for f in down if isinstance(f, InputAudioRawFrame)] == sent
    assert enh.rate == SR and inner.seen
    assert all(np.abs(np.frombuffer(b, np.int16)).max() == 10000 for b in inner.seen)
    assert any(isinstance(f, VADUserStartedSpeakingFrame) for f in down)    # decided on the x10 copy


@aio
async def test_raw_level_below_threshold_stays_quiet_without_the_enhancer():
    proc = FrontendVADProcessor(vad_analyzer=FakeInner())
    down, _ = await run_test(proc, frames_to_send=[pcm_frame(320, 1000) for _ in range(40)])
    assert not any(isinstance(f, VADUserStartedSpeakingFrame) for f in down)


@pytest.mark.parametrize("window", [160, 240, 512, 1024])
@aio
async def test_enhancer_gets_whole_windows_whatever_the_window_size(window):
    inner, enh = FakeInner(window), FakeEnhancer()
    proc = FrontendVADProcessor(vad_analyzer=EnhancedVADAnalyzer(inner, enh))
    await run_test(proc, frames_to_send=[pcm_frame(320) for _ in range(50)])
    assert inner.seen and all(len(b) == window * 2 for b in inner.seen)
    assert enh.fed == len(inner.seen) * window * 2


@aio
async def test_cancel_resets_the_enhancer_and_the_speech_state():
    inner, enh = FakeInner(), FakeEnhancer()
    an = EnhancedVADAnalyzer(inner, enh)
    proc = FrontendVADProcessor(vad_analyzer=an)
    await run_test(proc, frames_to_send=[pcm_frame(320, 1000) for _ in range(10)] + [SleepFrame(0.05), CancelFrame()],
                   send_end_frame=False)
    assert enh.resets >= 1 and an._vad_buffer == b""


def test_reset_before_the_sample_rate_is_known_is_harmless():
    EnhancedVADAnalyzer(FakeInner(), FakeEnhancer()).reset()


def test_pcm_round_trip():
    pcm = np.array([0, 1000, -1000, 32767, -32768], np.int16).tobytes()
    back = float_to_pcm(pcm_to_float(pcm))
    assert np.abs(np.frombuffer(back, np.int16).astype(int) - np.frombuffer(pcm, np.int16)).max() <= 1


# ── engine switch ───────────────────────────────────────────────────────────────────

def test_aic_engine_builds_the_voice_focus_vad(monkeypatch, tmp_path):
    made = {}

    class FakeAic:
        def __init__(self, **kw):
            made.update(kw)

    monkeypatch.setattr("pipecat.audio.vad.aic_quail_vad.AICQuailVADAnalyzer", FakeAic)
    s = Settings({"VAD_ENGINE": "aic", "AIC_SDK_LICENSE": "k", "AIC_MODEL_DIR": str(tmp_path)})
    assert isinstance(fe.build_vad_analyzer(s), FakeAic)
    assert made["model_id"] == "vad-vf-2.1-s-16khz" and made["license_key"] == "k"
    assert made["model_download_dir"] == tmp_path and made["params"].min_volume == 0


def test_aic_engine_requires_a_license():
    with pytest.raises(ValueError, match="AIC_SDK_LICENSE"):
        fe.build_vad_analyzer(Settings({"VAD_ENGINE": "aic"}))


def test_quail_is_opt_in_and_wraps_silero(monkeypatch):
    monkeypatch.setattr(fe, "QuailEnhancer", lambda *a, **k: FakeEnhancer())
    on = fe.build_vad_analyzer(Settings({"VAD_ENGINE": "silero", "VAD_ENHANCE": "quail-vf-s", "AIC_SDK_LICENSE": "k"}))
    assert isinstance(on, EnhancedVADAnalyzer) and isinstance(on._inner, SileroOnnxVADAnalyzer)
    for extra in ({}, {"VAD_ENHANCE": "off"}):
        plain = fe.build_vad_analyzer(Settings({"VAD_ENGINE": "silero", "AIC_SDK_LICENSE": "k", **extra}))
        assert isinstance(plain, SileroOnnxVADAnalyzer)


def test_without_a_license_silero_runs_on_raw_audio():
    assert isinstance(fe.build_vad_analyzer(Settings({})), SileroOnnxVADAnalyzer)


def test_legacy_engine_values_build_silero():
    for v in ("auto", "silero", "energy"):
        assert isinstance(fe.build_vad_analyzer(Settings({"VAD_ENGINE": v})), SileroOnnxVADAnalyzer)


def test_frontend_places_wake_gate_after_stt_only_when_a_phrase_is_set():
    assert fe.build_frontend(Settings({})).after_stt == []
    built = fe.build_frontend(Settings({"WAKE_WORD": "hey nova"}))
    assert len(built.before_stt) == 1 and isinstance(built.after_stt[0], WakeGate)


def test_params_follow_the_legacy_thresholds():
    p = fe.vad_params(Settings({"VAD_SENSITIVITY": "0.6", "VAD_END_SILENCE_MS": "700"}))
    assert p.confidence == pytest.approx(0.55) and p.start_secs == pytest.approx(0.16) and p.stop_secs == 0.7


# ── wake gate ───────────────────────────────────────────────────────────────────────

class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def tr(text):
    return TranscriptionFrame(text=text, user_id="u", timestamp="t")


async def gate_run(frames, **kw):
    clock = kw.pop("clock", None) or Clock()
    gate = WakeGate(WakeMatcher(["hey nova"]), clock=clock, **kw)
    down, _ = await run_test(gate, frames_to_send=frames)
    return down


def texts(down):
    return [f.text for f in down if isinstance(f, TranscriptionFrame)]


@aio
async def test_turn_without_the_wake_phrase_is_dropped():
    down = await gate_run([VADUserStartedSpeakingFrame(start_secs=0.2), tr("play some jazz")])
    assert texts(down) == [] and not any(isinstance(f, WakeDetectedFrame) for f in down)


@aio
async def test_wake_phrase_is_stripped_and_announced():
    down = await gate_run([VADUserStartedSpeakingFrame(start_secs=0.2), tr("Hey Nova, set it to 20")])
    assert texts(down) == ["set it to 20"]
    assert [f.text for f in down if isinstance(f, WakeDetectedFrame)] == ["set it to 20"]


@aio
async def test_bare_wake_phrase_opens_the_next_turn():
    clock = Clock()
    down = await gate_run([VADUserStartedSpeakingFrame(start_secs=0.2), tr("hey nova"),
                           VADUserStartedSpeakingFrame(start_secs=0.2), tr("what time is it")], clock=clock)
    assert texts(down) == ["what time is it"]


@aio
async def test_no_phrase_needed_right_after_the_assistant_speaks_but_needed_later():
    clock = Clock()
    gate = WakeGate(WakeMatcher(["hey nova"]), clock=clock, followup_s=8.0)
    frames = [BotStoppedSpeakingFrame(), VADUserStartedSpeakingFrame(start_secs=0.2), tr("yes please")]
    down, _ = await run_test(gate, frames_to_send=frames)
    assert texts(down) == ["yes please"]
    clock.t += 9
    down, _ = await run_test(gate, frames_to_send=[VADUserStartedSpeakingFrame(start_secs=0.2), tr("yes please")])
    assert texts(down) == []


@aio
async def test_external_condition_lifts_the_requirement():
    down = await gate_run([VADUserStartedSpeakingFrame(start_secs=0.2), tr("open the window")], required=lambda: False)
    assert texts(down) == ["open the window"]


@aio
async def test_interims_of_a_gated_turn_are_held_back():
    interim = InterimTranscriptionFrame(text="play", user_id="u", timestamp="t")
    down = await gate_run([VADUserStartedSpeakingFrame(start_secs=0.2), interim, tr("play jazz")])
    assert not any(isinstance(f, InterimTranscriptionFrame) for f in down)
    down = await gate_run([VADUserStartedSpeakingFrame(start_secs=0.2), interim, tr("play jazz")], required=lambda: False)
    assert any(isinstance(f, InterimTranscriptionFrame) for f in down)


# ── fixture replay ──────────────────────────────────────────────────────────────────

def read_wav(path):
    with wave.open(str(path), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), np.int16)


async def count_starts(pcm: np.ndarray, analyzer) -> int:
    proc = FrontendVADProcessor(vad_analyzer=analyzer)
    frames = [InputAudioRawFrame(audio=pcm[i:i + 320].tobytes(), sample_rate=SR, num_channels=1)
              for i in range(0, len(pcm) - 319, 320)]
    down, _ = await run_test(proc, frames_to_send=frames)
    return sum(isinstance(f, VADUserStartedSpeakingFrame) for f in down)


def _manifest():
    return json.loads((FIXTURES / "manifest.json").read_text())["clips"] if FIXTURES.exists() else {}


def _silero_ready():
    try:
        from cabin.providers.turn import models_present
        return models_present()
    except Exception:
        return False


needs_fixtures = pytest.mark.skipif(not (_manifest() and _silero_ready()), reason="fixtures or Silero model missing")
TOLERANCE = 1


@needs_fixtures
@pytest.mark.parametrize("name", ["clean_speech", "driver_commands", "short_words", "fan"])
@aio
async def test_silero_on_raw_audio_finds_the_expected_turn_starts(name):
    expected = _manifest()[name]["expected_starts"]
    got = await count_starts(read_wav(FIXTURES / f"{name}.wav"), SileroOnnxVADAnalyzer(params=fe.vad_params(Settings({}))))
    assert abs(got - expected) <= TOLERANCE, f"{name}: {got} starts, expected {expected}"


@needs_fixtures
@aio
async def test_identity_enhancer_leaves_the_decision_unchanged():
    class Identity(FakeEnhancer):
        def process(self, pcm):
            return pcm

    pcm = read_wav(FIXTURES / "clean_speech.wav")
    params = fe.vad_params(Settings({}))
    plain = await count_starts(pcm, SileroOnnxVADAnalyzer(params=params))
    wrapped = await count_starts(pcm, EnhancedVADAnalyzer(SileroOnnxVADAnalyzer(params=params), Identity(), params=params))
    assert plain == wrapped
