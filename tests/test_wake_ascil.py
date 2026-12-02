"""Tests for lightweight ASCIL post-ASR false wake-up suppression (arXiv:2609.12469)."""
from __future__ import annotations

import asyncio

from pipecat.frames.frames import (
    BotStoppedSpeakingFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection

from cabin.frontend.ascil import FalseWakeMemory
from cabin.pipeline.wake_gate import WakeDetectedFrame, WakeGate, WakeRejectedFrame
from cabin.providers.wake import WakeMatcher


def test_false_wake_memory_suppresses_after_threshold_and_expires():
    t = [100.0]
    mem = FalseWakeMemory(threshold=2, ttl_s=60.0, clock=lambda: t[0])
    assert mem.is_feedback_cancel("Never mind.") is True
    assert mem.is_feedback_cancel("What's the weather?") is False

    assert mem.record_false_wake("Hey Nova, play episode four") == 1
    assert mem.should_suppress("Hey Nova play episode") is False
    assert mem.record_false_wake("Hey Nova, play episode five") == 2
    assert mem.should_suppress("Hey Nova, play tonight") is True
    assert mem.should_suppress("Hey Nova check my calendar") is False

    t[0] += 61.0
    assert mem.should_suppress("Hey Nova, play tonight") is False


def test_wake_gate_records_cancel_feedback_and_suppresses_repeat():
    async def go():
        clock = [10.0]
        mem = FalseWakeMemory(threshold=2, ttl_s=1800.0, clock=lambda: clock[0])
        gate = WakeGate(WakeMatcher(["hey nova"]), followup_s=8.0, clock=lambda: clock[0], ascil=mem)
        pushed = []

        async def capture(frame, _dir=FrameDirection.DOWNSTREAM):
            pushed.append(frame)

        gate.push_frame = capture

        async def send(*frames):
            pushed.clear()
            for f in frames:
                await gate.process_frame(f, FrameDirection.DOWNSTREAM)
            return list(pushed)

        # Turn 1: wake + bot finishes + cancel follow-up (within 8s followup window)
        out1 = await send(
            VADUserStartedSpeakingFrame(),
            TranscriptionFrame(text="Hey Nova open Netflix now", user_id="u", timestamp="0"),
            BotStoppedSpeakingFrame(),
        )
        assert any(isinstance(f, WakeDetectedFrame) for f in out1)
        clock[0] += 1.0
        await send(
            VADUserStartedSpeakingFrame(),
            TranscriptionFrame(text="Never mind", user_id="u", timestamp="1"),
        )

        # Turn 2: advance past followup window, repeat false wake + cancel
        clock[0] += 20.0
        await send(
            VADUserStartedSpeakingFrame(),
            TranscriptionFrame(text="Hey Nova open Netflix later", user_id="u", timestamp="2"),
            BotStoppedSpeakingFrame(),
        )
        clock[0] += 1.0
        await send(
            VADUserStartedSpeakingFrame(),
            TranscriptionFrame(text="Cancel", user_id="u", timestamp="3"),
        )

        # Turn 3: recurring TV trigger with same 3-word prefix is now suppressed before waking LLM
        clock[0] += 20.0
        out3 = await send(
            VADUserStartedSpeakingFrame(),
            TranscriptionFrame(text="Hey Nova open Hulu", user_id="u", timestamp="4"),
        )
        assert any(isinstance(f, WakeRejectedFrame) for f in out3)
        assert not any(isinstance(f, WakeDetectedFrame) for f in out3)

        # Genuine different wake phrase still passes through
        out4 = await send(
            VADUserStartedSpeakingFrame(),
            TranscriptionFrame(text="Hey Nova set temperature to 70", user_id="u", timestamp="5"),
        )
        assert any(isinstance(f, WakeDetectedFrame) for f in out4)

    asyncio.run(go())
