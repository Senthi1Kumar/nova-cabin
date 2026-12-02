"""One registry of Workspace tools for every agent: ``GoogleToolkit(mcp, gate).tools(pid, services)``.

Each tool Google lists becomes a LangChain ``StructuredTool`` named ``<service>_<tool>`` whose arguments follow
the tool's own ``inputSchema``. The policy table below decides, in code, what an agent may see:

* read: allowed as is.
* outward (creates or changes something): the spoken-yes gate runs inside the tool function, before Google is
  called, and Google's own confirmation question is answered through the same gate.
* destructive (trash, delete, spam, undelete): not exposed.
* never (sending mail, posting to Chat, answering invites): not exposed and refused if called by name, whatever
  the driver says. Nova reads Chat and sees invites; it does not post or reply.
* anything not in the table: not exposed until it is classified.

Tool results go back to the agent as text and are never stored. With a ``guard``, every result is fenced as
untrusted data, scanned locally, and a flagged one marks the turn tainted.
"""
from __future__ import annotations

import json
import logging
import re

from langchain_core.tools import StructuredTool

from ..guard.firewall import FLAG_AT, scan_local, wrap_untrusted
from .account import GoogleError
from .gate import Gate
from .mcp_http import (
    CALENDAR_WRITES,
    InputRequired,
    InsufficientScopeError,
    McpError,
    McpHttp,
)
from .workspace import NO_INVITES_NOTE, Declined, gated_call

log = logging.getLogger("google.toolkit")

READ, OUTWARD, DESTRUCTIVE, NEVER = "read", "outward", "destructive", "never"

# Fixed: a spoken yes never unlocks these. Names Google Workspace lists today are ``send_message`` (Chat) and
# ``respond_to_event`` (Calendar); the pattern also covers any mail send or reply a later listing adds.
_NEVER_NAMES = frozenset({"send_message", "respond_to_event", "send_email", "send_draft", "send_gmail_message"})
_NEVER = re.compile(r"^(?:send_|reply_|forward_)")

_DESTRUCTIVE = re.compile(r"^(?:trash_|untrash_|delete_|undelete_)|spam")
_OUTWARD = re.compile(r"^(?:create_|update_|upload_|label_|unlabel_|apply_)")
_OUTWARD_NAMES = {"copy_file", "complete_task"}
_READ = re.compile(r"^(?:read_|get_|list_|search_|download_)")
_READ_NAMES = {"suggest_time"}
RESULT_LIMIT = 8000


def classify(tool: str) -> str | None:
    """``read``, ``outward``, ``destructive`` or ``never``; None for a tool nobody has classified."""
    if tool in _NEVER_NAMES or _NEVER.match(tool):
        return NEVER
    if _DESTRUCTIVE.search(tool):
        return DESTRUCTIVE
    if tool in _READ_NAMES or _READ.match(tool):
        return READ
    if tool in _OUTWARD_NAMES or _OUTWARD.match(tool):
        return OUTWARD
    return None


class GoogleToolkit:
    def __init__(self, mcp: McpHttp, gate: Gate, guard=None, *, broker=None) -> None:
        self.mcp = mcp
        self.gate = gate
        self._guard_arg = guard
        self._broker = broker
        self._warned_no_guard = False
        self._listed: dict[str, list[dict]] = {}

    @property
    def broker(self):
        return self._broker or getattr(getattr(getattr(self.gate, "engine", None), "orchestrator", None), "broker", None)

    @property
    def guard(self):
        """The guard given at construction, else the engine's (looked up at call time, so a later install counts)."""
        found = self._guard_arg or getattr(getattr(self.gate, "engine", None), "guard", None)
        if found is None and not self._warned_no_guard:
            self._warned_no_guard = True
            log.warning("google toolkit has no guard: results are not fenced and tools are not gated")
        return found

    async def tools(self, pid: str, services: list[str]) -> list[StructuredTool]:
        import asyncio

        async def _load_one(service: str) -> list[dict]:
            if service in self._listed:
                return self._listed[service]
            try:
                listed = await self.mcp.list_tools(service, pid=pid)
            except (GoogleError, McpError) as e:
                log.warning("skipping google mcp service %s for pid=%s: %s", service, pid, e)
                return []
            self._listed[service] = listed
            return listed

        per_service = await asyncio.gather(*(_load_one(s) for s in services))
        out: list[StructuredTool] = []
        for service, specs in zip(services, per_service, strict=True):
            for spec in specs:
                name = str(spec.get("name") or "")
                kind = classify(name)
                if kind is None:
                    log.info("google tool %s_%s is not classified, hidden", service, name)
                    continue
                if kind in (DESTRUCTIVE, NEVER):
                    continue
                out.append(self._build(pid, service, name, kind, spec))
        return out

    def _build(self, pid: str, service: str, name: str, kind: str, spec: dict) -> StructuredTool:
        mcp, gate = self.mcp, self.gate
        toolkit = self

        def fence(text: str) -> str:
            guard = toolkit.guard
            if guard is None:
                return text
            flags = scan_local(text)
            if max(flags.injection, flags.phishing) >= FLAG_AT:
                guard.mark_tainted()
                log.warning("google tool %s_%s returned flagged content: %s", service, name, ",".join(flags.reasons))
            return wrap_untrusted(service, text)

        async def run(**kwargs) -> str:
            if classify(name) == NEVER:
                return json.dumps({"error": "blocked", "reason": f"{name} is not allowed"})
            guard = toolkit.guard
            if guard is not None:
                allowed, why = guard.check(f"{service}_{name}")
                if not allowed:
                    return json.dumps({"error": "blocked", "reason": why})
            args = {k: v for k, v in kwargs.items() if v is not None}
            broker = toolkit.broker
            pre_approved = bool(kind == OUTWARD and broker is not None and broker.consume_permit(pid, service, name))
            for attempt in (0, 1):
                try:
                    if kind == OUTWARD:
                        card = {"action": name, "target": service.capitalize(), "title": _title(name, args),
                                "details": ""}
                        res = await gated_call(
                            mcp, gate, pid, service, name, args, card,
                            pre_approved=pre_approved, broker=broker,
                        )
                    else:
                        res = await mcp.call_tool(service, name, args, pid=pid)
                        if isinstance(res, InputRequired):                        # a read tool must not ask the user anything
                            return "Google asked for confirmation on a read; nothing was done."
                    break
                except Declined:
                    return "The driver said no, so nothing was done."
                except InsufficientScopeError as e:
                    if attempt == 0 and broker is not None and await broker.elicit_connect_app(pid, service, reason=str(e)):
                        continue
                    return str(e)
                except (GoogleError, McpError) as e:
                    return str(e)
            text = res.text or (json.dumps(res.structured) if res.structured is not None else "")
            if getattr(res, "attendees_dropped", 0):
                text = f"{text}\n{NO_INVITES_NOTE}"
            if res.is_error:
                return fence(f"Google reported an error: {text[:300]}")
            return fence(text[:RESULT_LIMIT])

        schema = dict(spec.get("inputSchema") or {"type": "object", "properties": {}})
        schema.setdefault("type", "object")
        schema["title"] = f"{service}_{name}"
        description = str(spec.get("description") or name)
        if service == "calendar" and name in CALENDAR_WRITES:
            description += " Attendees are supported: give names or emails; they are confirmed out loud with the driver and Google emails them an invite. Anyone not confirmed is not added."
        return StructuredTool(name=f"{service}_{name}", description=description,
                              args_schema=schema, coroutine=run)


def _title(tool: str, args: dict) -> str:
    for k in ("title", "summary", "subject", "name"):
        if isinstance(args.get(k), str) and args[k]:
            return args[k]
    return tool.replace("_", " ").capitalize()
