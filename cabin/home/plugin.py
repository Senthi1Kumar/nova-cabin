"""Wires the home screen into the engine: the ``home`` emit, the chip action and a supervised refresher."""
from __future__ import annotations

import asyncio
import contextlib
import logging

from .chips import HomeState, handle_chip, home_state
from .comfort import precip_from_forecast

log = logging.getLogger("home")

REFRESH_S = 5 * 60.0
WEATHER_EVERY_S = 30 * 60.0
WEATHER_TIMEOUT_S = 8.0
CONFIRMED = ("driver", "someone")


def install(engine) -> None:
    events = getattr(engine, "events", None)
    supervisor = getattr(engine, "supervisor", None)
    if events is None or supervisor is None:
        log.info("home needs the event bus and supervisor; skipped")
        return
    engine.home = home = HomeState()
    st: dict = {"pid": None, "name": "", "closed": False, "queue": None, "hooked": False, "tasks": set()}
    wake = asyncio.Event()

    def sync_presence() -> None:
        info = {}
        try:
            mon = getattr(engine, "presence", None)
            info = mon.info() if mon is not None else {}
        except Exception:                                            # noqa: BLE001
            info = {}
        confirmed = info.get("state") in CONFIRMED and info.get("pid")
        st["pid"] = info.get("pid") if confirmed else None
        st["name"] = info.get("name") or "" if confirmed else ""

    def profile_name(pid: str) -> str:
        profiles = getattr(getattr(engine, "driver_sheet", None), "profiles", None)
        try:
            for p in profiles.all() if profiles is not None else []:
                if p.get("id") == pid and p.get("name"):
                    return str(p["name"])
        except Exception:                                            # noqa: BLE001
            return ""
        return ""

    async def publish(fetch: bool = False) -> None:
        pid = st["pid"]
        name = (st["name"] or profile_name(pid)) if pid else None
        now = engine.locale.now()
        engine.emit("home", await home_state(engine, pid, name, now, fetch=fetch))

    async def refresh_weather() -> None:
        tools = getattr(engine, "tools", None)
        weather = getattr(engine, "weather", None)
        if weather is None or not getattr(tools, "located", False):
            return
        v = engine.vehicle
        try:
            fc = await asyncio.wait_for(weather.forecast(v.lat, v.lon, 1), WEATHER_TIMEOUT_S)
        except Exception as exc:                                     # noqa: BLE001
            log.info("home weather unavailable (%s)", type(exc).__name__)
            return
        home.weather = precip_from_forecast(fc, engine.locale.now())
        wake.set()

    async def weather_loop() -> None:
        while not st["closed"]:
            await refresh_weather()
            await asyncio.sleep(WEATHER_EVERY_S)

    async def news_fill() -> None:
        pid = st["pid"]
        if pid and home.news.cached(pid) is None and await home.news.headline(engine, pid, True):
            wake.set()

    async def forward(q: asyncio.Queue) -> None:
        while True:
            await q.get()
            sync_presence()
            wake.set()

    async def run() -> None:
        if st["queue"] is None:
            st["queue"] = events.subscribe("presence.")
        q = st["queue"]
        sync_presence()
        helpers = [asyncio.ensure_future(forward(q)), asyncio.ensure_future(weather_loop())]
        jobs = getattr(engine, "agent_jobs", None)
        if jobs is not None and not st["hooked"]:
            st["hooked"] = True
            jobs.on_finish.append(lambda _job: wake.set())
        fill: asyncio.Task | None = None
        try:
            while not st["closed"]:
                wake.clear()
                await publish()
                if fill is None or fill.done():
                    fill = asyncio.ensure_future(news_fill())
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(wake.wait(), REFRESH_S)
        finally:
            for t in (*helpers, fill):
                if t is not None:
                    t.cancel()

    async def on_chip(payload: dict) -> None:
        chip, pid = str((payload or {}).get("id") or ""), st["pid"]
        if chip == "day_brief":
            task = asyncio.ensure_future(handle_chip(engine, chip, pid))
            st["tasks"].add(task)
            task.add_done_callback(st["tasks"].discard)
        else:
            await handle_chip(engine, chip, pid)
        wake.set()

    async def close() -> None:
        st["closed"] = True
        wake.set()
        for t in list(st["tasks"]):
            t.cancel()

    supervisor.add("home", run, restart="transient")
    engine.action_handlers["home_chip"] = on_chip
    closers = getattr(engine, "closers", None)
    if closers is not None:
        closers.append(close)
