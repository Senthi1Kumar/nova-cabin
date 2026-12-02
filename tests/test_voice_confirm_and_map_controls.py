"""Tests for voice confirmation resolution without looping and native 3D map camera controls."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from aio_helper import aio
from test_google_gate import ask, settle

from cabin.config import Settings
from cabin.controller import AssistantController
from cabin.engine import BargeHold, Engine
from cabin.frontend.asr_gate import TranscriptGate
from cabin.google import briefsave
from cabin.google.gate import Gate, parse_confirm_reply
from cabin.google.mcp_http import ToolResult
from cabin.google.workspace import Workspace
from cabin.nav.live_map import LiveMap
from cabin.orchestration.elicitation import ElicitationBroker


class _MockMcp:
    def __init__(self, script=None):
        self.calls = []
        self.script = list(script or [])

    async def call_tool(self, service, name, args, *, pid=None, request_state=None, input_responses=None,
                        approved_attendees=None):
        self.calls.append((service, name, args, request_state, input_responses))
        if self.script:
            return self.script.pop(0)
        return ToolResult({"id": "RES1", "viewUrl": "https://example.com/RES1"}, "")


def _make_engine(tmp_path):
    cfg = Settings({"LISTEN_MODE": "handsfree", "VOICE_PIPELINE": "legacy"})
    eng = Engine(cfg, lambda *_a: None, tmp_path)
    eng.voice_ok = True
    spoken = []

    async def fake_say(text: str):
        spoken.append(text)
        eng.state = "speaking"

    gate = Gate(eng, say=fake_say, timeout=2.0, audit_path=tmp_path / "audit.jsonl")
    eng.google_gate = gate
    eng.orchestrator = SimpleNamespace(broker=ElicitationBroker(eng, timeout_s=2.0))
    return eng, gate, spoken


def test_parse_confirm_reply_and_transcript_gate():
    assert parse_confirm_reply("yes") is True
    assert parse_confirm_reply("Yes, please.") is True
    assert parse_confirm_reply("yep") is True
    assert parse_confirm_reply("approve") is True
    assert parse_confirm_reply("confirm") is True
    assert parse_confirm_reply("uh save it") is True
    assert parse_confirm_reply("no") is False
    assert parse_confirm_reply("nah, cancel") is False
    assert parse_confirm_reply("don't do it") is False
    assert parse_confirm_reply("what is the weather") is None

    tg = TranscriptGate()
    for word in ("yes", "yeah", "yep", "yup", "sure", "no", "nope", "nah", "confirm"):
        assert tg.check(word, 0.2) == "ok"

    assert briefsave.EMAIL_RE.fullmatch("save it as a draft mail")
    assert briefsave.EMAIL_RE.fullmatch("save the brief as a gmail draft please")
    assert briefsave.EMAIL_RE.fullmatch("email me the brief")


@aio
async def test_voice_yes_resolves_foreground_turn_without_cancelling(tmp_path):
    eng, gate, _spoken = _make_engine(tmp_path)
    mcp = _MockMcp()
    ws = Workspace(mcp, gate)
    cancelled = []

    async def foreground_turn():
        try:
            res = await ws.draft_email("driver", "alice@example.com", "Update", "Hello", broker=eng.orchestrator.broker)
            return res
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    eng.state = "thinking"
    eng._turn = asyncio.create_task(foreground_turn())
    await settle()
    assert eng._elicitation_open() is True
    assert eng.accepting_turns() is True

    # Incoming speech while waiting on the Yes/No card must NOT cancel _turn
    eng.voice_barge_in()
    await settle()
    assert not cancelled
    assert not eng._turn.done()

    # Spoken "yes" resolves the active confirm card and completes the draft on the first try
    assert eng.voice_respond("Yes.") is True
    out = await eng._turn
    assert out == {"id": "RES1", "url": "https://example.com/RES1"}
    assert not cancelled
    assert len(mcp.calls) == 1
    assert mcp.calls[0][:2] == ("gmail", "create_draft")


@aio
async def test_voice_barge_final_and_submit_text_resolve_confirm_without_looping(tmp_path):
    eng, gate, _spoken = _make_engine(tmp_path)
    t1 = asyncio.create_task(gate.confirm({"action": "save_doc", "title": "Project Brief"}))
    await settle()
    eng.state = "speaking"
    eng._barge = BargeHold(False, 0.0)
    assert eng.voice_barge_final("yes", 0.3) is True
    assert await t1 is True
    assert eng._barge is None

    # submit_text("yes") while confirm is open resolves without cancelling _turn
    mcp = _MockMcp()
    ws = Workspace(mcp, gate)
    eng.state = "thinking"
    eng._turn = asyncio.create_task(ws.save_doc("driver", "Project Brief", "Summary", broker=eng.orchestrator.broker))
    await settle()
    eng.submit_text("approve")
    await settle()
    res = await eng._turn
    assert res["id"] == "RES1"
    assert len(mcp.calls) == 1


@aio
async def test_gated_call_with_broker_does_not_double_prompt_same_action(tmp_path):
    eng, gate, spoken = _make_engine(tmp_path)
    mcp = _MockMcp([ask("Allow Drive to create a document 'Project Brief'?")])
    ws = Workspace(mcp, gate)

    task = asyncio.create_task(ws.save_doc("driver", "Project Brief", "Notes", broker=eng.orchestrator.broker))
    await settle()
    assert len(spoken) == 1
    assert eng.voice_respond("yes") is True
    res = await task
    assert res["id"] == "RES1"
    # Second MCP call answered ALLOW_ONCE automatically without re-speaking a duplicate confirm prompt
    assert len(spoken) == 1
    assert len(mcp.calls) == 2
    assert mcp.calls[1][4] == {"k": {"action": "accept", "content": {"d": "ALLOW_ONCE"}}}


class _MapLibSpy:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if not name.startswith("nova_map_"):
            raise AttributeError(name)
        if name == "nova_map_bearing":
            return lambda *_a: 42.5
        return lambda *a: self.calls.append((name, a))


def _live_map_spy():
    events = []
    eng = SimpleNamespace(
        emit=lambda k, v: events.append((k, v)),
        nav=SimpleNamespace(agent=SimpleNamespace(active=True)),
        nav_open=True,
        cfg=SimpleNamespace(get=lambda k, d="": "on" if k == "MAP_HEADING_UP" else d, flag=lambda _k, d=True: d),
        vehicle=SimpleNamespace(lat=10.80, lon=78.68, heading=135.0),
        thermal_flags={},
    )
    live = LiveMap(eng)
    live._lib = _MapLibSpy()
    live._map = 1
    live._shown = True
    live._nav_route = [(10.80, 78.68), (10.83, 78.69), (10.86, 78.70)]
    return live, eng, events


def test_live_map_zoom_compass_north_and_5s_overview():
    live, _eng, events = _live_map_spy()

    # Follow zoom in & out
    off1 = live.zoom_by(1.0)
    assert off1 == 1.0
    assert ("nova_map_follow_zoom", (1, 1.0)) in live._lib.calls

    # Dragging switches zoom_by to scale_by at cursor + keeps offset persisted
    live._lib.calls.clear()
    live.hold(True)
    off2 = live.zoom_by(-0.5, ax=400.0, ay=250.0)
    assert off2 == 0.5
    scale_calls = [c for c in live._lib.calls if c[0] == "nova_map_scale_by"]
    assert len(scale_calls) == 1 and scale_calls[0][1][2:4] == (400.0, 250.0)

    # North compass calibrates heading_up=0 and emits patch nav update
    live._lib.calls.clear()
    events.clear()
    res = live.calibrate_north()
    assert res == {"north_up": True, "bearing": 0.0}
    follow_calls = [c for c in live._lib.calls if c[0] == "nova_map_follow"]
    assert follow_calls and follow_calls[-1][1][1:3] == (1, 0)
    assert any(k == "nav" and v.get("_patch") and v.get("north_up") is True for k, v in events)

    # Overview button fits route + destination, holds briefly (0.08s in test), then returns to 3D puck view
    live._lib.calls.clear()
    events.clear()
    assert live.trigger_overview(hold_s=0.08) is True
    assert any(c[0] == "nova_map_fit" for c in live._lib.calls)
    assert any(k == "nav" and v.get("camera_mode") == "overview" for k, v in events)

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if any(k == "nav" and v.get("camera_mode") == "follow_3d" for k, v in events):
            break
        time.sleep(0.02)
    else:
        raise AssertionError("overview did not auto-return to follow_3d puck view")

    follow_after = [c for c in live._lib.calls if c[0] == "nova_map_follow"]
    assert follow_after[-1][1][1] == 1
    assert abs(follow_after[-1][1][3] - 18.0) < 1e-6  # 17.5 + 0.5 saved zoom offset
    assert follow_after[-1][1][4] == 45.0             # 3D tilt restored


def test_controller_merges_nav_patch_without_wiping_route_metadata():
    ctl = AssistantController()
    ctl.apply("nav", {"name": "Airport", "eta": "4:20 PM", "duration": "22 min", "distance": "14.2 km"})
    ctl.apply("nav", {"_patch": True, "camera_mode": "overview", "north_up": True})
    assert ctl._nav["name"] == "Airport"
    assert ctl._nav["eta"] == "4:20 PM"
    assert ctl._nav["camera_mode"] == "overview"
    assert ctl._nav["north_up"] is True
