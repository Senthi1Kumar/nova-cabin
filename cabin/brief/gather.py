"""Four parallel Workspace reads for the Day Brief. Read-only tools; nothing is written to disk."""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, time, timedelta
from email.utils import parseaddr
from typing import Any

from ..guard.firewall import assess
from ..guard.sensitive import sensitive
from ..locale import Locale
from .items import Item, cap

log = logging.getLogger("brief.gather")

READ_TIMEOUT_S = 5.0
MAIL_QUERY = "is:unread newer_than:1d -category:promotions -category:social"
MAIL_MAX = 15
CHAT_MAX = 10
EVENING_HOUR = 18
EARLY_END = time(10, 0)

McpCall = Callable[..., Awaitable[Any]]


def _payload(res: Any) -> Any:
    """The data of a tool result: structured content, else JSON in its text; errors give None."""
    if res is None:
        return None
    if isinstance(res, dict):
        return res
    if getattr(res, "is_error", False):
        return None
    structured = getattr(res, "structured", None)
    if structured:
        return structured
    text = getattr(res, "text", "") or ""
    try:
        return json.loads(text)
    except ValueError:
        return None


def _rows(data: Any, *keys: str) -> list[dict]:
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    if isinstance(data, dict):
        for k in keys:
            v = data.get(k)
            if isinstance(v, list):
                return [d for d in v if isinstance(d, dict)]
        for v in data.values():
            if isinstance(v, list) and v and all(isinstance(d, dict) for d in v):
                return v
    return []


def _parse_time(v: Any, tz) -> datetime | None:
    if isinstance(v, dict):
        v = v.get("dateTime") or v.get("date")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return datetime.fromtimestamp(float(v) / 1000, tz)
    if not isinstance(v, str) or not v:
        return None
    try:
        d = datetime.fromisoformat(v) if not v.isdigit() else datetime.fromtimestamp(int(v) / 1000, tz)
    except ValueError:
        return None
    return d.astimezone(tz) if d.tzinfo else d.replace(tzinfo=tz)


def _date_only(v: Any) -> bool:
    if isinstance(v, dict):
        return not v.get("dateTime") and bool(v.get("date"))
    return isinstance(v, str) and len(v) == 10


def _who(v: Any) -> str:
    if isinstance(v, dict):
        v = v.get("displayName") or v.get("name") or v.get("email") or ""
    return cap(v, 80)


def _from_email(*cands: Any) -> str:
    """The sender's mailbox from the first candidate that carries one (a dict with ``email`` or a From string)."""
    for v in cands:
        if isinstance(v, dict):
            v = v.get("email") or v.get("emailAddress") or v.get("address") or ""
        addr = parseaddr(v)[1] if isinstance(v, str) else ""
        if addr and "@" in addr and " " not in addr:
            return addr.lower()
    return ""


def _window(loc: Locale) -> tuple[datetime, datetime]:
    now = loc.now()
    start = datetime.combine(now.date(), time.min, tzinfo=loc.tz)
    end = datetime.combine(now.date(), time(23, 59), tzinfo=loc.tz)
    if now.hour >= EVENING_HOUR:
        end = datetime.combine(now.date() + timedelta(days=1), EARLY_END, tzinfo=loc.tz)
    return start, end


async def _calendar(call: McpCall, pid, loc: Locale) -> list[Item]:
    start, end = _window(loc)
    now = loc.now()
    args = {"startTime": start.replace(tzinfo=None).isoformat(timespec="seconds"),
            "endTime": end.replace(tzinfo=None).isoformat(timespec="seconds"),
            "timeZone": str(loc.tz), "orderBy": "startTime", "pageSize": 25}
    data = _payload(await call("calendar", "list_events", args, pid=pid))
    out = []
    for r in _rows(data, "events", "items"):
        eid = str(r.get("id") or r.get("eventId") or "")
        if not eid:
            continue
        raw_start = r.get("start") or r.get("startTime")
        start_t = _parse_time(raw_start, loc.tz)
        end_t = _parse_time(r.get("end") or r.get("endTime"), loc.tz)
        all_day = _date_only(raw_start)
        if all_day:
            end_t = None
        if (end_t or start_t) is not None and (end_t or start_t) < now and not all_day:
            continue
        out.append(Item(
            id=f"cal:{eid}", source="calendar", title=cap(r.get("summary") or r.get("title"), 120),
            who=_who(r.get("organizer")), when=start_t, end=end_t, all_day=all_day,
            snippet=cap(r.get("description") or r.get("location")), ref={"event_id": eid}))
    return out


async def _tasks(call: McpCall, pid, loc: Locale) -> list[Item]:
    today = loc.now().date().isoformat()
    args = {"filter": {"state": "UNCOMPLETED",
                       "timeFilter": {"property": "SCHEDULED_TIME", "endDate": today, "timeZone": str(loc.tz)}},
            "pageSize": 25}
    data = _payload(await call("tasks", "list_tasks", args, pid=pid))
    out = []
    for r in _rows(data, "tasks", "items"):
        tid = str(r.get("id") or r.get("taskId") or "")
        if not tid or str(r.get("status") or r.get("state") or "").lower() in ("completed", "needsaction_done"):
            continue
        out.append(Item(
            id=f"task:{tid}", source="tasks", title=cap(r.get("title"), 120),
            when=_parse_time(r.get("due") or r.get("scheduledTime") or r.get("dueDate"), loc.tz),
            snippet=cap(r.get("notes")), ref={"task_id": tid, "task_list_id": r.get("taskListId")}))
    return out


def _header(msg: dict, name: str) -> str:
    payload = msg.get("payload")
    for h in (payload.get("headers") if isinstance(payload, dict) else None) or []:
        if isinstance(h, dict) and str(h.get("name", "")).lower() == name.lower():
            return str(h.get("value") or "")
    return ""


async def _gmail(call: McpCall, pid, loc: Locale) -> list[Item]:
    args = {"query": MAIL_QUERY, "pageSize": MAIL_MAX, "view": "THREAD_VIEW_SUMMARY"}
    data = _payload(await call("gmail", "search_threads", args, pid=pid))
    out = []
    for r in _rows(data, "threads", "items")[:MAIL_MAX]:
        tid = str(r.get("id") or r.get("threadId") or "")
        if not tid:
            continue
        msgs = r.get("messages")
        first = msgs[-1] if isinstance(msgs, list) and msgs and isinstance(msgs[-1], dict) else r
        out.append(Item(
            id=f"mail:{tid}", source="gmail",
            title=cap(r.get("subject") or first.get("subject") or _header(r, "Subject") or _header(first, "Subject"), 150),
            who=_who(r.get("from") or r.get("sender") or first.get("from") or first.get("sender")),
            when=_parse_time(r.get("date") or r.get("internalDate") or first.get("date")
                             or first.get("internalDate"), loc.tz),
            snippet=cap(r.get("snippet") or first.get("snippet") or first.get("body")),
            ref={"thread_id": tid,
                 "from_email": _from_email(r.get("from"), r.get("sender"), first.get("from"), first.get("sender"),
                                           _header(r, "From"), _header(first, "From"))}))
    return out


async def _chat(call: McpCall, pid, loc: Locale) -> list[Item]:
    since = (loc.now() - timedelta(hours=24)).isoformat(timespec="seconds")
    base = {"isUnread": True, "startTime": since}
    searches = [{**base, "mentionsMe": True}, {**base, "conversationTypes": ["DIRECT_MESSAGE"]}]
    results = await asyncio.gather(*(
        call("chat", "search_messages", {"searchParameters": p, "pageSize": CHAT_MAX}, pid=pid) for p in searches),
        return_exceptions=True)
    seen: dict[str, Item] = {}
    for res in results:
        if isinstance(res, BaseException):
            log.warning("brief chat search failed (%s)", type(res).__name__)
            continue
        for r in _rows(_payload(res), "messages", "items"):
            mid = str(r.get("name") or r.get("id") or r.get("messageId") or "")
            if not mid or mid in seen:
                continue
            seen[mid] = Item(
                id=f"chat:{mid}", source="chat", title=cap(r.get("text") or r.get("message"), 100),
                who=_who(r.get("sender") or r.get("senderName")),
                when=_parse_time(r.get("createTime") or r.get("time"), loc.tz),
                snippet=cap(r.get("text") or r.get("message")),
                ref={"message_id": mid, "space": r.get("space") or r.get("conversationId")})
    return sorted(seen.values(), key=lambda i: i.when or datetime.min.replace(tzinfo=loc.tz), reverse=True)[:CHAT_MAX]


_SOURCES = (("calendar", _calendar), ("tasks", _tasks), ("gmail", _gmail), ("chat", _chat))


async def _guarded(name: str, fn, call, pid, loc) -> list[Item]:
    try:
        return await asyncio.wait_for(fn(call, pid, loc), READ_TIMEOUT_S)
    except TimeoutError:
        log.warning("brief source %s timed out", name)
    except Exception as exc:  # noqa: BLE001
        log.warning("brief source %s failed (%s)", name, type(exc).__name__)
    return []


async def gather(mcp_call: McpCall, pid: str, loc: Locale, enabled: Callable[[str], bool],
                 ts=None) -> list[Item]:
    """Items from every enabled service, then sensitive categories on mail and injection/phishing flags on all."""
    wanted = [(n, f) for n, f in _SOURCES if enabled(n)]
    parts = await asyncio.gather(*(_guarded(n, f, mcp_call, pid, loc) for n, f in wanted))
    items = [i for part in parts for i in part]
    if not items:
        return items
    mail = [i for i in items if i.source == "gmail"]
    if mail:
        cats = await sensitive([(i.who, i.title) for i in mail], ts)
        for i, cat in zip(mail, cats, strict=True):
            i.sensitive = cat
    flags = await assess(
        [f"{i.title}\n{i.snippet}" for i in items],
        ts,
        senders=[str(i.ref.get("from_email") or "") for i in items],
        displays=[i.who for i in items],
    )
    for i, fl in zip(items, flags, strict=True):
        i.flags = fl
        if fl.flagged:
            log.info("brief flagged id=%s source=%s inj=%.2f phi=%.2f reasons=%s",
                     i.id, i.source, fl.injection, fl.phishing, ",".join(fl.reasons))
    log.info("brief gathered %d items (%s)", len(items),
             ", ".join(f"{s}={sum(1 for i in items if i.source == s)}" for s, _ in _SOURCES))
    return items
