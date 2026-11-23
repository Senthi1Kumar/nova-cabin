"""Speaker tag: a voice-match score becomes one context line for the model; payment policy is not involved."""
import asyncio
import threading

import numpy as np
import pytest

from cabin.brain.speaker_tag import FakeScorer, SpeakerTagger, tag_for
from respond_rig import Rig


def test_tag_for_thresholds():
    assert tag_for(0.7, driver_min=0.5, passenger_max=0.3) == "driver"
    assert tag_for(0.5, driver_min=0.5, passenger_max=0.3) == "driver"
    assert tag_for(0.1, driver_min=0.5, passenger_max=0.3) == "passenger"
    assert tag_for(0.4, driver_min=0.5, passenger_max=0.3) == "unknown"
    assert tag_for(None, driver_min=0.5, passenger_max=0.3) == "unknown"


def test_no_scorer_means_no_line():
    t = SpeakerTagger(None)
    assert t.line() == ""


def test_line_before_any_score_is_unknown():
    t = SpeakerTagger(FakeScorer(0.9))
    assert t.line() == "Speaker of this request: unknown (voice match; context only)."


def test_scored_turn_sets_the_tag_and_a_new_turn_resets_it():
    scorer = FakeScorer(0.9)
    t = SpeakerTagger(scorer, now=lambda: 100.0)
    asyncio.run(t.score(b"\0\0" * 32000))
    assert t.tag == "driver" and "driver" in t.line()
    t.reset()
    assert t.tag == "unknown"


def test_short_audio_is_not_scored():
    scorer = FakeScorer(0.9)
    t = SpeakerTagger(scorer, min_audio_s=1.0)
    asyncio.run(t.score(b"\0\0" * 8000))
    assert t.tag == "unknown" and scorer.calls == 0


def test_scorer_runs_off_the_loop_and_errors_leave_unknown():
    scorer = FakeScorer(0.1)
    t = SpeakerTagger(scorer)
    asyncio.run(t.score(b"\0\0" * 32000))
    assert t.tag == "passenger" and scorer.threads[0] != threading.current_thread().name
    bad = SpeakerTagger(FakeScorer(raises=True))
    asyncio.run(bad.score(b"\0\0" * 32000))
    assert bad.tag == "unknown"


def test_tag_goes_stale():
    clock = {"t": 0.0}
    t = SpeakerTagger(FakeScorer(0.9), now=lambda: clock["t"], ttl_s=30)
    asyncio.run(t.score(b"\0\0" * 32000))
    clock["t"] = 31.0
    assert t.tag == "unknown"


def test_engine_system_carries_the_line_after_the_rules_and_before_the_hint():
    rig = Rig(llm=None, extra=["EXTRA"])
    assert "Speaker of this request" not in rig.eng._system()["content"]
    rig.eng.speaker = SpeakerTagger(FakeScorer(0.9))
    asyncio.run(rig.eng.speaker.score(b"\0\0" * 32000))
    s = rig.eng._system("HINT")["content"]
    assert s.index("Keep the driver safe") < s.index("\nEXTRA") < s.index("Speaker of this request: driver") < s.index("\nHINT")


def test_stt_hands_each_turn_audio_to_the_callback():
    from pipecat.tests.utils import run_test
    from test_pipeline_stt_transcribe import pcm, utterance
    from cabin.pipeline.stt_transcribe import TranscribeCppSTTService
    got = []
    svc = TranscribeCppSTTService(model_path="m", warm_up=False, on_turn_audio=got.append)
    asyncio.run(run_test(svc, frames_to_send=utterance(2)))
    assert len(got) == 1 and len(got[0]) == 2 * 2560


def test_settings_default_is_off_for_both_features():
    from cabin.config import Settings
    s = Settings(raw={})
    assert s.stt_fallback()["parakeet_partials"] == "off"
    assert not s.flag("SPEAKER_TAG", False)
