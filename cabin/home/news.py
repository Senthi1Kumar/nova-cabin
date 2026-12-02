"""One headline for the news chip, picked from the driver's interests in turn and cached."""
from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger("home.news")

CACHE_S = 2 * 3600.0
RETRY_S = 5 * 60.0
TITLE_CHARS = 40
FULL_TITLE_CHARS = 160
SEARCH_TIMEOUT_S = 8.0


def read_interests(engine) -> list[str]:
    try:
        profile = engine.memory.profile
        return [str(i) for i in profile.load().interests if str(i).strip()]
    except Exception as exc:                                         # noqa: BLE001
        log.debug("interests unavailable (%s)", type(exc).__name__)
        return []


class NewsPicker:
    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._cache: dict[str, tuple[float, str, str]] = {}
        self._turn: dict[str, int] = {}
        self._failed: dict[str, float] = {}

    def cached(self, pid: str) -> str | None:
        hit = self._cache.get(pid)
        if hit is not None and self._clock() - hit[0] < CACHE_S:
            return hit[1]
        return None

    def full_cached(self, pid: str) -> str | None:
        hit = self._cache.get(pid)
        if hit is not None and self._clock() - hit[0] < CACHE_S:
            return hit[2]
        return None

    async def headline(self, engine, pid: str, fetch: bool = True) -> str | None:
        title = self.cached(pid)
        if title is not None or not fetch:
            return title
        now = self._clock()
        if now - self._failed.get(pid, -RETRY_S) < RETRY_S:
            return None
        interests = await asyncio.to_thread(read_interests, engine)
        search = getattr(engine, "search", None)
        if not interests or search is None:
            return None
        turn = self._turn.get(pid, 0)
        self._turn[pid] = turn + 1
        interest = interests[turn % len(interests)]
        try:
            res = await asyncio.wait_for(search.run(f"{interest} news", n=3, news=True), SEARCH_TIMEOUT_S)
            first = next((r for r in (res.get("results") or []) if str(r.get("title") or "").strip()), None)
        except Exception as exc:                                     # noqa: BLE001
            log.info("news headline failed (%s)", type(exc).__name__)
            first = None
        if first is None:
            self._failed[pid] = now
            return None
        full = " ".join(str(first["title"]).split())[:FULL_TITLE_CHARS].rstrip()
        title = full[:TITLE_CHARS].rstrip()
        self._cache[pid] = (self._clock(), title, full)
        log.info("news headline cached interests=%d", len(interests))
        return title
