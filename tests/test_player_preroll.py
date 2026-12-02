import numpy as np
import pytest

from cabin import audio

SR = audio.TTS_SR


def pcm(seconds, level=8000):
    return (np.ones(int(SR * seconds)) * level).astype(np.int16).tobytes()


@pytest.fixture
def make(monkeypatch):
    monkeypatch.setenv("NOVA_AUDIO_MUTE", "1")
    monkeypatch.setenv("PLAYBACK_GAIN", "1")
    made = []

    def build(preroll_ms=400):
        monkeypatch.setenv("TTS_PREROLL_MS", str(preroll_ms))
        p = audio.Player(None)
        p.close()                       # stop the real-time consumer thread; tests pull by hand
        p.sr = SR
        t = [100.0]
        p._clock = lambda: t[0]
        p.clock = t
        made.append(p)
        return p
    return build


def test_holds_until_threshold(make):
    p = make()
    p.enqueue(pcm(0.08))
    p.enqueue(pcm(0.08))
    assert not p._pull(480).any() and p.position_s == 0
    p.enqueue(pcm(0.24))                              # 0.4 s queued
    out = p._pull(4800)
    assert out.any() and p.position_s > 0


def test_release_plays_a_short_reply_at_once(make):
    p = make()
    p.enqueue(pcm(0.1))
    assert not p._pull(480).any()
    p.release()
    assert p._pull(2400)[1000:2000].any()


def test_safety_timeout(make):
    p = make()
    p.enqueue(pcm(0.1))
    p.clock[0] += 0.79
    assert not p._pull(480).any()
    p.clock[0] += 0.02                                # past 2 x pre-roll
    assert p._pull(2400)[1000:2000].any()


def test_start_times_include_the_preroll(make):
    p = make()
    a = p.enqueue(pcm(0.1))
    b = p.enqueue(pcm(0.1))
    assert a == pytest.approx(100.4)
    assert b == pytest.approx(100.5)


def test_zero_is_the_old_behaviour(make):
    p = make(0)
    a = p.enqueue(pcm(0.1))
    assert a == pytest.approx(100.0)
    assert p._pull(2400)[1000:2000].any()


def test_no_fade_at_contiguous_joins(make):
    p = make()
    p.enqueue(pcm(0.3))
    p.enqueue(pcm(0.3))
    out = p._pull(int(SR * 0.4))
    join = int(SR * 0.3)
    expected = 8000 / 32768
    assert np.allclose(out[join - 200:join + 200], expected, atol=1e-4)


def test_fade_in_at_start_and_after_underrun(make):
    p = make(0)
    p.enqueue(pcm(0.05))
    out = p._pull(int(SR * 0.2))
    assert out[0] == 0.0 and out[10] < out[100] < 8000 / 32768        # ramp up from silence
    assert abs(out[int(SR * 0.05) - 1]) < 0.01                        # and down at the end
    p.enqueue(pcm(0.05))                                              # after the underrun
    out2 = p._pull(int(SR * 0.1))
    assert out2[0] == 0.0 and out2[10] < 8000 / 32768 * 0.5


def test_flush_ramps_the_cut_and_clears(make):
    p = make(0)
    p.enqueue(pcm(0.5))
    p._pull(2400)
    p.flush()
    assert not p.playing
    out = p._pull(480)
    assert out[0] > 0 and out[100] < out[0] and not out[200:].any()


def test_flush_during_hold_and_pause_resume(make):
    p = make()
    p.enqueue(pcm(0.1))
    p.flush()
    assert not p.playing and not p._pull(480).any()
    p.enqueue(pcm(0.5))                                # >= threshold: plays
    assert p.pause()
    p.clock[0] += 1.0
    assert not p._pull(480).any() and p.paused
    assert p.resume() == pytest.approx(1.0)
    assert p._pull(480).any()
    assert p.playing


def test_final_clip_is_never_held_and_its_start_is_exact(make):
    p = make()
    start = p.enqueue(pcm(0.1), final=True)
    assert start == pytest.approx(100.0)
    assert p._pull(2400)[1000:2000].any()


def test_explicit_preroll_ms_overrides_env(monkeypatch):
    monkeypatch.setenv("NOVA_AUDIO_MUTE", "1")
    monkeypatch.setenv("TTS_PREROLL_MS", "200")
    p = audio.Player(None, preroll_ms=650)
    p.close()
    assert p.preroll_s == pytest.approx(0.65)


def test_phonon_coalesces_tiny_leading_chunks():
    import asyncio

    from cabin.providers.tts_phonon import FIRST_CHUNK_S, PhononTTS

    class _Audio:
        sample_rate = SR

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def __iter__(self):
            for _ in range(6):
                yield np.full(int(SR * 0.08), 0.1, dtype=np.float32)

    class _FakePhonon:
        def stream(self, _text, voice=None):
            return _Audio()

    tts = PhononTTS(model=_FakePhonon())

    async def collect():
        return [c async for c in tts._clause_stream("Hello world again.") if c.pcm16]

    chunks = asyncio.run(collect())
    assert chunks[0].duration >= FIRST_CHUNK_S
    assert len(chunks) == 3  # 4 * 0.08s = 0.32s first chunk + 0.08s + 0.08s
