import asyncio

from aio_helper import aio

from cabin.events import EventBus


@aio
async def test_bus_prefix_subscribe_receives_only_matching():
    bus = EventBus()
    q = bus.subscribe("presence.")
    bus.publish("presence.arrived", {"pid": "a"})
    bus.publish("dms.state", {"eyes_on_road": True})
    await asyncio.sleep(0)
    assert q.qsize() == 1
    ev = q.get_nowait()
    assert ev.kind == "presence.arrived" and ev.data == {"pid": "a"} and ev.at > 0
    assert bus.last("dms.state").data == {"eyes_on_road": True}
    assert bus.last("nothing") is None


@aio
async def test_bus_bounded_drops_oldest():
    bus = EventBus()
    q = bus.subscribe("x.")
    for i in range(70):
        bus.publish("x.n", {"i": i})
    assert q.qsize() == 64
    assert q.get_nowait().data["i"] == 6
    last = None
    while not q.empty():
        last = q.get_nowait()
    assert last.data["i"] == 69


@aio
async def test_publish_from_another_thread_reaches_subscriber():
    bus = EventBus()
    q = bus.subscribe("t.")
    await asyncio.to_thread(bus.publish, "t.k", {})
    ev = await asyncio.wait_for(q.get(), 1)
    assert ev.kind == "t.k"
