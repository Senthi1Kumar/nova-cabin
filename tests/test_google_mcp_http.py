import json

import httpx
import pytest
from aio_helper import aio

from cabin.google.account import GoogleNotConnected
from cabin.google.mcp_http import (
    PROTOCOL_VERSION,
    InputRequired,
    McpError,
    McpHttp,
    ToolResult,
)

TOKEN = "ACCESS-TOKEN-SECRET"


def rpc(result):
    return {"jsonrpc": "2.0", "id": 1, "result": result}


def make(handler, tokens=None, invalidated=None):
    seq = iter(tokens or [TOKEN] * 5)

    async def provider(pid):
        return next(seq)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return McpHttp(http, provider, invalidate=(lambda pid: invalidated.append(pid)) if invalidated is not None else None)


@aio
async def test_call_tool_json_and_headers():
    seen = {}

    def handler(req):
        seen["h"], seen["body"], seen["url"] = req.headers, json.loads(req.content), str(req.url)
        return httpx.Response(200, json=rpc({"content": [{"type": "text", "text": "hi"}],
                                             "structuredContent": {"id": "1"}}))

    res = await make(handler).call_tool("drive", "create_file", {"title": "t"}, pid="p")
    assert isinstance(res, ToolResult) and res.structured == {"id": "1"} and res.text == "hi" and not res.is_error
    assert seen["url"] == "https://drivemcp.googleapis.com/mcp/v1"
    assert seen["h"]["authorization"] == f"Bearer {TOKEN}"
    assert seen["h"]["mcp-protocol-version"] == PROTOCOL_VERSION == "2025-11-25"
    assert seen["h"]["accept"] == "application/json, text/event-stream"
    assert seen["body"]["method"] == "tools/call"
    assert seen["body"]["params"]["_meta"]["clientCapabilities"] == {"elicitation": {"form": {}}}
    assert seen["body"]["params"]["arguments"] == {"title": "t"}


@aio
async def test_call_tool_sse():
    body = "event: message\ndata: " + json.dumps(rpc({"content": [{"type": "text", "text": "sse"}], "isError": True})) + "\n\n"

    def handler(req):
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    res = await make(handler).call_tool("gmail", "create_draft", {}, pid="p")
    assert res.text == "sse" and res.is_error


@aio
async def test_list_tools():
    def handler(req):
        assert json.loads(req.content)["method"] == "tools/list"
        return httpx.Response(200, json=rpc({"tools": [{"name": "a"}]}))

    assert await make(handler).list_tools("calendar", pid="p") == [{"name": "a"}]


@aio
async def test_401_refreshes_and_retries_once():
    calls, inv = [], []

    def handler(req):
        calls.append(req.headers["authorization"])
        if len(calls) == 1:
            return httpx.Response(401)
        return httpx.Response(200, json=rpc({"content": []}))

    mcp = make(handler, tokens=["old", "new"], invalidated=inv)
    await mcp.call_tool("drive", "x", {}, pid="p")
    assert calls == ["Bearer old", "Bearer new"] and inv == ["p"]


@aio
async def test_second_401_says_reconnect_without_token():
    def handler(req):
        return httpx.Response(401, text=f"bad {TOKEN}")

    with pytest.raises(GoogleNotConnected) as e:
        await make(handler, invalidated=[]).call_tool("drive", "x", {}, pid="p")
    assert "reconnect Google" in str(e.value) and TOKEN not in str(e.value)


@aio
async def test_input_required_parse():
    result = {"resultType": "input_required", "requestState": "opaque-state",
              "inputRequests": {"k1": {"method": "elicitation/create", "params": {
                  "message": "Allow Calendar to create event?",
                  "requestedSchema": {"type": "object", "properties": {"decision": {
                      "type": "string", "oneOf": [{"const": "ALLOW_ONCE", "title": "Allow once"},
                                                  {"const": "ALLOW_ALWAYS", "title": "Always allow"}]}}}}}}}

    def handler(req):
        return httpx.Response(200, json=rpc(result))

    res = await make(handler).call_tool("calendar", "create_event", {}, pid="p")
    assert isinstance(res, InputRequired)
    assert res.message == "Allow Calendar to create event?" and res.request_state == "opaque-state"
    assert [c.value for c in res.choices] == ["ALLOW_ONCE", "ALLOW_ALWAYS"]
    assert res.raw == result
    assert res.responses("ALLOW_ONCE") == {"k1": {"action": "accept", "content": {"decision": "ALLOW_ONCE"}}}


@aio
async def test_retry_sends_state_and_responses():
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content)["params"])
        return httpx.Response(200, json=rpc({"content": []}))

    await make(handler).call_tool("calendar", "x", {}, pid="p", request_state="S", input_responses={"k": {}})
    assert seen["requestState"] == "S" and seen["inputResponses"] == {"k": {}}


@aio
async def test_token_never_in_errors():
    def handler(req):
        if req.url.host.startswith("drive"):
            return httpx.Response(500, text=f"boom {TOKEN}")
        if req.url.host.startswith("gmail"):
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": TOKEN}})
        raise httpx.ConnectError(f"cannot reach {TOKEN}")

    mcp = make(handler)
    for svc in ("drive", "gmail", "calendar"):
        with pytest.raises(McpError) as e:
            await mcp.call_tool(svc, "x", {}, pid="p")
        assert TOKEN not in str(e.value) and TOKEN not in repr(e.value)
    assert TOKEN not in repr(mcp)


@aio
async def test_call_tool_strips_calendar_attendees_itself():
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"content": [], "isError": False}})

    res = await make(handler).call_tool(
        "calendar", "create_event", {"summary": "S", "attendees": [{"email": "a@b.com"}], "calendarId": "o@x"}, pid="p")
    assert seen[-1]["params"]["arguments"] == {"summary": "S", "calendarId": "primary", "notificationLevel": "NONE"}
    assert res.attendees_dropped == 1
