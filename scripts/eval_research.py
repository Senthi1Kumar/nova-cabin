"""Live research eval: runs the real pipeline and models on each eval case.

    .venv/bin/python scripts/eval_research.py --live [--case N] [--steer "instruction" --steer-after SECONDS]

Spends model and search credit. Keys come from the repo settings and are never printed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx

from cabin.agents.base import AgentRequest
from cabin.agents.lc.pipeline import ResearchPipeline
from cabin.config import Settings

CASES = ROOT / "tests" / "eval" / "research_brief" / "cases.json"


class _Tools:
    """Fallback when the real Toolbox cannot be built: location unknown, no web_search."""

    async def run(self, name, args):
        return {"known": False, "error": "unavailable in eval"}, None, None


class _Engine:
    def __init__(self, cfg: Settings, http: httpx.AsyncClient, lat: float, lon: float) -> None:
        self.cfg, self.http = cfg, http
        self.tools_kind = "stub"
        self.tools = _Tools()
        try:
            from cabin.services.info import Charging, Search, Weather
            from cabin.services.maps import Maps
            from cabin.tools import Toolbox, Vehicle

            cache = Path.home() / ".cache" / "nova-cabin" / "eval"
            vehicle = Vehicle(name="Eval", lat=lat, lon=lon, place="", battery_pct=80, range_full_mi=300,
                              cabin_temp_f=72, fix_state="fix")
            maps = Maps(cfg, http, cache)
            search = Search(cfg, http, cache)
            weather = Weather(cfg, http)
            charging = Charging(cfg, http, maps)
            self.tools = Toolbox(cfg, maps, search, weather, charging, vehicle)
            self.tools_kind = "toolbox"
        except Exception:  # noqa: BLE001
            self.tools = _Tools()


class _Gate:
    async def ask(self, question, timeout_s):
        return None


def _err(e: BaseException) -> str:
    msg = re.sub(r"https?://\S+", "", str(e))[:80].strip()
    return f"{type(e).__name__}: {msg}" if msg else type(e).__name__


DEFAULT_STEER_AFTER = 20.0


def checkpoint_db() -> Path:
    return Path.home() / ".cache" / "nova-cabin" / "eval_research.sqlite"


def build_settings() -> Settings:
    """Repo settings with the checkpoint database pointed at the eval file, never the app's."""
    db = checkpoint_db()
    db.parent.mkdir(parents=True, exist_ok=True)
    cfg = Settings.load()
    cfg.raw["RESEARCH_CHECKPOINT_DB"] = str(db)
    return cfg


def job_id_for(case: dict) -> str:
    return f"eval-{case['id']}-{uuid.uuid4().hex[:6]}"


def resolve_steer(case: dict, steer: str, steer_after: float | None) -> tuple[str, float]:
    """The steer text and delay: the command line wins, else the case's own."""
    text = steer or str(case.get("steer") or "")
    after = steer_after if steer_after is not None else float(case.get("steer_after", DEFAULT_STEER_AFTER))
    return text, float(after)


async def _steer_later(engine, job_id: str, text: str, after: float, out: dict) -> None:
    await asyncio.sleep(after)
    run = (getattr(engine, "_research_runs", None) or {}).get(job_id)
    out["steer"] = {"text": text, "after_s": after, "accepted": bool(run is not None and run.steer(text))}


async def run_case(case: dict, cfg: Settings, http: httpx.AsyncClient, lat: float, lon: float,
                   steer: str = "", steer_after: float | None = None) -> dict:
    steer, steer_after = resolve_steer(case, steer, steer_after)
    engine = _Engine(cfg, http, lat, lon)
    pipe = ResearchPipeline(engine, gate=_Gate())
    t0 = time.perf_counter()
    row: dict = {"id": case["id"], "request": case["request"], "tools": engine.tools_kind}
    job_id = job_id_for(case)
    steer_task = (asyncio.ensure_future(_steer_later(engine, job_id, steer, steer_after, row))
                  if steer else None)
    try:
        data, overview = await pipe.run(AgentRequest(case["request"], context={"job_id": job_id}))
    except Exception as e:  # noqa: BLE001
        row.update(error=_err(e), wall_s=round(time.perf_counter() - t0, 1))
        return row
    finally:
        if steer_task is not None:
            steer_task.cancel()
            await asyncio.gather(steer_task, return_exceptions=True)
    brief, st = data["brief"], data["stats"]
    row.update(
        wall_s=round(time.perf_counter() - t0, 1),
        model_calls=st["model_calls"],
        tool_calls=st["tool_calls"],
        cost_usd=data["cost_usd"],
        subtopics=st["plan_subtopics"],
        claims=st["claims"],
        provider_calls=st.get("provider_calls", {}),
        model_usd=st.get("model_usd", 0.0),
        search_usd=st.get("search_usd", 0.0),
        search_credits=st.get("search_credits", 0.0),
        dropped_ungrounded=st.get("dropped_ungrounded", 0),
        dropped_unsupported=st.get("dropped_unsupported", 0),
        dropped_low_quality=st.get("dropped_low_quality", 0),
        bullets_removed=st.get("bullets_removed", 0),
        claims_unrendered=st.get("claims_unrendered", 0),
        not_covered=brief["not_covered"],
        degraded=data["degraded"],
        sources=len(brief["sources"]),
        overview=overview,
        brief=brief,
    )
    return row


def _line(r: dict) -> str:
    if "error" in r:
        return f"{r['id']}: ERROR {r['error']} ({r['wall_s']}s)"
    return (f"{r['id']}: {r['wall_s']}s, model calls {r['model_calls']}, tool calls {r['tool_calls']}, "
            f"cost ${r['cost_usd']:.4f}, subtopics {r['subtopics']}, claims confirmed/single/conflicting/unverified "
            f"{r['claims'].get('confirmed', 0)}/{r['claims'].get('single_source', 0)}/"
            f"{r['claims'].get('conflicting', 0)}/{r['claims'].get('unverified', 0)}, "
            f"sources {r['sources']}, "
            f"not covered {len(r['not_covered'])}, providers {r['provider_calls']}, "
            f"model ${r['model_usd']:.4f} + search ${r['search_usd']:.4f}, search credits {r['search_credits']:g}, "
            f"dropped ungrounded {r['dropped_ungrounded']}, unsupported {r['dropped_unsupported']}, low quality {r['dropped_low_quality']}, bullets removed {r['bullets_removed']}, unrendered {r['claims_unrendered']}"
            + (f", steer {r['steer']['accepted']}" if "steer" in r else ""))


async def main_async(args) -> int:
    cases = json.loads(CASES.read_text())
    if args.case is not None:
        if not 1 <= args.case <= len(cases):
            print(f"--case must be 1..{len(cases)}")
            return 2
        cases = [cases[args.case - 1]]
    cfg = build_settings()
    if cfg.llm() is None:
        print("No LLM provider configured in .env")
        return 2
    results = []
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as http:
        for case in cases:
            r = await run_case(case, cfg, http, args.lat, args.lon, args.steer, args.steer_after)
            results.append(r)
            if len(results) == 1:
                print(f"tools: {r['tools']}", flush=True)
            print(_line(r), flush=True)
    out = ROOT / "runs" / f"eval_research_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(results, indent=2, default=str))
    print(f"wrote {out.relative_to(ROOT)}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="run real models and search (spends credit)")
    ap.add_argument("--case", type=int, help="1-based case number from cases.json")
    ap.add_argument("--lat", type=float, default=11.0168, help="eval location latitude (default Coimbatore)")
    ap.add_argument("--lon", type=float, default=76.9558, help="eval location longitude")
    ap.add_argument("--steer", default="", help="instruction sent to the running job, e.g. 'focus on second-hand tractors'")
    ap.add_argument("--steer-after", type=float, default=None, help="seconds into the run before the steer (default 20)")
    args = ap.parse_args()
    if args.steer_after is not None and not args.steer:
        ap.error("--steer-after requires --steer")
    if not args.live:
        ap.error("--live is required; the offline eval runs under pytest")
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
