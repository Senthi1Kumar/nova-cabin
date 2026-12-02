"""OpenTelemetry GenAI semantic-convention spans for agents, tools, workflows and model calls.

Every helper is a cheap no-op while tracing is off. Spans carry names, classes, counts and policy verdicts only;
message content, tool arguments and tool results never reach an attribute.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from . import otel

_TRACER = "nova.genai"


class SpanHandle:
    """What a span helper yields; every method is safe to call whether or not a span is open."""

    def __init__(self, span=None) -> None:
        self._span = span

    def set(self, key: str, value) -> None:
        if self._span is not None and isinstance(value, (str, bool, int, float)):
            self._span.set_attribute(key, value)

    def policy(self, verdict: str, rule: str = "") -> None:
        """The gate's decision for this call: ``allow``, ``confirm`` or ``deny``, and the rule that decided."""
        self.set("nova.policy.verdict", verdict)
        if rule:
            self.set("nova.policy.rule", rule)

    def redactions(self, count: int) -> None:
        self.set("nova.redactions", int(count))

    def response_model(self, model: str) -> None:
        self.set("gen_ai.response.model", model)


_OFF = SpanHandle()


@contextmanager
def _span(name: str, attributes: dict) -> Iterator[SpanHandle]:
    provider = otel._provider
    if provider is None:
        yield _OFF
        return
    with provider.get_tracer(_TRACER).start_as_current_span(name, attributes=attributes) as span:
        yield SpanHandle(span)


def span_agent(name: str):
    return _span(f"invoke_agent {name}", {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": name})


def span_tool(name: str, tool_class: str):
    return _span(f"execute_tool {name}", {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name,
                                          "nova.tool.class": tool_class})


def span_workflow(name: str):
    return _span(f"invoke_workflow {name}", {"gen_ai.operation.name": "invoke_workflow",
                                             "gen_ai.workflow.name": name})


def span_chat(model: str):
    return _span(f"chat {model}", {"gen_ai.operation.name": "chat", "gen_ai.request.model": model})


def set_response_model(model: str) -> None:
    """Record the model that actually answered on the current span."""
    if otel._provider is None:
        return
    from opentelemetry import trace
    span = trace.get_current_span()
    if span.is_recording():
        span.set_attribute("gen_ai.response.model", model)


def traceparent() -> str | None:
    """W3C ``traceparent`` of the current span, for a child request; None while tracing is off."""
    if otel._provider is None:
        return None
    from opentelemetry.trace.propagation.tracecontext import (
        TraceContextTextMapPropagator,
    )
    carrier: dict[str, str] = {}
    TraceContextTextMapPropagator().inject(carrier)
    return carrier.get("traceparent")


def from_traceparent(value: str):
    """The OpenTelemetry context a ``traceparent`` header describes."""
    from opentelemetry.trace.propagation.tracecontext import (
        TraceContextTextMapPropagator,
    )
    return TraceContextTextMapPropagator().extract({"traceparent": value})
