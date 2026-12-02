import asyncio
import json
from pathlib import Path

from aio_helper import aio
from lc_fakes import ScriptedChatModel
from test_google_gate import Eng, FakeMcp, settle

from cabin.google.gate import Gate
from cabin.google.mcp_http import ToolResult
from cabin.google.toolkit import (
    DESTRUCTIVE,
    NEVER,
    OUTWARD,
    READ,
    GoogleToolkit,
    classify,
)

TOOLS = json.loads((Path(__file__).parent / "fixtures" / "gws_tools.json").read_text())

EXPECTED = {
    READ: {"download_file_content", "get_file_metadata", "get_file_permissions", "list_recent_files",
           "read_file_content", "search_files", "read_doc", "list_drafts", "get_draft", "get_thread", "get_message",
           "search_threads", "list_labels", "list_events", "get_event", "list_calendars", "suggest_time",
           "search_events"},
    OUTWARD: {"copy_file", "create_file", "upload_file_revision", "update_doc", "create_draft", "label_thread",
              "unlabel_thread", "apply_sensitive_thread_label", "label_message", "update_message_labels",
              "unlabel_message", "apply_sensitive_message_label", "create_label", "create_event", "update_event"},
    DESTRUCTIVE: {"trash_thread", "untrash_thread", "mark_thread_spam", "unmark_thread_spam", "trash_message",
                  "untrash_message", "mark_message_spam", "unmark_message_spam", "delete_event"},
    NEVER: {"respond_to_event"},
}


class Listing(FakeMcp):
    async def list_tools(self, service, *, pid=None):
        return TOOLS[service]["tools"] if service in TOOLS else []


def kit(tmp_path, timeout=1.0, extra=None, script=None):
    eng = Eng()

    async def say(t):
        pass

    gate = Gate(eng, say=say, timeout=timeout, audit_path=tmp_path / "a.jsonl")
    mcp = Listing(script)
    if extra:
        orig = mcp.list_tools

        async def lt(service, *, pid=None):
            return [*await orig(service), *extra.get(service, [])]
        mcp.list_tools = lt
    return GoogleToolkit(mcp, gate), gate, mcp


def test_policy_classifies_every_live_tool():
    names = {t["name"] for s in TOOLS.values() for t in s["tools"]}
    classed = {k: set() for k in EXPECTED}
    for n in names:
        c = classify(n)
        assert c is not None, f"{n} is not classified"
        classed[c].add(n)
    assert classed == EXPECTED


def test_policy_known_extras():
    assert classify("create_task") == OUTWARD and classify("complete_task") == OUTWARD
    assert classify("send_message") == NEVER and classify("list_tasks") == READ
    assert classify("undelete_task") == DESTRUCTIVE and classify("delete_task") == DESTRUCTIVE
    assert classify("uncomplete_task") is None and classify("brand_new_tool") is None


@aio
async def test_destructive_tools_absent_and_names_prefixed(tmp_path):
    k, _, _ = kit(tmp_path)
    tools = await k.tools("p", ["drive", "docs", "gmail", "calendar"])
    names = {t.name for t in tools}
    assert "calendar_create_event" in names and "drive_create_file" in names and "docs_read_doc" in names
    assert not {n for n in names if "trash" in n or "delete" in n or "spam" in n}
    assert len(names) == len(EXPECTED[READ]) + len(EXPECTED[OUTWARD])


@aio
async def test_unknown_tool_not_exposed(tmp_path):
    extra = {"drive": [{"name": "frobnicate_file", "description": "x", "inputSchema": {"type": "object"}}]}
    k, _, _ = kit(tmp_path, extra=extra)
    assert "drive_frobnicate_file" not in {t.name for t in await k.tools("p", ["drive"])}


@aio
async def test_outward_tool_blocks_without_yes(tmp_path):
    k, _gate, mcp = kit(tmp_path, timeout=0.1)
    tool = next(t for t in await k.tools("p", ["calendar"]) if t.name == "calendar_create_event")
    out = await tool.ainvoke({"summary": "S", "startTime": "2026-11-27T10:00:00", "endTime": "2026-11-27T11:00:00"})
    assert "nothing was done" in out and mcp.calls == []


@aio
async def test_outward_tool_runs_after_yes_and_read_needs_none(tmp_path):
    k, gate, mcp = kit(tmp_path, script=[ToolResult(None, "listed"), ToolResult({"id": "E"}, "created")])
    tools = {t.name: t for t in await k.tools("p", ["calendar"])}
    assert await tools["calendar_list_events"].ainvoke({}) == "listed"
    t = asyncio.create_task(tools["calendar_create_event"].ainvoke(
        {"summary": "S", "startTime": "2026-11-27T10:00:00", "endTime": "2026-11-27T11:00:00"}))
    await settle()
    assert len(mcp.calls) == 1
    await gate.intercept("yes")
    assert await t == "created"
    assert [c[1] for c in mcp.calls] == ["list_events", "create_event"]


@aio
async def test_calendar_write_tools_send_only_confirmed_attendees(tmp_path):
    k, gate, mcp = kit(tmp_path, script=[ToolResult({"id": "E"}, "created")])
    tools = {t.name: t for t in await k.tools("p", ["calendar"])}
    for n in ("calendar_create_event", "calendar_update_event"):
        assert "confirmed out loud" in tools[n].description
    mcp.contacts.table = {"Priya": ["priya@x.com"]}
    t = asyncio.create_task(tools["calendar_create_event"].ainvoke(
        {"summary": "S", "startTime": "2026-11-27T10:00:00", "endTime": "2026-11-27T11:00:00",
         "attendees": [{"displayName": "Priya"}], "attendeeEmails": ["priya@x.com"], "notificationLevel": "NONE"}))
    await settle()
    await gate.intercept("yes")
    assert await t == "created"
    sent = mcp.calls[0][2]
    assert sent["attendees"] == [{"email": "priya@x.com", "displayName": "Priya"}] and "attendeeEmails" not in sent
    assert sent["notificationLevel"] == "ALL"


@aio
async def test_calendar_write_tool_unknown_name_is_refused_in_words(tmp_path):
    k, _gate, mcp = kit(tmp_path)
    tool = next(t for t in await k.tools("p", ["calendar"]) if t.name == "calendar_create_event")
    out = await tool.ainvoke({"summary": "S", "startTime": "2026-11-27T10:00:00", "endTime": "2026-11-27T11:00:00",
                              "attendees": [{"displayName": "Priya"}]})
    assert "couldn't find Priya's email" in out and mcp.calls == []


@aio
async def test_calendar_write_tool_without_attendees_still_private(tmp_path):
    k, gate, mcp = kit(tmp_path)
    tool = next(t for t in await k.tools("p", ["calendar"]) if t.name == "calendar_update_event")
    t = asyncio.create_task(tool.ainvoke({"eventId": "E", "summary": "S"}))
    await settle()
    await gate.intercept("yes")
    assert "no invites" not in await t
    assert mcp.calls[0][2] == {"eventId": "E", "summary": "S", "calendarId": "primary", "notificationLevel": "NONE"}


@aio
async def test_tools_bind_to_create_agent(tmp_path):
    from langchain.agents import create_agent
    from langchain_core.messages import AIMessage, HumanMessage

    k, _gate, mcp = kit(tmp_path, script=[ToolResult(None, "3 events")])
    tools = await k.tools("p", ["calendar"])
    spec = tools[0].tool_call_schema
    assert spec is not None
    from langchain_core.utils.function_calling import convert_to_openai_tool
    for t in tools:
        assert convert_to_openai_tool(t)["function"]["name"] == t.name
    model = ScriptedChatModel([
        AIMessage("", tool_calls=[{"name": "calendar_list_events", "args": {}, "id": "c1"}]),
        AIMessage("You have 3 events.")])
    agent = create_agent(model, tools=tools)
    out = await agent.ainvoke({"messages": [HumanMessage("what's on?")]})
    assert out["messages"][-1].content == "You have 3 events."
    assert [c[1] for c in mcp.calls] == ["list_events"]


NEVER_EXTRA = {
    "chat": [{"name": "send_message", "description": "post", "inputSchema": {"type": "object"}}],
    "gmail": [{"name": n, "description": "send", "inputSchema": {"type": "object"}}
              for n in ("send_email", "send_draft", "send_gmail_message")],
}


def test_never_names_classified():
    for n in ("send_message", "respond_to_event", "send_email", "send_draft", "send_gmail_message"):
        assert classify(n) == NEVER


@aio
async def test_never_tools_not_offered_and_reads_remain(tmp_path):
    k, _, _ = kit(tmp_path, extra=NEVER_EXTRA)
    names = {t.name for t in await k.tools("p", ["calendar", "gmail", "chat"])}
    assert not {n for n in names if "send_" in n or "respond_to" in n}
    assert "calendar_list_events" in names and "gmail_search_threads" in names and "calendar_create_event" in names


@aio
async def test_never_tool_direct_call_refused_before_mcp(tmp_path):
    k, _, mcp = kit(tmp_path)
    for service, name in (("chat", "send_message"), ("calendar", "respond_to_event"), ("gmail", "send_email")):
        tool = k._build("p", service, name, OUTWARD, {"name": name, "inputSchema": {"type": "object"}})
        out = await tool.ainvoke({})
        assert "blocked" in out
    assert mcp.calls == []
