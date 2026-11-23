#!/usr/bin/env python3
"""Measure how well the front end listens only to the driver, on the recorded hall fixtures.

    .venv/bin/python tools/eval_listening.py starts               # turn starts per recorded clip
    .venv/bin/python tools/eval_listening.py mix                  # background false alarms during the driver's speech
    .venv/bin/python tools/eval_listening.py wake                 # wake misses, impostor accepts, false accepts per hour
    .venv/bin/python tools/eval_listening.py all --report out.md  # everything, also written as Markdown

``mix`` follows the Foreground VAD paper's protocol: the driver's ``clean_speech`` take is mixed with a
background clip at 9, 11, 13, 15 and 17 dB target-to-interference ratio, every detector is scored on a
512-sample (32 ms) grid at threshold 0.5, and a frame where the driver is silent counts as
"background active" when the mixture is more than 6 dB louder than the driver-only take.
Run it muted: NOVA_AUDIO_MUTE=1.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

SR = 16000
HOP = 512                                  # 32 ms, the grid the metrics are defined on
THETA = 0.5
DELTA_DB = 6.0
TIRS_DB = (9, 11, 13, 15, 17)
WAKE_WINDOW_S = 4.0                        # a start this long after a cue counts as answering it
FIXTURES = ROOT / "tests" / "fixtures" / "audio"


# ── metrics (pure, unit-tested) ─────────────────────────────────────────────────────

def frame_energy_db(x: np.ndarray, hop: int = HOP) -> np.ndarray:
    """10·log10 of the mean square of each non-overlapping ``hop`` frame."""
    n = len(x) // hop
    if n == 0:
        return np.zeros(0)
    f = np.asarray(x[:n * hop], np.float64).reshape(n, hop)
    return 10.0 * np.log10(np.mean(f * f, axis=1) + 1e-12)


def energy_labels(x: np.ndarray, margin_db: float = 10.0, floor_pct: float = 10.0, hop: int = HOP) -> np.ndarray:
    """Speech-active frames: energy at least ``margin_db`` above the clip's noise floor (its ``floor_pct`` percentile)."""
    e = frame_energy_db(x, hop)
    if len(e) == 0:
        return np.zeros(0, bool)
    return e > np.percentile(e, floor_pct) + margin_db


def active_rms(x: np.ndarray, labels: np.ndarray, hop: int = HOP) -> float:
    n = min(len(labels), len(x) // hop)
    frames = np.asarray(x[:n * hop], np.float64).reshape(n, hop)[labels[:n]]
    return float(np.sqrt(np.mean(frames * frames))) if frames.size else 0.0


def fit_length(x: np.ndarray, n: int) -> np.ndarray:
    """``x`` tiled or cut to ``n`` samples."""
    if len(x) == 0:
        return np.zeros(n, np.float32)
    return np.resize(np.asarray(x, np.float32), n)


def mix_at_tir(fg: np.ndarray, fg_labels: np.ndarray, bg: np.ndarray, bg_labels: np.ndarray,
               tir_db: float) -> np.ndarray:
    """``fg`` + ``bg`` scaled so active-frame RMS of fg over bg is ``tir_db``; clipped to ±1."""
    bg = fit_length(bg, len(fg))
    bg_lab = np.resize(bg_labels, len(fg_labels)) if len(bg_labels) else bg_labels
    p_fg, p_bg = active_rms(fg, fg_labels), active_rms(bg, bg_lab)
    gain = 0.0 if p_bg == 0.0 else p_fg / p_bg / (10 ** (tir_db / 20))
    return np.clip(fg + gain * bg, -1.0, 1.0).astype(np.float32)


def bg_far(probs: np.ndarray, labels: np.ndarray, e_mix: np.ndarray, e_ref: np.ndarray,
           theta: float = THETA, delta_db: float = DELTA_DB) -> tuple[float, int]:
    """False-alarm rate on frames where the driver is silent but the mixture is ``delta_db`` above the driver-only take."""
    n = min(len(probs), len(labels), len(e_mix), len(e_ref))
    mask = ~labels[:n] & (e_mix[:n] - e_ref[:n] > delta_db)
    d = int(mask.sum())
    return (float((probs[:n][mask] >= theta).sum()) / d if d else float("nan")), d


def fg_scores(pairs: list[tuple[np.ndarray, np.ndarray]], theta: float = THETA) -> tuple[float, float, float]:
    """Micro (F1, precision, recall) over all frames of all clips; positives are the driver's speech frames."""
    tp = fp = fn = 0
    for probs, labels in pairs:
        n = min(len(probs), len(labels))
        p, y = probs[:n] >= theta, labels[:n].astype(bool)
        tp += int((p & y).sum())
        fp += int((p & ~y).sum())
        fn += int((~p & y).sum())
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return f1, precision, recall


def match_cues(cues: list[float], starts: list[float], window_s: float = WAKE_WINDOW_S) -> tuple[list[float | None], int]:
    """Each cue takes the first unused start within ``window_s`` after it; returns (start per cue or None, unmatched starts)."""
    used: set[int] = set()
    hits: list[float | None] = []
    for c in cues:
        hit = next((i for i, s in enumerate(starts) if i not in used and c <= s <= c + window_s), None)
        if hit is None:
            hits.append(None)
        else:
            used.add(hit)
            hits.append(starts[hit])
    return hits, len(starts) - len(used)


def phrase_end(labels: np.ndarray, cue: float, hop: int = HOP, sr: int = SR, search_s: float = 3.0,
               min_gap_s: float = 0.25) -> float | None:
    """End time of the first speech run starting within ``search_s`` of ``cue``; gaps under ``min_gap_s`` do not end it."""
    f = hop / sr
    i = int(cue / f)
    last = min(len(labels), int((cue + search_s) / f))
    while i < last and not labels[i]:
        i += 1
    if i >= last:
        return None
    gap, end = 0, i
    while i < len(labels):
        if labels[i]:
            end, gap = i, 0
        else:
            gap += 1
            if gap * f >= min_gap_s:
                break
        i += 1
    return (end + 1) * f


def per_hour(count: int, seconds: float) -> float:
    return count / (seconds / 3600.0) if seconds > 0 else float("nan")


# ── detectors scored frame by frame ─────────────────────────────────────────────────

Scorer = Callable[[np.ndarray], np.ndarray]


def silero_scorer() -> Scorer:
    from driveos.voice.silero_vad import _SileroOnnx

    from cabin.providers.turn import _paths
    session = _SileroOnnx.load(_paths()[0])

    def score(x: np.ndarray) -> np.ndarray:
        model = _SileroOnnx(session)
        n = len(x) // HOP
        return np.array([model(x[i * HOP:(i + 1) * HOP]) for i in range(n)], np.float32)
    return score


def energy_scorer() -> Scorer:
    def score(x: np.ndarray) -> np.ndarray:
        return energy_labels(x).astype(np.float32)
    return score


SCORERS: dict[str, Callable[[], Scorer]] = {"silero": silero_scorer, "energy": energy_scorer}


# ── fixtures ────────────────────────────────────────────────────────────────────────

@dataclass
class Clip:
    device: str
    name: str
    path: Path
    meta: dict

    def audio(self) -> np.ndarray:
        import test_frontend_replay as rp
        return rp.read_wav(self.path)


def load_clips(root: Path = FIXTURES, device: str = "XVF3800") -> dict[str, Clip]:
    manifest = root / device / "manifest.json"
    if not manifest.is_file():
        return {}
    data = json.loads(manifest.read_text())
    return {name: Clip(device, name, root / device / m["file"], m) for name, m in data["clips"].items()
            if (root / device / m["file"]).is_file()}


def parakeet():
    import test_frontend_replay as rp
    return rp._parakeet_or_none()


def replay_starts(x: np.ndarray, device: str, vad: str, stt=None, ref: np.ndarray | None = None) -> list[float]:
    """Seconds (from the clip's start) at which the front end started a turn."""
    import test_frontend_replay as rp
    aec = rp.PROFILES.get(device, {"AEC": "auto"})["AEC"]
    return [e.t - rp.T0 for e in rp.replay(x, ref, aec, vad, wake_with=stt) if e.kind == "start"]


# ── modes ───────────────────────────────────────────────────────────────────────────

def run_starts(clips: dict[str, Clip], vad: str, stt) -> list[str]:
    rows = ["| Clip | Expected starts | Got | Wake check |", "|---|---:|---:|---|"]
    for c in clips.values():
        if c.meta.get("eval_only"):
            continue
        x = c.audio()
        ref = None
        if c.meta.get("ref") and (c.path.parent / c.meta["ref"]).is_file():
            import test_frontend_replay as rp
            ref = fit_length(rp.read_wav(c.path.parent / c.meta["ref"]), len(x))
        use_stt = stt if c.meta.get("needs_wake") or "hey nova" in c.meta.get("transcript", "").lower() else None
        if c.name == "short_words":
            use_stt = None
        got = len(replay_starts(x, c.device, vad, use_stt, ref))
        rows.append(f"| {c.name} | {c.meta['expected_starts']} | {got} | {'on' if use_stt else 'off'} |")
    return rows


def run_mix(clips: dict[str, Clip], scorers: list[str]) -> list[str]:
    drivers = [c for c in clips.values() if c.name == "clean_speech" or c.meta.get("kind") == "driver"]
    if not drivers:
        return ["(no driver speech recorded; record clean_speech or driver_commands first)"]
    fgs = [(x := c.audio(), energy_labels(x), frame_energy_db(x)) for c in drivers]
    seconds = sum(len(x) for x, _, _ in fgs) / SR
    rows = [f"Driver speech: {', '.join(c.name for c in drivers)} ({seconds:.0f} s). Rates pool every driver clip.", "",
            "| Background | TIR dB | Detector | BG-FAR | frames | FG F1 | FG recall |", "|---|---:|---|---:|---:|---:|---:|"]
    for bg_name in ("tv_speech", "two_people", "music"):
        if bg_name not in clips:
            continue
        bg = clips[bg_name].audio()
        bg_lab = energy_labels(bg)
        for name in scorers:
            score = SCORERS[name]()
            for tir in TIRS_DB:
                fa = d = 0
                pairs = []
                for x, lab, e_ref in fgs:
                    mix = mix_at_tir(x, lab, bg, bg_lab, tir)
                    probs = score(mix)
                    rate, n = bg_far(probs, lab, frame_energy_db(mix), e_ref)
                    if n:
                        fa += round(rate * n)
                        d += n
                    pairs.append((probs, lab))
                f1, _, rec = fg_scores(pairs)
                shown = f"{fa / d:.3f}" if d else "–"
                rows.append(f"| {bg_name} | {tir} | {name} | {shown} | {d} | {f1:.3f} | {rec:.3f} |")
    return rows


def run_wake(clips: dict[str, Clip], vad: str, stt) -> list[str]:
    if stt is None:
        return ["(Parakeet is not available here; the current wake check needs it)"]
    rows = ["| Clip | Kind | Cues | Accepted | Missed | Extra starts | Median latency after phrase s | False accepts / h |",
            "|---|---|---:|---:|---:|---:|---:|---:|"]
    neg_starts, neg_seconds = 0, 0.0
    for c in clips.values():
        kind = c.meta.get("kind", "")
        if not kind:
            continue
        x = c.audio()
        starts = replay_starts(x, c.device, vad, stt)
        if kind == "negative":
            neg_starts += len(starts)
            neg_seconds += len(x) / SR
            rows.append(f"| {c.name} | negative | – | – | – | {len(starts)} | – | {per_hour(len(starts), len(x) / SR):.2f} |")
            continue
        cues = list(c.meta.get("cues", []))
        hits, extra = match_cues(cues, starts)
        labels = energy_labels(x)
        lat = [h - e for h, cue in zip(hits, cues) if h is not None and (e := phrase_end(labels, cue)) is not None]
        med = f"{np.median(lat):.2f}" if lat else "–"
        acc = sum(h is not None for h in hits)
        rows.append(f"| {c.name} | {kind} | {len(cues)} | {acc} | {len(cues) - acc} | {extra} | {med} | – |")
    if neg_seconds:
        rows.append(f"| all negatives | | | | | {neg_starts} | | {per_hour(neg_starts, neg_seconds):.2f} over {neg_seconds / 60:.0f} min |")
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["starts", "mix", "wake", "all"])
    ap.add_argument("--device", default="XVF3800")
    ap.add_argument("--fixtures", default=str(FIXTURES))
    ap.add_argument("--vad", default="auto", help="VAD engine for starts/wake (auto|silero|energy)")
    ap.add_argument("--scorers", default="silero,energy", help="frame detectors for mix")
    ap.add_argument("--report", help="also write the tables to this Markdown file")
    args = ap.parse_args(argv)
    clips = load_clips(Path(args.fixtures), args.device)
    if not clips:
        print(f"no fixtures for {args.device} under {args.fixtures}")
        return 2
    stt = parakeet() if args.mode in ("starts", "wake", "all") else None
    out: list[str] = [f"# Listening evaluation: {args.device}", ""]
    if args.mode in ("starts", "all"):
        out += ["## Turn starts per clip", "", *run_starts(clips, args.vad, stt), ""]
    if args.mode in ("mix", "all"):
        out += ["## Background false alarms during the driver's speech", "",
                *run_mix(clips, [s for s in args.scorers.split(",") if s]), ""]
    if args.mode in ("wake", "all"):
        out += ["## Wake word", "", *run_wake(clips, args.vad, stt), ""]
    text = "\n".join(out)
    print(text)
    if args.report:
        Path(args.report).write_text(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
