"""Primary Parakeet C++ Pipecat STT service and listener builder selection."""
import asyncio

from pipecat.frames.frames import (
    InputAudioRawFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.tests.utils import SleepFrame, run_test
from test_pipeline_listener import FakeEngine, aio

from cabin.config import Settings
from cabin.pipeline.frontend import Frontend
from cabin.pipeline.listener import EngineBridge, build_listener
from cabin.pipeline.stt_parakeet_service import ParakeetCppSTTService


def _chunk(samples: int = 3200) -> InputAudioRawFrame:
    return InputAudioRawFrame(audio=b"\x01\x00" * samples, sample_rate=16000, num_channels=1)


@aio
async def test_parakeet_primary_stt_emits_final_and_tracks_turn_audio():
    heard_pcm = []
    seen_turn_audio = []

    def transcribe(raw: bytes) -> str:
        heard_pcm.append(raw)
        return "turn the cabin fan off"

    stt = ParakeetCppSTTService(transcribe, on_turn_audio=seen_turn_audio.append)
    eng = FakeEngine()
    bridge = EngineBridge(eng)
    frames = [
        _chunk(),                        # pre-roll before VAD start
        VADUserStartedSpeakingFrame(start_secs=0.2),
        _chunk(),
        _chunk(),
        VADUserStoppedSpeakingFrame(stop_secs=0.2),
        SleepFrame(0.15),
    ]
    await run_test(Pipeline([stt, bridge]), frames_to_send=frames)
    assert eng.responded == ["turn the cabin fan off"]
    assert stt.last_audio_at is not None
    assert len(heard_pcm) == 1 and len(heard_pcm[0]) == 3200 * 2 * 3
    assert seen_turn_audio == [heard_pcm[0]]


def test_build_listener_prefers_parakeet_when_stt_provider_is_parakeet(monkeypatch):
    def boom(*_a, **_kw):
        raise AssertionError("Nemotron must not be built when STT_PROVIDER=parakeet")

    monkeypatch.setattr("cabin.pipeline.listener.TranscribeCppSTTService.from_settings", boom)
    monkeypatch.setattr("cabin.pipeline.listener.build_frontend", lambda *_a, **_kw: Frontend())
    cfg = Settings({"STT_PROVIDER": "parakeet", "VOICE_PIPELINE": "pipecat", "NEMOTRON_MODEL": "/tmp/unused.gguf"})
    eng = FakeEngine()
    listener = asyncio.run(_build(cfg, eng, lambda _pcm: "hello"))
    assert listener is not None
    assert isinstance(listener.stt, ParakeetCppSTTService)
    assert listener.stt.ready is True


async def _build(cfg, eng, fallback):
    return build_listener(cfg, eng, fallback=fallback)


@aio
async def test_parakeet_tap_mode_transcribes_without_vad_start_and_echogate_releases():
    from pipecat.frames.frames import VADUserStoppedSpeakingFrame

    from cabin.pipeline.echo import EchoGate

    heard = []
    stt = ParakeetCppSTTService(lambda pcm: heard.append(len(pcm)) or "open the sunroof")
    eng = FakeEngine()
    bridge = EngineBridge(eng)
    stt.start_tap_turn()
    frames = [
        _chunk(),
        _chunk(),
        VADUserStoppedSpeakingFrame(stop_secs=0.0),
        SleepFrame(0.15),
    ]
    await run_test(Pipeline([stt, bridge]), frames_to_send=frames)
    assert heard and eng.responded == ["open the sunroof"]

    # EchoGate releases a withheld VAD start immediately when no playback is active and accepting flips True
    from pipecat.frames.frames import Frame
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

    accept = False

    class _FlipAccept(FrameProcessor):
        async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
            nonlocal accept
            await super().process_frame(frame, direction)
            await self.push_frame(frame, direction)
            if isinstance(frame, VADUserStartedSpeakingFrame):
                accept = True

    gate = EchoGate(accepting=lambda: accept)
    down, _ = await run_test(
        Pipeline([_FlipAccept(), gate]),
        frames_to_send=[
            VADUserStartedSpeakingFrame(start_secs=0.16),
            SleepFrame(0.02),
            _chunk(),
            VADUserStoppedSpeakingFrame(stop_secs=0.0),
            SleepFrame(0.05),
        ],
    )
    assert any(isinstance(f, VADUserStartedSpeakingFrame) for f in down)
    assert any(isinstance(f, VADUserStoppedSpeakingFrame) for f in down)
