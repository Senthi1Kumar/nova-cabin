"""OpenTelemetry spans for research milestones, model calls and tool calls, plus cost accumulation.

Spans reuse the provider installed by ``cabin.telemetry.otel``; while tracing is off every helper is a
no-op (cost accumulation still works). Prompts and tool text never reach a span attribute.
"""
from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from langchain_core.callbacks import AsyncCallbackHandler

from ...telemetry import otel

_TRACER = "nova.research"


def _tracer():
    provider = otel._provider
    return provider.get_tracer(_TRACER) if provider is not None else None


@asynccontextmanager
async def milestone(name: str, **attrs: Any) -> AsyncIterator[None]:
    """Open span ``research.<name>``; model and tool spans started inside nest under it."""
    tracer = _tracer() if otel.active() else None
    if tracer is None:
        yield
        return
    clean = {k: v for k, v in attrs.items() if isinstance(v, (str, bool, int, float))}
    with tracer.start_as_current_span(f"research.{name}", attributes=clean):
        yield


class SpanCallback(AsyncCallbackHandler):
    """Spans per model and tool call; each model call's OpenRouter-reported cost is summed and added to ``ledger``."""

    def __init__(self, ledger: Any = None) -> None:
        self.ledger = ledger
        self.total_cost_usd = 0.0
        self.model_calls = 0
        self.tool_calls = 0
        self._open: dict[UUID, tuple[Any, float]] = {}

    def _start(self, run_id: UUID, name: str, attrs: dict[str, Any]) -> None:
        tracer = _tracer() if otel.active() else None
        if tracer is None:
            return
        self._open[run_id] = (tracer.start_span(name, attributes=attrs), time.perf_counter())

    def _end(self, run_id: UUID, attrs: dict[str, Any]) -> None:
        entry = self._open.pop(run_id, None)
        if entry is None:
            return
        span, t0 = entry
        span.set_attribute("latency_ms", (time.perf_counter() - t0) * 1000.0)
        for key, val in attrs.items():
            span.set_attribute(key, val)
        span.end()

    def close_open(self) -> None:
        """End every span still open, e.g. after a cancelled run."""
        for run_id in list(self._open):
            self._end(run_id, {"error": True})

    async def on_chat_model_start(self, serialized, messages, *, run_id, parent_run_id=None, **kwargs) -> None:
        params = kwargs.get("invocation_params") or {}
        model = str(params.get("model") or params.get("model_name") or (kwargs.get("metadata") or {}).get(
            "ls_model_name") or "")
        self.model_calls += 1
        self._start(run_id, "llm", {"gen_ai.request.model": model})

    async def on_llm_start(self, serialized, prompts, *, run_id, parent_run_id=None, **kwargs) -> None:
        params = kwargs.get("invocation_params") or {}
        self.model_calls += 1
        self._start(run_id, "llm", {"gen_ai.request.model": str(params.get("model") or "")})

    async def on_llm_end(self, response, *, run_id, parent_run_id=None, **kwargs) -> None:
        attrs: dict[str, Any] = {}
        try:
            msg = response.generations[0][0].message
        except (IndexError, AttributeError):
            msg = None
        if msg is not None:
            usage = getattr(msg, "usage_metadata", None) or {}
            attrs["gen_ai.usage.input_tokens"] = int(usage.get("input_tokens") or 0)
            attrs["gen_ai.usage.output_tokens"] = int(usage.get("output_tokens") or 0)
            meta = getattr(msg, "response_metadata", None) or {}
            cost = (meta.get("token_usage") or {}).get("cost")
            if not isinstance(cost, (int, float)):
                cost = meta.get("cost")
            if isinstance(cost, (int, float)):
                self.total_cost_usd += float(cost)
                if self.ledger is not None:
                    self.ledger.add(float(cost), "model")
        self._end(run_id, attrs)

    async def on_llm_error(self, error, *, run_id, parent_run_id=None, **kwargs) -> None:
        self._end(run_id, {"error": True})

    async def on_tool_start(self, serialized, input_str, *, run_id, parent_run_id=None, **kwargs) -> None:
        name = str(kwargs.get("name") or (serialized or {}).get("name") or "tool")
        self.tool_calls += 1
        self._start(run_id, f"tool.{name}", {})

    async def on_tool_end(self, output, *, run_id, parent_run_id=None, **kwargs) -> None:
        self._end(run_id, {"ok": True})

    async def on_tool_error(self, error, *, run_id, parent_run_id=None, **kwargs) -> None:
        self._end(run_id, {"ok": False})
