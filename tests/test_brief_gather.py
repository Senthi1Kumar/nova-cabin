import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from aio_helper import aio

from cabin.brief import gather as G
from cabin.brief.gather import gather
from cabin.locale import Locale

LOC = Locale(tz=ZoneInfo("Europe/Berlin"), imperial=False, currency="EUR")


@pytest.fixture(autouse=True)
def _fixed_now(monkeypatch):
    monkeypatch.setattr(Locale, "now", lambda self: datetime(2026, 3, 2, 8, 0, tzinfo=self.tz))


def _fake(calls, hang=()):
    async def call(service, tool, args, *, pid=None):
        calls.append((service, tool, args, pid))
        if service in hang:
            await asyncio.sleep(60)
        if tool == "list_events":
            return {"events": [{"id": "e1", "summary": "Board sync", "start": {"dateTime": "2026-03-02T10:00:00+01:00"}}]}
        if tool == "list_tasks":
            return {"tasks": [{"id": "t1", "title": "File the form", "due": "2026-03-02T00:00:00Z"}]}
        if tool == "search_threads":
            return {"threads": [{"id": "th1", "subject": "Deck", "from": "Priya <p@example.com>", "snippet": "x" * 900}]}
        return {"messages": [{"name": "spaces/a/messages/1", "text": "hello", "sender": "Tom"}]}
    return call


@aio
async def test_gather_skips_disabled_services():
    calls = []
    items = await gather(_fake(calls), "p1", LOC, lambda s: s in ("calendar", "gmail"))
    assert {c[0] for c in calls} == {"calendar", "gmail"}
    assert {i.source for i in items} == {"calendar", "gmail"}
    cal = next(c for c in calls if c[1] == "list_events")
    assert cal[2]["timeZone"] == "Europe/Berlin" and cal[2]["startTime"].endswith("00:00:00")
    mail = next(c for c in calls if c[1] == "search_threads")
    assert mail[2]["query"].startswith("is:unread newer_than:1d") and mail[2]["pageSize"] == 15
    assert mail[2]["view"] == "THREAD_VIEW_SUMMARY"
    assert all(i.flags is not None for i in items)
    assert all(len(i.snippet) <= 300 for i in items)
    assert next(i for i in items if i.source == "calendar").ref == {"event_id": "e1"}


@aio
async def test_gather_timeout_one_source_others_return(monkeypatch):
    monkeypatch.setattr(G, "READ_TIMEOUT_S", 0.05)
    calls = []
    items = await gather(_fake(calls, hang=("gmail",)), "p1", LOC, lambda s: True)
    assert {i.source for i in items} == {"calendar", "tasks", "chat"}


@aio
async def test_gather_tool_error_is_skipped():
    async def call(service, tool, args, *, pid=None):
        if service == "tasks":
            raise RuntimeError("boom")
        return {"events": []}
    assert await gather(call, "p1", LOC, lambda s: True) == []


def _cal(events):
    async def call(service, tool, args, *, pid=None):
        if tool == "list_events":
            return {"events": events}
        return {}
    return call


@aio
async def test_gather_drops_ended_events_keeps_running_and_all_day(monkeypatch):
    now = datetime(2026, 3, 2, 14, 0, tzinfo=LOC.tz)
    monkeypatch.setattr(Locale, "now", lambda self: now)
    ev = [
        {"id": "past", "summary": "Morning", "start": {"dateTime": "2026-03-02T09:00:00+01:00"}, "end": {"dateTime": "2026-03-02T10:00:00+01:00"}},
        {"id": "run", "summary": "Workshop", "start": {"dateTime": "2026-03-02T13:00:00+01:00"}, "end": {"dateTime": "2026-03-02T15:00:00+01:00"}},
        {"id": "next", "summary": "Demo", "start": {"dateTime": "2026-03-02T16:00:00+01:00"}},
        {"id": "all", "summary": "Holiday", "start": {"date": "2026-03-02"}},
    ]
    items = await gather(_cal(ev), "p", LOC, lambda s: s == "calendar")
    by = {i.id: i for i in items}
    assert set(by) == {"cal:run", "cal:next", "cal:all"}
    assert by["cal:all"].all_day and by["cal:run"].end is not None


@aio
async def test_gather_malformed_payload_returns_empty_others_survive():
    async def call(service, tool, args, *, pid=None):
        if service == "calendar":
            return {"events": "not a list"}
        if service == "tasks":
            return None
        return {"threads": [{"id": "x", "snippet": "hi"}]}
    items = await gather(call, "p", LOC, lambda s: s in ("calendar", "tasks", "gmail"))
    assert [i.source for i in items] == ["gmail"]


@aio
async def test_gather_one_chat_search_failing_keeps_the_other():
    async def call(service, tool, args, *, pid=None):
        if args["searchParameters"].get("mentionsMe"):
            raise RuntimeError("x")
        return {"messages": [{"name": "m1", "text": "dm"}]}
    items = await gather(call, "p", LOC, lambda s: s == "chat")
    assert [i.id for i in items] == ["chat:m1"]


@aio
async def test_gather_gmail_internal_date_and_header_subject():
    async def call(service, tool, args, *, pid=None):
        return {"threads": [{"id": "t", "internalDate": "1772442000000",
                             "payload": {"headers": [{"name": "Subject", "value": "Hello deck"}]}}]}
    (it,) = await gather(call, "p", LOC, lambda s: s == "gmail")
    assert it.title == "Hello deck" and it.when is not None and it.when.year == 2026


@aio
async def test_gather_gmail_sender_mailbox_from_header_and_dict():
    async def call(service, tool, args, pid=None):
        return {"threads": [
            {"id": "a", "subject": "x", "from": "Priya N <Priya.N@Example.com>"},
            {"id": "b", "subject": "y", "from": {"displayName": "Omar", "email": "omar@example.com"}},
            {"id": "c", "subject": "z", "from": "Just A Name"}]}
    items = await gather(call, "p", LOC, lambda s: s == "gmail")
    assert [i.ref["from_email"] for i in items] == ["priya.n@example.com", "omar@example.com", ""]
