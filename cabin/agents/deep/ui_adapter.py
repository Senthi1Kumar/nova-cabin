"""Throttled translator from Deep Agents v3 streams and VSS snapshots to AssistantController."""
from __future__ import annotations

import time
from typing import Any

MAX_EMIT_HZ = 10.0
MIN_EMIT_DT_S = 1.0 / MAX_EMIT_HZ


class AgentUIAdapter:
    """Pushes structured live run, subagent, todo, and interrupt states to QML at <= 10 Hz."""

    def __init__(self, engine, job_id: str = "", *, clock=time.monotonic) -> None:
        self.engine = engine
        self.job_id = job_id
        self._clock = clock
        self._last_emit = 0.0
        self._phase = "Starting"
        self._todos: list[dict[str, str]] = []
        self._subagents: dict[str, dict[str, str]] = {}
        self._active = False

    def _emit_run(self, *, force: bool = False) -> None:
        if not hasattr(self.engine, "emit"):
            return
        now = self._clock()
        if not force and now - self._last_emit < MIN_EMIT_DT_S:
            return
        self._last_emit = now
        self.engine.emit(
            "agent_run",
            {
                "active": self._active,
                "job_id": self.job_id,
                "phase": self._phase,
                "todos": list(self._todos),
                "subagents": list(self._subagents.values()),
                "canCancel": self._active,
            },
        )

    def start(self, title: str = "Coordinating") -> None:
        self._active = True
        self._phase = title
        self._todos = []
        self._subagents = {}
        self._emit_run(force=True)

    def set_phase(self, phase: str) -> None:
        self._phase = phase
        self._emit_run()

    def set_todos(self, todos: list[dict[str, Any]]) -> None:
        self._todos = [
            {
                "content": str(t.get("content") or "")[:90],
                "status": str(t.get("status") or "pending"),
            }
            for t in (todos or [])[:6]
            if isinstance(t, dict)
        ]
        self._emit_run(force=True)

    def update_subagent(self, name: str, status: str, summary: str = "") -> None:
        self._subagents[name] = {
            "name": name,
            "status": status,
            "summary": summary[:100],
        }
        self._emit_run(force=True)

    def request_approval(
        self,
        *,
        approval_id: str,
        tool: str,
        title: str,
        summary: str,
        auth_required: str = "spoken",
    ) -> None:
        if not hasattr(self.engine, "emit"):
            return
        self.engine.emit(
            "approval",
            {
                "open": True,
                "id": approval_id,
                "tool": tool,
                "title": title,
                "summary": summary[:180],
                "authRequired": auth_required,
                "actions": [
                    {"id": "approve", "label": "Approve"},
                    {"id": "reject", "label": "Decline"},
                ],
            },
        )

    def clear_approval(self) -> None:
        if hasattr(self.engine, "emit"):
            self.engine.emit("approval", {"open": False})

    def finish(self, summary: str = "Done") -> None:
        self._active = False
        self._phase = summary
        self._emit_run(force=True)
