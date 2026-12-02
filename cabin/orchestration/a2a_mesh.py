"""A2A v1.0 Protocol Mesh for Layer 2 <-> Layer 3 specialist agent coordination.

Provides AgentCard discovery, persistent per-driver ``context_id`` sessions, streaming
``TaskStatusUpdateEvent`` / ``TaskArtifactUpdateEvent`` dispatch, confirmed cancellation, and
JSON-RPC 2.0 request handling matching A2A v1.0 conventions without extra package pins.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

log = logging.getLogger("orchestration.a2a")

A2A_PROTOCOL_VERSION = "1.0.0"


class TaskState(str, Enum):
    SUBMITTED = "submitted"
    WORKING = "working"
    INPUT_REQUIRED = "input-required"
    COMPLETED = "completed"
    CANCELED = "canceled"
    FAILED = "failed"


@dataclass(frozen=True)
class AgentSkill:
    id: str
    name: str
    description: str
    tags: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentCard:
    id: str
    name: str
    description: str
    skills: tuple[AgentSkill, ...] = ()
    version: str = A2A_PROTOCOL_VERSION
    streaming: bool = True
    url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "protocolVersion": A2A_PROTOCOL_VERSION,
            "capabilities": {"streaming": self.streaming, "pushNotifications": False},
            "skills": [asdict(s) for s in self.skills],
            **({"url": self.url} if self.url else {}),
        }


@dataclass(frozen=True)
class TaskStatusUpdateEvent:
    task_id: str
    context_id: str
    state: TaskState
    message: str = ""
    ts: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class TaskArtifactUpdateEvent:
    task_id: str
    context_id: str
    name: str
    data: dict[str, Any] = field(default_factory=dict)
    text: str = ""
    ts: float = field(default_factory=time.monotonic)


A2AEvent = TaskStatusUpdateEvent | TaskArtifactUpdateEvent


class A2ATaskContext:
    """Execution envelope handed to an A2A peer handler."""

    def __init__(
        self,
        *,
        task_id: str,
        context_id: str,
        agent_id: str,
        prompt: str,
        metadata: dict[str, Any] | None = None,
        queue: asyncio.Queue[A2AEvent | None],
    ) -> None:
        self.task_id = task_id
        self.context_id = context_id
        self.agent_id = agent_id
        self.prompt = prompt
        self.metadata = dict(metadata or {})
        self.queue = queue
        self.cancelled = False
        self.state = TaskState.SUBMITTED
        self.artifacts: list[TaskArtifactUpdateEvent] = []
        self.summary: str = ""

    async def update_status(self, state: TaskState, message: str = "") -> None:
        self.state = state
        if message:
            self.summary = message
        await self.queue.put(
            TaskStatusUpdateEvent(
                task_id=self.task_id,
                context_id=self.context_id,
                state=state,
                message=message,
            )
        )

    async def emit_artifact(self, name: str, data: dict[str, Any] | None = None, text: str = "") -> None:
        art = TaskArtifactUpdateEvent(
            task_id=self.task_id,
            context_id=self.context_id,
            name=name,
            data=dict(data or {}),
            text=text,
        )
        self.artifacts.append(art)
        await self.queue.put(art)


PeerHandler = Callable[[A2ATaskContext], Awaitable[None]]


class _RegisteredPeer:
    def __init__(self, card: AgentCard, handler: PeerHandler) -> None:
        self.card = card
        self.handler = handler


class A2AMesh:
    """In-process A2A v1.0 router supporting card discovery, streaming tasks, context reuse, and JSON-RPC 2.0."""

    def __init__(self) -> None:
        self._peers: dict[str, _RegisteredPeer] = {}
        self._tasks: dict[str, A2ATaskContext] = {}
        self._running: dict[str, asyncio.Task] = {}
        self._contexts: dict[tuple[str, str], str] = {}

    def register(self, card: AgentCard, handler: PeerHandler) -> None:
        self._peers[card.id] = _RegisteredPeer(card, handler)

    def get_card(self, agent_id: str) -> AgentCard | None:
        peer = self._peers.get(agent_id)
        return peer.card if peer is not None else None

    def list_cards(self) -> list[AgentCard]:
        return [p.card for p in self._peers.values()]

    def context_for(self, pid: str, agent_id: str, *, reuse_context: bool = True) -> str:
        key = (pid or "driver", agent_id)
        if reuse_context and key in self._contexts:
            return self._contexts[key]
        cid = f"ctx-{agent_id}-{uuid.uuid4().hex[:8]}"
        if reuse_context:
            self._contexts[key] = cid
        return cid

    async def send_streaming_message(
        self,
        agent_id: str,
        prompt: str,
        *,
        pid: str = "driver",
        context_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        reuse_context: bool = True,
    ) -> AsyncIterator[A2AEvent]:
        peer = self._peers.get(agent_id)
        if peer is None:
            raise KeyError(f"Unknown A2A agent: {agent_id}")

        cid = context_id or self.context_for(pid, agent_id, reuse_context=reuse_context)
        tid = uuid.uuid4().hex[:10]
        q: asyncio.Queue[A2AEvent | None] = asyncio.Queue()
        ctx = A2ATaskContext(
            task_id=tid,
            context_id=cid,
            agent_id=agent_id,
            prompt=prompt,
            metadata=metadata,
            queue=q,
        )
        self._tasks[tid] = ctx

        async def _runner() -> None:
            try:
                await ctx.update_status(TaskState.WORKING, "")
                await peer.handler(ctx)
                if ctx.cancelled:
                    await ctx.update_status(TaskState.CANCELED, "Cancelled")
                elif ctx.state not in (TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELED):
                    await ctx.update_status(TaskState.COMPLETED, ctx.summary or "Done")
            except asyncio.CancelledError:
                ctx.cancelled = True
                await ctx.update_status(TaskState.CANCELED, "Cancelled")
            except Exception as exc:  # noqa: BLE001
                log.exception("A2A peer %s failed on task %s", agent_id, tid)
                await ctx.update_status(TaskState.FAILED, f"{type(exc).__name__}: {exc}"[:200])
            finally:
                self._running.pop(tid, None)
                await q.put(None)

        task = asyncio.create_task(_runner())
        self._running[tid] = task
        while True:
            ev = await q.get()
            if ev is None:
                break
            yield ev

    async def send_message(
        self,
        agent_id: str,
        prompt: str,
        *,
        pid: str = "driver",
        context_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        reuse_context: bool = True,
    ) -> dict[str, Any]:
        last_status: TaskStatusUpdateEvent | None = None
        artifacts: list[dict[str, Any]] = []
        async for ev in self.send_streaming_message(
            agent_id,
            prompt,
            pid=pid,
            context_id=context_id,
            metadata=metadata,
            reuse_context=reuse_context,
        ):
            if isinstance(ev, TaskStatusUpdateEvent):
                last_status = ev
            elif isinstance(ev, TaskArtifactUpdateEvent):
                artifacts.append({"name": ev.name, "data": ev.data, "text": ev.text})
        return {
            "task_id": last_status.task_id if last_status else "",
            "context_id": last_status.context_id if last_status else "",
            "state": last_status.state.value if last_status else TaskState.FAILED.value,
            "message": last_status.message if last_status else "",
            "artifacts": artifacts,
        }

    async def cancel_task(self, task_id: str) -> bool:
        ctx = self._tasks.get(task_id)
        if ctx is None:
            return False
        ctx.cancelled = True
        task = self._running.get(task_id)
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except (asyncio.CancelledError, TimeoutError):
                pass
        return True

    async def handle_jsonrpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Minimal A2A v1.0 JSON-RPC 2.0 handler (``message/send``, ``tasks/get``, ``tasks/cancel``)."""
        req_id = payload.get("id")
        method = str(payload.get("method") or "")
        params = payload.get("params") or {}
        if method in ("message/send", "SendMessage"):
            agent_id = str(params.get("agentId") or "deep-coordinator")
            msg = params.get("message") or {}
            parts = msg.get("parts") or []
            text = "\n".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()
            res = await self.send_message(
                agent_id,
                text,
                pid=str(params.get("pid") or "driver"),
                context_id=params.get("contextId"),
                metadata=params.get("metadata") or {},
            )
            return {"jsonrpc": "2.0", "id": req_id, "result": res}
        if method in ("tasks/cancel", "CancelTask"):
            ok = await self.cancel_task(str(params.get("id") or ""))
            return {"jsonrpc": "2.0", "id": req_id, "result": {"canceled": ok}}
        if method in ("tasks/get", "GetTask"):
            ctx = self._tasks.get(str(params.get("id") or ""))
            if ctx is None:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32001, "message": "Task not found"}}
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"id": ctx.task_id, "contextId": ctx.context_id, "state": ctx.state.value, "message": ctx.summary},
            }
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def register_default_cards(mesh: A2AMesh, engine) -> None:
    """Register baseline AgentCards for Nova's Layer 3 specialists (handlers bind cleanly to engine)."""
    async def _nav_handler(ctx: A2ATaskContext) -> None:
        nav_ctrl = getattr(engine, "nav_controller", None)
        if nav_ctrl is not None and hasattr(nav_ctrl, "handle_a2a"):
            await nav_ctrl.handle_a2a(ctx)
            return
        nav_agent = engine.agents.get("nav") if getattr(engine, "agents", None) else None
        if nav_agent is None:
            await ctx.update_status(TaskState.FAILED, "Navigation unavailable")
            return
        from ..agents.base import AgentRequest
        res = await nav_agent.run(AgentRequest(ctx.prompt, dict(ctx.metadata)))
        await ctx.emit_artifact("navigation", dict(res.data), res.summary)
        await ctx.update_status(TaskState.COMPLETED if res.ok else TaskState.FAILED, res.summary or res.error)

    async def _deep_handler(ctx: A2ATaskContext) -> None:
        deep = engine.agents.get("deep") if getattr(engine, "agents", None) else None
        if deep is None:
            await ctx.update_status(TaskState.FAILED, "DeepCoordinatorAgent unavailable")
            return
        from ..agents.base import AgentRequest
        req = AgentRequest(ctx.prompt, {**ctx.metadata, "a2a_task_id": ctx.task_id, "a2a_context_id": ctx.context_id})
        res = await deep.run(req)
        await ctx.emit_artifact("coordinator_result", dict(res.data), res.summary)
        await ctx.update_status(TaskState.COMPLETED if res.ok else TaskState.FAILED, res.summary or res.error)

    async def _workspace_handler(ctx: A2ATaskContext) -> None:
        from ..google.foreground_tools import execute_workspace_query
        res = await execute_workspace_query(engine, ctx.prompt, ctx.metadata)
        await ctx.emit_artifact("workspace", res, str(res.get("summary") or ""))
        await ctx.update_status(TaskState.COMPLETED, str(res.get("summary") or "Workspace query complete"))

    mesh.register(
        AgentCard(
            id="nav-controller",
            name="Nova NavControllerPlane",
            description="Mapbox MCP, 3D navigation, live traffic, corridor POI search, reverse geocoding, TSP waypoints, isochrones.",
            skills=(
                AgentSkill("navigation", "In-Vehicle 3D Navigation", "Turn-by-turn routing, live traffic, waypoints, Mapbox MCP grounding", ("nav", "mapbox", "traffic", "gps", "poi", "route")),
            ),
        ),
        _nav_handler,
    )
    mesh.register(
        AgentCard(
            id="deep-coordinator",
            name="Nova DeepCoordinatorAgent",
            description="Persistent cross-domain Layer 3 orchestrator combining Workspace, Navigation, Vehicle, Sales, and Research.",
            skills=(
                AgentSkill("coordination", "Multi-Step Coordination", "Cross-domain reasoning, deep research, multi-app workflows", ("research", "deep", "workspace", "trip", "compare")),
            ),
        ),
        _deep_handler,
    )
    mesh.register(
        AgentCard(
            id="google-workspace",
            name="Nova Google Workspace Agent",
            description="Gmail inbox search/read, Calendar agenda, Drive docs search/export, Tasks, and HITL-gated drafts/events.",
            skills=(
                AgentSkill("workspace", "Google Workspace", "Read and HITL-gated write across Gmail, Calendar, Drive, Docs, Tasks", ("gmail", "email", "inbox", "calendar", "drive", "tasks", "docs")),
            ),
        ),
        _workspace_handler,
    )


__all__ = [
    "A2AEvent",
    "A2AMesh",
    "A2ATaskContext",
    "AgentCard",
    "AgentSkill",
    "TaskArtifactUpdateEvent",
    "TaskState",
    "TaskStatusUpdateEvent",
    "register_default_cards",
]
