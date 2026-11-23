"""The listening metrics, checked on signals whose answer is known."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("eval_listening", ROOT / "tools" / "eval_listening.py")
ev = importlib.util.module_from_spec(_spec)
sys.modules["eval_listening"] = ev
_spec.loader.exec_module(ev)

SR, HOP = ev.SR, ev.HOP


def tone(seconds: float, rms: float, f: float = 220.0) -> np.ndarray:
    t = np.arange(int(seconds * SR)) / SR
    return (np.sin(2 * np.pi * f * t) * rms * np.sqrt(2)).astype(np.float32)


def noise(seconds: float, rms: float, seed: int = 0) -> np.ndarray:
    return (np.random.default_rng(seed).standard_normal(int(seconds * SR)) * rms).astype(np.float32)


def test_frame_energy_matches_the_paper_formula():
    x = tone(1.0, 0.1)
    e = ev.frame_energy_db(x)
    assert len(e) == len(x) // HOP
    assert e[3] == pytest.approx(10 * np.log10(np.mean(x[3 * HOP:4 * HOP].astype(np.float64) ** 2)), abs=1e-9)
    assert np.allclose(e, 20 * np.log10(0.1), atol=0.3)


def test_energy_labels_find_the_burst():
    x = np.concatenate([noise(1.0, 1e-3), tone(1.0, 0.1), noise(1.0, 1e-3, 1)])
    lab = ev.energy_labels(x)
    f = HOP / SR
    on = np.flatnonzero(lab)
    assert abs(on[0] * f - 1.0) < 0.05 and abs((on[-1] + 1) * f - 2.0) < 0.05


def test_mix_hits_the_requested_ratio():
    fg = np.concatenate([tone(1.0, 0.1), noise(1.0, 1e-4)])
    bg = noise(2.0, 0.05, 3)
    fl, bl = ev.energy_labels(fg), np.ones(len(bg) // HOP, bool)
    mix = ev.mix_at_tir(fg, fl, bg, bl, 12.0)
    added = mix - fg
    ratio = ev.active_rms(fg, fl) / ev.active_rms(added, np.ones(len(fl), bool))
    assert 20 * np.log10(ratio) == pytest.approx(12.0, abs=0.2)


def test_mix_tiles_a_short_background():
    fg = tone(2.0, 0.1)
    mix = ev.mix_at_tir(fg, ev.energy_labels(fg), noise(0.5, 0.05), np.ones(15, bool), 10.0)
    assert len(mix) == len(fg)


def test_bg_far_counts_only_driver_silent_background_frames():
    probs = np.array([0.9, 0.9, 0.1, 0.9, 0.2])
    labels = np.array([True, False, False, False, False])
    e_ref = np.zeros(5)
    e_mix = np.array([20.0, 10.0, 10.0, 3.0, 10.0])      # frame 3 is under the 6 dB margin
    rate, d = ev.bg_far(probs, labels, e_mix, e_ref)
    assert d == 3 and rate == pytest.approx(1 / 3)


def test_bg_far_is_nan_without_background_frames():
    rate, d = ev.bg_far(np.ones(3), np.zeros(3, bool), np.zeros(3), np.zeros(3))
    assert d == 0 and np.isnan(rate)


def test_fg_scores_are_micro_averaged():
    a = (np.array([0.9, 0.9, 0.1]), np.array([True, False, True]))   # tp 1, fp 1, fn 1
    b = (np.array([0.9, 0.9]), np.array([True, True]))               # tp 2
    f1, p, r = ev.fg_scores([a, b])
    assert p == pytest.approx(3 / 4) and r == pytest.approx(3 / 4) and f1 == pytest.approx(3 / 4)


def test_match_cues_uses_each_start_once():
    hits, extra = ev.match_cues([1.0, 7.0, 13.0], [1.5, 2.0, 7.8, 30.0])
    assert hits == [1.5, 7.8, None] and extra == 2


def test_phrase_end_skips_short_pauses():
    f = HOP / SR
    lab = np.zeros(200, bool)
    lab[int(1.2 / f):int(1.6 / f)] = True        # "Hey"
    lab[int(1.7 / f):int(2.1 / f)] = True        # "Nova", 100 ms later
    end = ev.phrase_end(lab, 1.0)
    assert end == pytest.approx(2.1, abs=f)
    assert ev.phrase_end(np.zeros(200, bool), 1.0) is None


def test_per_hour():
    assert ev.per_hour(2, 1800) == pytest.approx(4.0)
    assert np.isnan(ev.per_hour(1, 0))
