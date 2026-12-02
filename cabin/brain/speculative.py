"""Speculative T0 read-only tool prefetch from partial ASR transcripts (arXiv:2610.07641).

Only ``T0`` tools (read-only lookups) are ever eligible. Any ``T1-T5`` tool is strictly ignored.
Entries expire after ``ttl_s`` and are cleared on turn end or driver profile switches.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable

from ..guard.classes import tool_class

log = logging.getLogger("brain.speculative")

RunnerFn = Callable[[str, dict], Awaitable[tuple[dict, dict | None, dict | None]]]

_DIAG_RE = re.compile(
    r"\b(?:tire\s+pressures?|tyre\s+pressures?|battery\s+(?:level|soc|charge|range)|"
    r"range\s+left|check\s+(?:diagnostics|tires|tyres|dtcs?))\b",
    re.IGNORECASE,
)
_WEATHER_RE = re.compile(r"\b(?:weather|forecast|rain(?:ing)?\s+outside)\b", re.IGNORECASE)
_LOC_RE = re.compile(r"\b(?:where\s+am\s+i|current\s+location|what\s+city)\b", re.IGNORECASE)


def _key(name: str, args: dict | None) -> tuple[str, str]:
    return (name, json.dumps(args or {}, sort_keys=True, ensure_ascii=False))


class SpeculativePrefetch:
    """Debounced background T0 prefetch cache keyed by ``(tool_name, canonical_args)``."""

    def __init__(
        self,
        runner: RunnerFn,
        *,
        ttl_s: float = 15.0,
        await_cap_s: float = 0.35,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._runner = runner
        self.ttl_s = max(1.0, float(ttl_s))
        self.await_cap_s = max(0.05, float(await_cap_s))
        self._clock = clock
        self._inflight: dict[tuple[str, str], asyncio.Task] = {}
        self._cache: dict[tuple[str, str], tuple[float, tuple[dict, dict | None, dict | None]]] = {}

    @staticmethod
    def match_partial(text: str) -> tuple[str, dict] | None:
        clean = (text or "").strip()
        if len(clean.split()) < 3:
            return None
        if _DIAG_RE.search(clean):
            return ("vss_diagnostics", {})
        if _WEATHER_RE.search(clean):
            return ("get_weather", {"location": "here"})
        if _LOC_RE.search(clean):
            return ("get_current_location", {})
        return None

    async def _run_and_store(self, k: tuple[str, str], name: str, args: dict) -> tuple[dict, dict | None, dict | None] | None:
        try:
            res = await self._runner(name, args)
            out = res[0] if isinstance(res, tuple) and res else None
            if isinstance(out, dict) and out.get("error"):
                return None
            self._cache[k] = (self._clock(), res)
            return res
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("speculative prefetch failed for %s", name, exc_info=True)
            return None
        finally:
            self._inflight.pop(k, None)

    def on_partial(self, text: str) -> bool:
        """Start at most one background T0 fetch when a partial transcript clearly matches."""
        matched = self.match_partial(text)
        if matched is None:
            return False
        name, args = matched
        if tool_class(name) != "T0":
            return False
        k = _key(name, args)
        cached = self._cache.get(k)
        if cached is not None and self._clock() - cached[0] <= self.ttl_s:
            return False
        if k in self._inflight and not self._inflight[k].done():
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        self._inflight[k] = loop.create_task(self._run_and_store(k, name, args))
        return True

    async def consume(self, name: str, args: dict | None = None) -> tuple[dict, dict | None, dict | None] | None:
        """Return fresh cached T0 result or wait briefly for matching in-flight prefetch; never for T1-T5."""
        if tool_class(name) != "T0":
            return None
        k = _key(name, args)
        cached = self._cache.pop(k, None)
        if cached is not None:
            ts, res = cached
            if self._clock() - ts <= self.ttl_s:
                log.debug("speculative hit: %s", name)
                return res
        task = self._inflight.get(k)
        if task is not None and not task.done():
            try:
                res = await asyncio.wait_for(asyncio.shield(task), timeout=self.await_cap_s)
                if res is not None:
                    self._cache.pop(k, None)
                    return res
            except TimeoutError:
                return None
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                return None
        return None

    def clear(self) -> None:
        for task in list(self._inflight.values()):
            if not task.done():
                task.cancel()
        self._inflight.clear()
        self._cache.clear()
