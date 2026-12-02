import asyncio
import json

from aio_helper import aio

from cabin.google.gate import Gate
from cabin.google.mcp_http import Choice, InputRequired
from cabin.google.workspace import Declined, Workspace

BODY = "SECRET BODY TEXT"


class Eng:
    def __init__(self):
        self.events = []
        self.intercepts = []
        self.action_handlers = {}

    def emit(self, kind, value):
        self.events.append((kind, value))


class FakeContacts:
    def __init__(self):
        self.table: dict = {}

    async def find(self, pid, name):
        return list(self.table.get(name, []))


class FakeMcp:
    def __init__(self, script=None):
        self.calls = []
        self.script = list(script or [])
        self.contacts = FakeContacts()
        self.event: dict = {}

    async def call_tool(self, service, name, args, *, pid=None, request_state=None, input_responses=None,
                        approved_attendees=None):
        from cabin.google.mcp_http import ToolResult, private_calendar_args
        if name == "get_event":
            return ToolResult(self.event, "")
        args, dropped = private_calendar_args(service, name, args, approved_attendees)
        self.calls.append((service, name, args, request_state, input_responses))
        res = self.script.pop(0) if self.script else ToolResult({"id": "DOC1", "viewUrl": "https://docs/x"}, "ok")
        res.attendees_dropped = dropped
        return res


def rig(timeout=2.0, tmp_path=None, script=None):
    eng = Eng()
    spoken = []

    async def say(t):
        spoken.append(t)

    gate = Gate(eng, say=say, timeout=timeout, audit_path=tmp_path / "audit.jsonl")
    mcp = FakeMcp(script)
    return eng, gate, mcp, Workspace(mcp, gate), spoken


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


def ask(ir_msg, choices=("ALLOW_ONCE", "ALLOW_ALWAYS")):
    return InputRequired(ir_msg, [Choice(c, c) for c in choices], "ST",
                         {"k": {"params": {"requestedSchema": {"properties": {"d": {}}}}}})


@aio
async def test_no_yes_no_call(tmp_path):
    eng, gate, mcp, ws, spoken = rig(tmp_path=tmp_path)
    t = asyncio.create_task(ws.save_doc("p", "Brief", BODY))
    await settle()
    assert await gate.intercept("no thanks") is True
    try:
        await t
        raise AssertionError("should be declined")
    except Declined:
        pass
    assert mcp.calls == []
    assert any(k == "card" and v and v["kind"] == "confirm" and v["action"] == "save_doc" for k, v in eng.events)
    assert "Brief" in spoken[0] and "yes or no" in spoken[0]


@aio
async def test_yes_calls_once(tmp_path):
    _eng, gate, mcp, ws, _ = rig(tmp_path=tmp_path)
    t = asyncio.create_task(ws.save_doc("p", "Brief", BODY))
    await settle()
    assert await gate.intercept("yes please") is True
    assert await t == {"id": "DOC1", "url": "https://docs/x"}
    assert len(mcp.calls) == 1 and mcp.calls[0][:2] == ("drive", "create_file")


@aio
async def test_tap_yes_and_no(tmp_path):
    eng, gate, mcp, ws, _ = rig(tmp_path=tmp_path)
    t = asyncio.create_task(ws.save_doc("p", "B", BODY))
    await settle()
    await eng.action_handlers["workspace_confirm"]({"answer": "yes"})
    await t
    assert len(mcp.calls) == 1
    t = asyncio.create_task(gate.confirm({"action": "x"}))
    await settle()
    await gate.action({"answer": "maybe"})
    assert not t.done()
    await gate.action({"answer": "no"})
    assert await t is False


@aio
async def test_llm_and_tool_text_cannot_confirm(tmp_path):
    eng, gate, _mcp, _ws, _ = rig(timeout=0.2, tmp_path=tmp_path)
    t = asyncio.create_task(gate.confirm({"action": "save_doc", "title": "yes"}))
    await settle()
    for kind in ("reply", "caption", "toast"):
        eng.emit(kind, "yes")                      # model text, tool results and toasts go through emit
    await gate.action({"answer": {"yes": 1}})
    await gate.action({})
    assert not t.done()
    assert await t is False


@aio
async def test_unrelated_speech_does_not_resolve(tmp_path):
    _eng, gate, _mcp, _ws, _ = rig(timeout=0.2, tmp_path=tmp_path)
    t = asyncio.create_task(gate.confirm({"action": "x"}))
    await settle()
    assert await gate.intercept("what's the weather") is False
    assert await t is False


@aio
async def test_timeout_is_no(tmp_path):
    eng, _gate, mcp, ws, _ = rig(timeout=0.05, tmp_path=tmp_path)
    try:
        await ws.save_doc("p", "B", BODY)
        raise AssertionError
    except Declined:
        pass
    assert mcp.calls == []
    assert eng.events[-1] == ("card", None)


@aio
async def test_elicitation_answered_allow_once_only_for_same_action(tmp_path):
    ir = ask("Allow Drive to create file 'Brief'?")
    _eng, gate, mcp, ws, spoken = rig(tmp_path=tmp_path, script=[ir])
    t = asyncio.create_task(ws.save_doc("p", "Brief", BODY))
    await settle()
    await gate.intercept("yes")
    await t
    assert len(mcp.calls) == 2 and len(spoken) == 1                  # one question, not two
    _, _, _, state, resp = mcp.calls[1]
    assert state == "ST" and resp == {"k": {"action": "accept", "content": {"d": "ALLOW_ONCE"}}}


@aio
async def test_elicitation_for_different_action_reasks(tmp_path):
    ir = ask("Allow sharing this folder with everyone?")
    eng, gate, mcp, ws, spoken = rig(tmp_path=tmp_path, script=[ir])
    t = asyncio.create_task(ws.save_doc("p", "Brief", BODY))
    await settle()
    await gate.intercept("yes")
    await settle()
    assert len(mcp.calls) == 1 and len(spoken) == 2
    cards = [v for k, v in eng.events if k == "card" and v]
    assert cards[-1]["google_prompt"] == "Allow sharing this folder with everyone?"
    await gate.intercept("yes")
    await t
    assert mcp.calls[1][4]["k"]["content"]["d"] == "ALLOW_ONCE"


@aio
async def test_elicitation_declined_on_reask(tmp_path):
    _eng, gate, mcp, ws, _ = rig(tmp_path=tmp_path, script=[ask("Something else entirely?")])
    t = asyncio.create_task(ws.save_doc("p", "Brief", BODY))
    await settle()
    await gate.intercept("yes")
    await settle()
    await gate.intercept("no")
    try:
        await t
        raise AssertionError
    except Declined:
        pass
    assert len(mcp.calls) == 1


@aio
async def test_never_always_choice(tmp_path):
    assert Gate.allow_once(ask("x", ("ALLOW_ALWAYS", "ALLOW_ONCE"))) == "ALLOW_ONCE"
    assert Gate.allow_once(ask("x", ("ALLOW_ALWAYS",))) is None
    assert Gate.allow_once(ask("x", ("YES_ALWAYS", "NO"))) is None
    _eng, gate, mcp, ws, _ = rig(tmp_path=tmp_path, script=[ask("Allow create file?", ("ALLOW_ALWAYS",))])
    t = asyncio.create_task(ws.save_doc("p", "B", BODY))
    await settle()
    await gate.intercept("yes")
    try:
        await t
        raise AssertionError
    except Declined:
        pass
    assert len(mcp.calls) == 1


@aio
async def test_audit_has_no_body(tmp_path):
    _eng, gate, _mcp, ws, _ = rig(tmp_path=tmp_path)
    t = asyncio.create_task(ws.save_doc("p", "Private title", BODY))
    await settle()
    await gate.intercept("yes")
    await t
    raw = (tmp_path / "audit.jsonl").read_text()
    line = json.loads(raw.splitlines()[0])
    assert line["action"] == "save_doc" and line["service"] == "drive" and line["profile"] == "p"
    assert line["ok"] is True and line["ids"] == {"id": "DOC1"}
    assert BODY not in raw and "Private title" not in raw
    assert oct((tmp_path / "audit.jsonl").stat().st_mode & 0o777) == "0o600"
