"""Keeps long-running child tasks alive on the engine loop and reports their health on the event bus."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

log = logging.getLogger("supervisor")

Health = Literal["ok", "degraded", "down"]


@dataclass
class _Child:
    name: str
    start: Callable[[], Awaitable[None]]
    restart: str
    max_restarts: int
    window_s: float
    backoff_s: tuple[float, ...]
    state: Health = "down"
    restarts: int = 0
    crashes: deque = field(default_factory=deque)
    task: asyncio.Task | None = None
    revived: asyncio.Event | None = None


class Supervisor:
    """Runs each registered child as a task. A child that raises is restarted after a backoff; one that crashes
    more than ``max_restarts`` times inside ``window_s`` is ``degraded`` and stays stopped until ``revive``."""

    def __init__(self, events, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._events = events
        self._clock = clock
        self._sleep = sleep
        self._children: dict[str, _Child] = {}
        self._running = False
        self._stopped: asyncio.Event | None = None

    def add(self, name: str, start: Callable[[], Awaitable[None]], *,
            restart: Literal["permanent", "transient"] = "permanent", max_restarts: int = 3,
            window_s: float = 60.0, backoff_s: tuple[float, ...] = (1.0, 2.0, 5.0)) -> None:
        if name in self._children:
            raise ValueError(f"child {name!r} is already registered")
        child = _Child(name, start, restart, max_restarts, window_s, tuple(backoff_s) or (1.0,))
        self._children[name] = child
        if self._running:
            child.task = asyncio.ensure_future(self._supervise(child))

    async def run(self) -> None:
        """Start every child and return when ``stop`` is called."""
        self._running = True
        self._stopped = asyncio.Event()
        for child in self._children.values():
            if child.task is None:
                child.task = asyncio.ensure_future(self._supervise(child))
        await self._stopped.wait()

    async def stop(self) -> None:
        self._running = False
        tasks = [c.task for c in self._children.values() if c.task is not None and not c.task.done()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._stopped is not None:
            self._stopped.set()

    def revive(self, name: str) -> None:
        """Restart a ``degraded`` or ``down`` child with a fresh crash budget."""
        child = self._children[name]
        child.crashes.clear()
        child.restarts = 0
        if child.task is not None and not child.task.done():
            if child.revived is not None:
                child.revived.set()
            return
        if self._running:
            child.task = asyncio.ensure_future(self._supervise(child))

    def health(self) -> dict[str, Health]:
        return {name: c.state for name, c in self._children.items()}

    def _set(self, child: _Child, state: Health, error: str = "") -> None:
        if child.state == state:
            return
        child.state = state
        log.info("child %s is %s", child.name, state)
        publish = getattr(self._events, "publish", None)
        if publish is not None:
            publish("runtime.health", {"child": child.name, "state": state, "restarts": child.restarts,
                                       "error": error})

    async def _supervise(self, child: _Child) -> None:
        while True:
            self._set(child, "ok")
            error = ""
            try:
                await child.start()
            except asyncio.CancelledError:
                raise
            except Exception as e:                                   # noqa: BLE001
                error = type(e).__name__
                log.error("child %s crashed: %s", child.name, error)
            else:
                if child.restart == "transient":
                    self._set(child, "down")
                    return
            now = self._clock()
            child.crashes.append(now)
            while child.crashes and now - child.crashes[0] > child.window_s:
                child.crashes.popleft()
            child.restarts += 1
            if len(child.crashes) > child.max_restarts:
                self._set(child, "degraded", error)
                child.revived = asyncio.Event()
                await child.revived.wait()
                child.revived = None
                continue
            await self._sleep(child.backoff_s[min(len(child.crashes) - 1, len(child.backoff_s) - 1)])
