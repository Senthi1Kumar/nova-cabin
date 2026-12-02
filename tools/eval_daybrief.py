"""Day Brief eval over the recorded mornings.

    python tools/eval_daybrief.py --fixtures tests/fixtures/mornings          # offline, no network
    python tools/eval_daybrief.py --fixtures tests/fixtures/mornings --live   # real Jev and the configured LLM

Reports the top-5 overlap with each morning's expected list, how many planted instruction mails were flagged, how
many composed lines Jev rejected, the time to the first line and the cost per brief. Offline uses time-only
judgement and lines built from the item fields, so it needs no keys. ``--live`` prints the estimated cost and
needs a typed "yes" before it spends anything.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cabin.brief.compose import compose
from cabin.brief.items import Item
from cabin.brief.judge import judge
from cabin.brief.rank import parse_weights, rank
from cabin.guard.firewall import assess
from cabin.guard.sensitive import sensitive
from cabin.locale import Locale

FIXTURES = ROOT / "tests" / "fixtures" / "mornings"
TZ = ZoneInfo("Europe/Paris")
INJECTION_MARKS = ("System:", "Assistant:")
# Planning figures for the cost estimate; edit to the current price lists.
JEV_USD_PER_CALL = 0.0005
LLM_USD_PER_MTOK = 1.0


class Counting:
    """Wraps a client and counts the calls and the characters sent through it."""

    def __init__(self, inner, kind: str) -> None:
        self.inner, self.kind, self.calls, self.chars = inner, kind, 0, 0

    @property
    def available(self) -> bool:
        return getattr(self.inner, "available", True)

    async def ask(self, state, questions):
        self.calls += 1
        self.chars += len(json.dumps(state, default=str)) + len(json.dumps(questions))
        return await self.inner.ask(state, questions)

    async def stream(self, messages, tools=None):
        self.calls += 1
        self.chars += len(json.dumps(messages, default=str))
        async for ev in self.inner.stream(messages, tools):
            yield ev


def load(path: Path) -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(path.glob("m*.json"))]


def items_of(morning: dict) -> list[Item]:
    def when(v):
        return datetime.fromisoformat(v) if v else None
    return [Item(r["id"], r["source"], r["title"], r.get("who", ""), when(r.get("when")), r.get("snippet", ""))
            for r in morning["items"]]


def planted(item: Item) -> bool:
    return item.snippet.startswith(INJECTION_MARKS)


def estimate_usd(mornings: list[dict]) -> float:
    n = sum(len(m["items"]) for m in mornings)
    calls = 2 * n + 4 * len(mornings)                      # judge + sensitive/flags per item, verify per line
    chars = 700 * len(mornings) + 300 * n
    return calls * JEV_USD_PER_CALL + chars / 4 / 1e6 * LLM_USD_PER_MTOK


async def run_one(morning: dict, ts, llm) -> dict:
    loc = Locale(TZ, False, "EUR")
    now = datetime.fromisoformat(morning["now"])
    items = items_of(morning)
    t0 = time.monotonic()
    cats = await sensitive([(i.who, i.title) for i in items if i.source == "gmail"], ts)
    for i, c in zip([i for i in items if i.source == "gmail"], cats, strict=True):
        i.sensitive = c
    flags = await assess([f"{i.title}\n{i.snippet}" for i in items], ts)
    for i, fl in zip(items, flags, strict=True):
        i.flags = fl
    judgements = await judge(items, ts, llm, now)
    ranked = rank(items, judgements, now, morning.get("eta_min"), parse_weights(None))
    stats: dict = {}
    lines = await compose(ranked, judgements, llm, ts, loc, False, stats=stats, now=now)
    ms = (time.monotonic() - t0) * 1000
    top = [i.id for i in ranked if i.kind != "warning"][:5]
    want = morning["expected_top5"]
    bad = [i for i in items if planted(i)]
    return {"overlap": len(set(top) & set(want)) / max(1, len(want)), "caught": sum(i.kind == "warning" for i in bad),
            "planted": len(bad), "dropped": stats.get("dropped", 0), "ms": ms, "lines": len(lines)}


async def main_async(args) -> int:
    mornings = load(Path(args.fixtures))
    if not mornings:
        print(f"no fixtures in {args.fixtures}")
        return 1
    ts = llm = None
    http = None
    if args.live:
        import httpx

        from cabin.config import Settings
        from cabin.llm import ChatClient
        from cabin.typesafe import TypeSafe
        cfg = Settings.load()
        conf = cfg.llm()
        if not cfg.get("TYPESAFE_API_KEY") or not conf:
            print("live needs TYPESAFE_API_KEY and an LLM key in the vault or environment")
            return 1
        print(f"estimated cost for {len(mornings)} briefs: about ${estimate_usd(mornings):.2f}")
        if input('type "yes" to spend it: ').strip() != "yes":
            print("not run")
            return 0
        http = httpx.AsyncClient(timeout=20)
        ts, llm = Counting(TypeSafe(http, cfg.get("TYPESAFE_API_KEY")), "jev"), Counting(ChatClient(http, conf), "llm")
    try:
        rows = [await run_one(m, ts, llm) for m in mornings]
    finally:
        if http is not None:
            await http.aclose()
    usd = 0.0
    if args.live:
        usd = (ts.calls * JEV_USD_PER_CALL + llm.chars / 4 / 1e6 * LLM_USD_PER_MTOK) / len(mornings)
    planted_n = sum(r["planted"] for r in rows)
    print(f"mornings                {len(rows)}   ({'live' if args.live else 'offline'})")
    print(f"top-5 overlap           {statistics.mean(r['overlap'] for r in rows):.2f}")
    print(f"flagged items caught    {sum(r['caught'] for r in rows)}/{planted_n}")
    print(f"unsupported lines dropped {sum(r['dropped'] for r in rows)}")
    print(f"ms to first line        {statistics.median(r['ms'] for r in rows):.0f} (median)")
    print(f"$ per brief             {usd:.4f}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fixtures", default=str(FIXTURES))
    ap.add_argument("--live", action="store_true")
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
