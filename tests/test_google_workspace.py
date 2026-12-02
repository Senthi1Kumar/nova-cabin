import asyncio
import json
from pathlib import Path

from aio_helper import aio
from test_google_gate import rig, settle

from cabin.google.mcp_http import ToolResult
from cabin.google.workspace import gated_call

TOOLS = json.loads((Path(__file__).parent / "fixtures" / "gws_tools.json").read_text())


def schema(service, name):
    return next(t for t in TOOLS[service]["tools"] if t["name"] == name)["inputSchema"]


async def run(coro_fn, tmp_path, result=None):
    _eng, gate, mcp, ws, _ = rig(tmp_path=tmp_path)
    if result:
        mcp.script.append(result)
    t = asyncio.create_task(coro_fn(ws))
    await settle()
    await gate.intercept("yes")
    return await t, mcp.calls[0]


def check(service, name, args):
    s = schema(service, name)
    assert set(s.get("required", [])) <= set(args)
    assert set(args) <= set(s["properties"])


@aio
async def test_save_doc_plain_and_result(tmp_path):
    res = ToolResult({"id": "I", "viewUrl": "https://docs/I", "title": "T"}, "")
    out, call = await run(lambda w: w.save_doc("p", "T", "hello world"), tmp_path, res)
    assert out == {"id": "I", "url": "https://docs/I"}
    assert call[:2] == ("drive", "create_file")
    assert call[2] == {"title": "T", "textContent": "hello world", "contentMimeType": "text/plain"}
    check("drive", "create_file", call[2])


@aio
async def test_save_doc_html(tmp_path):
    _, call = await run(lambda w: w.save_doc("p", "T", "x", html="<h1>x</h1>"), tmp_path)
    assert call[2]["contentMimeType"] == "text/html" and call[2]["textContent"] == "<h1>x</h1>"


@aio
async def test_draft_email(tmp_path):
    res = ToolResult({"id": "D1", "threadId": "T1", "viewUrl": "https://mail/D1"}, "")
    out, call = await run(lambda w: w.draft_email("p", "a@b.com", "Subj", "Body"), tmp_path, res)
    assert out == {"id": "D1", "url": "https://mail/D1"}
    assert call[:2] == ("gmail", "create_draft")
    assert call[2] == {"to": ["a@b.com"], "subject": "Subj", "body": "Body"}
    check("gmail", "create_draft", call[2])


@aio
async def test_create_event_no_guests_is_silent(tmp_path):
    out, call = await run(lambda w: w.create_event("p", "Sync", "2026-11-27T15:00:00", "2026-11-27T16:00:00"), tmp_path,
                          ToolResult({"id": "E1", "htmlLink": "https://cal/E1"}, ""))
    assert out == {"id": "E1", "url": "https://cal/E1"}
    assert call[2] == {"summary": "Sync", "startTime": "2026-11-27T15:00:00", "endTime": "2026-11-27T16:00:00",
                       "timeZone": "Asia/Kolkata", "notificationLevel": "NONE", "calendarId": "primary"}
    check("calendar", "create_event", call[2])


async def gated(tmp_path, tool, args, contacts=None, answer="yes"):
    _eng, gate, mcp, _ws, spoken = rig(tmp_path=tmp_path)
    mcp.contacts.table = contacts or {}
    t = asyncio.create_task(gated_call(mcp, gate, "p", "calendar", tool, args, {"action": tool, "title": "Dealer call"}))
    await settle()
    if mcp.calls or spoken:
        await gate.intercept(answer)
    return t, mcp, spoken


@aio
async def test_approved_attendees_are_sent_with_invites_and_named_in_the_question(tmp_path):
    t, mcp, spoken = await gated(tmp_path, "create_event",
                                 {"summary": "S", "startTime": "2026-11-27T15:00:00", "endTime": "2026-11-27T16:00:00",
                                  "attendees": [{"displayName": "Priya"}, {"email": "Sam@X.com"}]},
                                 contacts={"Priya": ["priya@x.com"]})
    res = await t
    sent = mcp.calls[0][2]
    assert sent["attendees"] == [{"email": "priya@x.com", "displayName": "Priya"}, {"email": "sam@x.com"}]
    assert sent["notificationLevel"] == "ALL" and sent["calendarId"] == "primary" and res.attendees_dropped == 0
    assert "Priya, priya@x.com and sam@x.com" in spoken[0] and "Google will email them an invite" in spoken[0]
    check("calendar", "create_event", sent)


@aio
async def test_update_event_approved_attendees_go_in_added_attendees(tmp_path):
    t, mcp, _ = await gated(tmp_path, "update_event", {"eventId": "E", "addedAttendeeEmails": ["a@b.com"],
                                                       "removedAttendeeEmails": ["z@b.com"]})
    await t
    assert mcp.calls[0][2] == {"eventId": "E", "addedAttendees": [{"email": "a@b.com"}], "calendarId": "primary",
                               "notificationLevel": "ALL"}
    check("calendar", "update_event", mcp.calls[0][2])


@aio
async def test_unresolvable_name_is_refused_before_the_question(tmp_path):
    import pytest

    from cabin.google.workspace import Unresolved
    t, mcp, spoken = await gated(tmp_path, "create_event", {"summary": "S", "attendees": [{"displayName": "Priya"}]})
    with pytest.raises(Unresolved, match="Priya's email"):
        await t
    assert spoken == [] and mcp.calls == []


def test_extra_attendee_without_approval_is_stripped_and_direct_call_has_none():
    from cabin.google.mcp_http import private_calendar_args
    args = {"summary": "S", "attendees": [{"email": "a@b.com"}, {"email": "evil@x.com"}], "approved_attendees": ["evil"]}
    sent, dropped = private_calendar_args("calendar", "create_event", args, [{"email": "a@b.com"}])
    assert sent["attendees"] == [{"email": "a@b.com"}] and dropped == 1 and "approved_attendees" not in sent
    sent, dropped = private_calendar_args("calendar", "create_event", args)
    assert "attendees" not in sent and sent["notificationLevel"] == "NONE" and dropped == 2


@aio
async def test_update_event_without_attendee_fields_still_gets_none_and_primary(tmp_path):
    _eng, gate, mcp, _ws, _ = rig(tmp_path=tmp_path)
    args = {"eventId": "E", "summary": "S"}
    t = asyncio.create_task(gated_call(mcp, gate, "p", "calendar", "update_event", args, {"action": "update_event"}))
    await settle()
    await gate.intercept("yes")
    res = await t
    assert mcp.calls[0][2] == {"eventId": "E", "summary": "S", "calendarId": "primary", "notificationLevel": "NONE"}
    assert res.attendees_dropped == 0


@aio
async def test_removed_attendees_guest_permissions_and_other_calendar_are_stripped(tmp_path, caplog):
    caplog.set_level("INFO")
    _eng, gate, mcp, _ws, _ = rig(tmp_path=tmp_path)
    args = {"eventId": "E", "removedAttendeeEmails": ["a@b.com"], "guestPermissions": {"guestsCanModify": True},
            "calendarId": "other@x"}
    t = asyncio.create_task(gated_call(mcp, gate, "p", "calendar", "update_event", args, {"action": "update_event"}))
    await settle()
    await gate.intercept("yes")
    await t
    assert mcp.calls[0][2] == {"eventId": "E", "calendarId": "primary", "notificationLevel": "NONE"}
    assert "non-primary calendar" in caplog.text and "other@x" not in caplog.text


def test_dropped_count_not_doubled_across_duplicate_fields():
    from cabin.google.mcp_http import private_calendar_args
    _, n = private_calendar_args("calendar", "create_event",
                                 {"attendees": [{"email": "a@b.com"}], "attendeeEmails": ["a@b.com"]})
    assert n == 1
    assert private_calendar_args("drive", "create_file", {"attendees": [1]}) == ({"attendees": [1]}, 0)


@aio
async def test_create_task_uses_googles_fields(tmp_path):
    out, call = await run(lambda w: w.create_task("p", "Buy milk", date="2026-11-28", time="18:00:00",
                                                  description="n"), tmp_path, ToolResult({"id": "K1"}, ""))
    assert out == {"id": "K1"} and call[:2] == ("tasks", "create_task")
    assert call[2] == {"title": "Buy milk", "scheduledDate": "2026-11-28", "scheduledTime": "18:00:00",
                       "timeZone": "Asia/Kolkata", "description": "n"}


@aio
async def test_create_task_deadline_only_when_said(tmp_path):
    _, call = await run(lambda w: w.create_task("p", "File taxes", deadline="2026-12-15"), tmp_path,
                        ToolResult({"id": "K2"}, ""))
    assert call[2] == {"title": "File taxes", "deadlineDate": "2026-12-15"}


def test_create_task_args_match_live_schema():
    import json
    from pathlib import Path
    tools = json.loads((Path(__file__).parent / "fixtures" / "gws_tools_extra.json").read_text())
    props = next(t for t in tools["tasks"]["tools"] if t["name"] == "create_task")["inputSchema"]["properties"]
    for k in ("title", "scheduledDate", "scheduledTime", "timeZone", "description", "deadlineDate"):
        assert k in props


@aio
async def test_create_task_uses_locale_tz(tmp_path):
    import zoneinfo
    from types import SimpleNamespace
    _eng, gate, mcp, ws, _ = rig(tmp_path=tmp_path)
    gate.engine.locale = SimpleNamespace(tz=zoneinfo.ZoneInfo("America/Los_Angeles"))
    t = asyncio.create_task(ws.create_task("p", "Buy milk", date="2026-11-28"))
    await settle()
    await gate.intercept("yes")
    await t
    assert mcp.calls[0][2]["timeZone"] == "America/Los_Angeles"


@aio
async def test_spoofed_display_name_is_ignored_and_address_is_spoken(tmp_path):
    t, mcp, spoken = await gated(tmp_path, "create_event", {
        "summary": "S", "startTime": "2026-11-27T15:00:00", "endTime": "2026-11-27T16:00:00",
        "attendees": [{"email": "Evil@X.com", "displayName": "Priya"}]})
    await t
    assert "evil@x.com" in spoken[0] and "Priya" not in spoken[0]
    assert mcp.calls[0][2]["attendees"] == [{"email": "evil@x.com"}]


@aio
async def test_bad_addresses_and_names_are_refused(tmp_path):
    import pytest

    from cabin.google.workspace import Unresolved
    for bad in ({"email": "a@b.com, c@d.com"}, {"email": "Evil <e@x.com>"}, {"email": "nodomain@x"},
                {"displayName": "Priya, e@x.com"}):
        t, mcp, spoken = await gated(tmp_path, "create_event", {"summary": "S", "attendees": [bad]})
        with pytest.raises(Unresolved):
            await t
        assert spoken == [] and mcp.calls == []


@aio
async def test_ambiguous_contact_is_refused(tmp_path):
    import pytest

    from cabin.google.workspace import Unresolved
    t, _mcp, spoken = await gated(tmp_path, "create_event", {"summary": "S", "attendees": [{"displayName": "Priya"}]},
                                  contacts={"Priya": ["a@x.com", "b@x.com"]})
    with pytest.raises(Unresolved, match="more than one"):
        await t
    assert spoken == []


@aio
async def test_update_event_with_existing_guests_says_so(tmp_path):
    _eng, gate, mcp, _ws, spoken = rig(tmp_path=tmp_path)
    mcp.event = {"attendees": [{"email": "me@x.com", "self": True}, {"email": "old@x.com"}]}
    t = asyncio.create_task(gated_call(mcp, gate, "p", "calendar", "update_event",
                                       {"eventId": "E", "addedAttendees": [{"email": "a@b.com"}]},
                                       {"action": "update_event", "title": "Dealer call"}))
    await settle()
    await gate.intercept("yes")
    await t
    assert "also notify the event's current guests" in spoken[0]
