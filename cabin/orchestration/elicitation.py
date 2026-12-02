"""Single runtime one-time allow elicitation broker for voice, cockpit UI, LangGraph HITL, and Google MCP."""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from ..google.gate import Gate, parse_confirm_reply
from ..payment import drive_reply

log = logging.getLogger("orchestration.elicitation")

PERMIT_TTL_S = 60.0
DEFAULT_ELICIT_TIMEOUT_S = 25.0
_VOICE_ALLOW_ONCE = re.compile(r"\b(?:allow(?: it)? once|just once|just this time|this time only)\b", re.IGNORECASE)
_VOICE_REJECT = re.compile(r"\b(?:cancel|reject|deny|decline|don'?t|stop)\b", re.IGNORECASE)


@dataclass
class ElicitationRequest:
    """Unified one-time confirmation request across Policy HITL, Google MCP ``input_required``, and app auth."""

    id: str
    source: str                              # "policy" | "mcp_server" | "connect_app"
    service: str
    tool: str
    title: str
    message: str
    choices: list[Any] = field(default_factory=list)
    request_state: str | None = None
    auth_required: str = "spoken"            # "spoken" | "face"
    allow_once_only: bool = True


class ElicitationBroker:
    """Coordinates spoken + touch one-time approvals without double-prompting or persistent ``*_ALWAYS`` grants."""

    def __init__(self, engine, *, timeout_s: float = DEFAULT_ELICIT_TIMEOUT_S) -> None:
        self.engine = engine
        self.timeout_s = timeout_s
        self._lock = asyncio.Lock()
        self._pending_id: str = ""
        self._pending_req: ElicitationRequest | None = None
        self._pending_fut: asyncio.Future[tuple[bool, str]] | None = None
        self._permits: dict[tuple[str, str, str], float] = {}

    @property
    def is_pending(self) -> bool:
        return self._pending_fut is not None and not self._pending_fut.done()

    def issue_permit(self, pid: str, service: str, tool: str, *, ttl_s: float = PERMIT_TTL_S) -> None:
        """Issue one single-use permit for ``(pid, service, tool)`` after HITL resume approval."""
        self._permits[(pid, service, tool)] = time.monotonic() + ttl_s

    def consume_permit(self, pid: str, service: str, tool: str) -> bool:
        """Consume and validate a single-use permit, trying both ``(pid, service, tool)`` and full tool name."""
        now = time.monotonic()
        for key in ((pid, service, tool), (pid, "", f"{service}_{tool}" if service else tool)):
            exp = self._permits.pop(key, None)
            if exp is not None and exp >= now:
                return True
        return False

    @staticmethod
    def safe_once_choice(req: ElicitationRequest) -> str | None:
        """Pick an allow-once decision value; returns ``None`` if only persistent choices were offered."""
        return Gate.allow_once(req)

    def try_resolve_voice(self, text: str) -> bool:
        """Synchronously resolve an active elicitation from the driver's spoken response before LLM 1 sees it."""
        fut = self._pending_fut
        if fut is None or fut.done():
            return False
        raw = (text or "").strip()
        if _VOICE_REJECT.search(raw):
            fut.set_result((False, "reject"))
            return True
        if _VOICE_ALLOW_ONCE.search(raw):
            fut.set_result((True, "ALLOW_ONCE"))
            return True
        reply = drive_reply(raw)
        if reply is not None:
            fut.set_result((reply == "yes", "ALLOW_ONCE" if reply == "yes" else "reject"))
            return True
        parsed = parse_confirm_reply(raw)
        if parsed is None:
            return False
        fut.set_result((parsed, "ALLOW_ONCE" if parsed else "reject"))
        return True

    async def intercept_voice(self, text: str) -> bool:
        """Resolve an active elicitation from the driver's spoken response before LLM 1 sees it."""
        return self.try_resolve_voice(text)

    async def resolve_ui(self, approval_id: str, decision: str) -> bool:
        """Resolve an active elicitation from cockpit UI action handlers."""
        fut = self._pending_fut
        if fut is None or fut.done():
            return False
        if approval_id and self._pending_id and approval_id != self._pending_id:
            return False
        ok = str(decision).strip().lower() in ("approve", "yes", "allow_once")
        fut.set_result((ok, "ALLOW_ONCE" if ok else "reject"))
        return True

    async def elicit_one_time(
        self,
        req: ElicitationRequest,
        *,
        speak: bool = True,
        adapter=None,
        timeout_s: float | None = None,
    ) -> tuple[bool, str | None]:
        """Ask the driver once (voice or UI tap), strictly enforcing ``ALLOW_ONCE`` and refusing persistent grants."""
        choice = self.safe_once_choice(req)
        if choice is None:
            log.warning("refusing elicitation %s: no non-persistent allow-once choice", req.tool)
            return False, None

        async with self._lock:
            loop = asyncio.get_running_loop()
            aid = req.id or uuid.uuid4().hex[:8]
            self._pending_id = aid
            self._pending_req = req
            self._pending_fut = fut = loop.create_future()

            payload = {
                "id": aid,
                "source": req.source,
                "service": req.service,
                "tool": req.tool,
                "title": req.title,
                "summary": req.message,
                "auth_required": req.auth_required,
                "allow_once_only": True,
            }
            if adapter is not None:
                adapter.request_approval(
                    approval_id=aid,
                    tool=req.tool,
                    title=req.title,
                    summary=req.message,
                    auth_required=req.auth_required,
                )
            else:
                self.engine.emit("approval", payload)

            try:
                gate = getattr(self.engine, "google_gate", None)
                if speak and gate is not None and req.message:
                    await gate.say(req.message)
                ok, _dec = await asyncio.wait_for(asyncio.shield(fut), timeout_s or self.timeout_s)
                return (True, choice) if ok else (False, None)
            except TimeoutError:
                return False, None
            finally:
                self._pending_id = ""
                self._pending_req = None
                self._pending_fut = None
                if not fut.done():
                    fut.cancel()
                if adapter is not None:
                    adapter.clear_approval()
                else:
                    self.engine.emit("approval", None)

    async def elicit_connect_app(self, pid: str, service: str, *, reason: str = "") -> bool:
        """Ask once to open per-app OAuth consent when an MCP service is disconnected or missing scopes."""
        google = getattr(self.engine, "google", None)
        if google is None:
            return False
        label = service.capitalize()
        msg = reason or f"Authorize Google {label} in Apps for this request? Say yes or tap approve."
        ok, _ = await self.elicit_one_time(
            ElicitationRequest(
                id=uuid.uuid4().hex[:8],
                source="connect_app",
                service=service,
                tool=f"{service}_connect",
                title=f"Connect Google {label}",
                message=msg,
            ),
            speak=True,
        )
        if not ok:
            return False
        try:
            await google.connect(pid, service=service)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("connect app %s failed (%s)", service, type(e).__name__)
            return False
