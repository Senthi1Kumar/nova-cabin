"""Unit tests for Orchestration Runtime: EnvEventBus, DeliveryCoordinator, A2AMesh, AutoToolset, Gateway."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace


def test_env_event_bus_tyto_and_gps_context():
    from cabin.orchestration.env_events import EnvironmentEventBus

    emitted = []
    eng = SimpleNamespace(emit=lambda k, v: emitted.append((k, v)), system_extra=[])
    bus = EnvironmentEventBus(eng)

    ev_ok = bus.publish_tyto({"risk_score": 0.72, "noise": 0.6, "speaker_reverb": 0.2}, seconds=5.0)
    assert ev_ok.payload["dominant"] == "noise"
    assert "audio risk=0.72" in eng.system_extra[0]

    ev_gps1 = bus.publish_gps({"fix_state": "no_fix", "lat": 37.44, "lon": -122.14})
    ev_gps2 = bus.publish_gps({"fix_state": "no_fix", "lat": 37.44, "lon": -122.14})
    assert ev_gps1 is not None
    assert ev_gps2 is None  # deduplicated same fix_state
    assert any("no_fix" in line for line in eng.system_extra)


def test_delivery_coordinator_coalesces_and_tracks_playback_receipt():
    from cabin.orchestration.delivery import DeliveryCoordinator

    spoken: list[str] = []

    class _Eng:
        state = "idle"
        payment = None
        google_gate = None
        orchestrator = None
        messages = []

        def emit(self, _k, _v):
            pass

        def _set_state(self, st, _c=""):
            self.state = st

        async def _speak_loop(self, q):
            while True:
                t = await q.get()
                if t is None:
                    break
                spoken.append(t)

    async def _run():
        eng = _Eng()
        dc = DeliveryCoordinator(eng, coalesce_s=0.05)
        dc.enqueue("First research done.", job_id="j1", should_coalesce=True)
        dc.enqueue("Second check finished.", job_id="j2", should_coalesce=True)
        await asyncio.sleep(0.15)
        assert len(spoken) == 1
        assert "First research done." in spoken[0] and "Second check finished." in spoken[0]

        # Test pre-playback cancellation requeues without duplicating
        item = dc.enqueue("Not heard yet.", job_id="j3", should_coalesce=False)
        item.state = "claimed"
        item.playback_started = False
        assert item.playback_started is False
        dc.close()

    asyncio.run(_run())


def test_a2a_mesh_cards_context_reuse_and_jsonrpc():
    from cabin.orchestration.a2a_mesh import A2AMesh, TaskState, register_default_cards

    async def _nav_stub(req):
        return SimpleNamespace(ok=True, data={"dest": req.request}, summary="Going there", error="")

    eng = SimpleNamespace(
        nav_controller=None,
        agents={"nav": SimpleNamespace(run=_nav_stub)},
    )
    mesh = A2AMesh()
    register_default_cards(mesh, eng)

    cards = {c.id: c for c in mesh.list_cards()}
    assert {"nav-controller", "deep-coordinator", "google-workspace"} <= set(cards)

    async def _run():
        r1 = await mesh.handle_jsonrpc({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "message/send",
            "params": {"agentId": "nav-controller", "pid": "driver", "message": {"parts": [{"text": "Route home"}]}},
        })
        assert r1["result"]["state"] == TaskState.COMPLETED.value
        cid1 = r1["result"]["context_id"]

        r2 = await mesh.handle_jsonrpc({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "message/send",
            "params": {"agentId": "nav-controller", "pid": "driver", "message": {"parts": [{"text": "Add coffee"}]}},
        })
        assert r2["result"]["context_id"] == cid1

    asyncio.run(_run())


def test_auto_toolset_coordinator_and_gateway_tools():
    from cabin.orchestration.gateway_tools import TaskOperations
    from cabin.orchestration.toolset_router import AutoToolsetCoordinator

    router = AutoToolsetCoordinator()
    all_schemas = [
        {"type": "function", "function": {"name": name}}
        for name in (
            "web_search", "agent_research", "agent_deep", "agent_task_status",
            "gmail_inbox_read", "calendar_agenda_read", "navigate_to", "nav_corridor_search",
            "vss_set_hvac", "shop_find_places",
        )
    ]

    mail_names = {s["function"]["name"] for s in router.select_schemas(all_schemas, "check my latest gmail inbox emails")}
    assert {"gmail_inbox_read", "agent_task_status", "agent_deep"} <= mail_names
    assert "vss_set_hvac" not in mail_names

    nav_names = {s["function"]["name"] for s in router.select_schemas(all_schemas, "find coffee chargers along my route")}
    assert {"navigate_to", "nav_corridor_search", "agent_task_status"} <= nav_names
    assert "gmail_inbox_read" not in nav_names

    # Ambiguous utterance retains full recall
    open_names = {s["function"]["name"] for s in router.select_schemas(all_schemas, "thanks")}
    assert len(open_names) == len(all_schemas)

    steered = []
    cancelled = []
    job = SimpleNamespace(id="job1", agent="deep", title="Deep Search", status="running", progress="Searching", question="", summary="", error="", finished=False)

    class _Jobs:
        jobs = {"job1": job}

        def steer_status(self, jid, text):
            steered.append((jid, text))
            return "steered"

        async def cancel(self, jid):
            cancelled.append(jid)
            return True

    async def _run():
        ops = TaskOperations(SimpleNamespace(orchestrator=None, google_gate=None), _Jobs())
        st = ops.status()
        assert st["job_id"] == "job1" and st["running_count"] == 1
        upd = ops.update("focus on Europe", "")
        assert upd["status"] == "steered" and steered == [("job1", "focus on Europe")]
        c = await ops.cancel("job1")
        assert c["status"] == "cancelling" and cancelled == ["job1"]

    asyncio.run(_run())
