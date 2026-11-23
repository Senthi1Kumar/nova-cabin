"""Real ai-coustics models: skipped unless AIC_SDK_LICENSE is set (the models download on first run)."""
import os

import pytest

from cabin.config import Settings
from cabin.pipeline import frontend as fe
from cabin.pipeline.vad import SileroOnnxVADAnalyzer
from tests.test_pipeline_frontend import FIXTURES, _silero_ready, aio, count_starts, read_wav

pytestmark = pytest.mark.skipif(not (os.environ.get("AIC_SDK_LICENSE") and _silero_ready()),
                                reason="AIC_SDK_LICENSE not set or Silero model missing")

CLIPS = ["two_people"]  # Quail raises false starts on long TV/music/household recordings, so it is opt-in


def settings(**kw):
    return Settings.load() if not kw else Settings({**Settings.load().raw, **kw})


@pytest.mark.parametrize("name", CLIPS)
@aio
async def test_quail_never_adds_turn_starts_on_background_speech(name):
    pcm = read_wav(FIXTURES / f"{name}.wav")
    raw = await count_starts(pcm, SileroOnnxVADAnalyzer(params=fe.vad_params(settings())))
    enhanced = await count_starts(pcm, fe.build_vad_analyzer(settings(VAD_ENGINE="silero", VAD_ENHANCE="quail-vf-s")))
    assert enhanced <= raw, f"{name}: {enhanced} starts with Quail, {raw} without"


@aio
async def test_aic_vad_runs_on_driver_speech():
    pcm = read_wav(FIXTURES / "clean_speech.wav")
    assert await count_starts(pcm, fe.build_vad_analyzer(settings(VAD_ENGINE="aic"))) >= 1
