import asyncio
import logging
from types import SimpleNamespace

import pytest
from pipecat.frames.frames import MetricsFrame, TextFrame
from pipecat.metrics.metrics import TTFBMetricsData

from cabin.services.driveos_shop import sound_key, sounds_like
from cabin.pipeline.speaker import _TtfbLogger

MENU = ["Masala Dosa", "Idli", "Chicken Biryani", "Veg Curry", "Samosa", "Lime Soda", "Filter Coffee",
        "Parotta", "Vada", "Paneer Butter Masala", "Mango Lassi", "Gulab Jamun"]


@pytest.mark.parametrize("heard", ["SummerShock", "Somersault", "Similar shot"])
def test_recogniser_spellings_of_samosa_point_to_samosa(heard):
    assert sounds_like(heard, MENU)[0] == "Samosa"


def test_sound_key_collapses_vowels_and_repeats():
    assert sound_key("Samosa") == sound_key("summosa") == "sms"
    assert sound_key("") == ""


def test_unrelated_words_get_no_hint():
    assert sounds_like("xylophone", MENU) == []


def test_ttfb_is_logged_once_per_metrics_frame_across_stages(caplog):
    obs = _TtfbLogger()
    ttfb = MetricsFrame(data=[TTFBMetricsData(processor="tts", value=0.85)])
    other = MetricsFrame(data=[])

    async def go():
        for _ in range(12):                      # the same frames cross twelve stages, interleaved
            for f in (ttfb, other, TextFrame("x")):
                await obs.on_push_frame(SimpleNamespace(frame=f))

    with caplog.at_level(logging.INFO, logger="pipeline.speaker"):
        asyncio.run(go())
    assert [r.getMessage() for r in caplog.records].count("tts_ttfb_ms=850") == 1
