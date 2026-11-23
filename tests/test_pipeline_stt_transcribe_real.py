"""Nemotron through the real transcribe.cpp library; skipped unless the library and model are present."""
import asyncio
import os
import wave
from pathlib import Path

import pytest
from pipecat.frames.frames import (
    InputAudioRawFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.tests.utils import SleepFrame, run_test

from cabin.pipeline.stt_transcribe import TranscribeCppSTTService

LIB = os.environ.get("TRANSCRIBE_LIBRARY", "")
MODEL = os.environ.get("NEMOTRON_MODEL", "")
CLIP = Path(__file__).parent / "fixtures" / "audio" / "XVF3800" / "clean_speech.wav"
FRAME_MS = 80

pytestmark = pytest.mark.skipif(not (Path(LIB).is_file() and Path(MODEL).is_file()),
                                reason="TRANSCRIBE_LIBRARY and NEMOTRON_MODEL must point at existing files")


def test_clean_speech_final_text():
    with wave.open(str(CLIP), "rb") as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
        pcm = w.readframes(w.getnframes())
    step = 16000 * FRAME_MS // 1000 * 2
    chunks = [pcm[i:i + step] for i in range(0, len(pcm), step)]
    frames = [VADUserStartedSpeakingFrame(start_secs=0.2)]
    frames += [InputAudioRawFrame(audio=c, sample_rate=16000, num_channels=1) for c in chunks]
    frames += [VADUserStoppedSpeakingFrame(stop_secs=0.2), SleepFrame(1.0)]

    async def go():
        svc = TranscribeCppSTTService(model_path=MODEL, library=LIB)
        return await run_test(svc, frames_to_send=frames, start_timeout=30.0)

    down, _ = asyncio.run(go())
    finals = [f for f in down if isinstance(f, TranscriptionFrame)]
    assert len(finals) == 1
    text = finals[0].text.lower()
    assert "temperature" in text and "twenty degrees" in text
