import asyncio

from aio_helper import aio

from cabin.events import EventBus
from cabin.orchestra import Supervisor


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def rig(**kw):
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)
        await asyncio.sleep(0)

    bus = EventBus()
    sup = Supervisor(bus, clock=Clock(), sleep=fake_sleep)
    return sup, bus, sleeps


async def settle(n=20):
    for _ in range(n):
        await asyncio.sleep(0)


def flaky(crashes, starts):
    async def start():
        starts.append(1)
        if len(starts) <= crashes:
            raise RuntimeError("secret detail")
        await asyncio.Event().wait()
    return start


@aio
async def test_child_crash_restarts_with_backoff():
    sup, _, sleeps = rig()
    starts = []
    sup.add("w", flaky(2, starts))
    run = asyncio.ensure_future(sup.run())
    await settle()
    assert sleeps == [1.0, 2.0] and len(starts) == 3
    assert sup.health() == {"w": "ok"}
    await sup.stop()
    await run


@aio
async def test_child_over_budget_is_degraded_and_stays_down():
    sup, _, _ = rig()
    starts = []
    sup.add("w", flaky(99, starts))
    run = asyncio.ensure_future(sup.run())
    await settle()
    assert len(starts) == 4 and sup.health() == {"w": "degraded"}
    await settle()
    assert len(starts) == 4
    sup.revive("w")
    await settle()
    assert len(starts) > 4
    await sup.stop()
    await run


@aio
async def test_transient_child_normal_exit_is_down_not_restarted():
    sup, _, sleeps = rig()
    starts = []

    async def once():
        starts.append(1)

    sup.add("t", once, restart="transient")
    run = asyncio.ensure_future(sup.run())
    await settle()
    assert starts == [1] and sup.health() == {"t": "down"} and sleeps == []
    await sup.stop()
    await run


@aio
async def test_health_change_emits_runtime_health_without_message():
    sup, bus, _ = rig()
    q = bus.subscribe("runtime.")
    sup.add("w", flaky(99, []), max_restarts=0)
    run = asyncio.ensure_future(sup.run())
    await settle()
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    assert [e.data["state"] for e in events] == ["ok", "degraded"]
    last = events[-1].data
    assert last["child"] == "w" and last["error"] == "RuntimeError" and "secret" not in str(last)
    assert set(last) == {"child", "state", "restarts", "error"}
    await sup.stop()
    await run
