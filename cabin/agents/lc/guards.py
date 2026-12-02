"""Per-role middleware: call limits scaled by the cost cap, model fallback, tool error handling."""
from __future__ import annotations

from dataclasses import dataclass

from langchain.agents.middleware import (
    AgentMiddleware,
    ClearToolUsesEdit,
    ContextEditingMiddleware,
    ModelCallLimitMiddleware,
    ModelFallbackMiddleware,
    ToolCallLimitMiddleware,
    ToolRetryMiddleware,
    wrap_tool_call,
)
from langchain_core.messages import AIMessage, ToolMessage

from ...config import Settings
from .models import chat_model, refusal_middleware

_BASE_COST = 0.50
_BASE = {  # role -> (model calls, tool calls) at the base cost cap
    "planner": (2, 0),
    "worker": (6, 10),
    "verifier": (2, 0),
    "writer": (2, 0),
}
_UNSET = object()


@dataclass(frozen=True)
class StepLimits:
    model_calls: int
    tool_calls: int


def _cap(cfg: Settings) -> float:
    try:
        return float(cfg.get("RESEARCH_MAX_COST_USD") or _BASE_COST)
    except (TypeError, ValueError):
        return _BASE_COST


def limits_for(cfg: Settings, role: str) -> StepLimits:
    model_calls, tool_calls = _BASE.get(role, _BASE["worker"])
    scale = _cap(cfg) / _BASE_COST
    return StepLimits(
        model_calls=max(1, round(model_calls * scale)),
        tool_calls=round(tool_calls * scale) if tool_calls else 0,
    )


class ReserveFinalCall(AgentMiddleware):
    """Keeps the last model call for the structured answer.

    With ``ToolStrategy`` the structured-output tool is bound separately from ``request.tools`` and tool
    choice is forced to ``any``, so removing the regular tools leaves only that tool.
    """

    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = limit

    @staticmethod
    def _used(request) -> int:
        return sum(1 for m in request.state.get("messages", []) if isinstance(m, AIMessage))

    def wrap_model_call(self, request, handler):
        if self._used(request) >= self.limit - 1:
            request = request.override(tools=[])
        return handler(request)

    async def awrap_model_call(self, request, handler):
        if self._used(request) >= self.limit - 1:
            request = request.override(tools=[])
        return await handler(request)


@wrap_tool_call
async def tool_errors(request, handler):
    """Turn a tool exception into an error message the model can read."""
    try:
        return await handler(request)
    except Exception as exc:  # noqa: BLE001 - any tool failure becomes data for the model
        return ToolMessage(
            content=f"ERROR: {type(exc).__name__}: {exc}",
            tool_call_id=request.tool_call["id"],
            name=request.tool_call.get("name"),
            status="error",
        )


def middleware_for(cfg: Settings, role: str, *, fallback=_UNSET) -> list:
    lim = limits_for(cfg, role)
    mw: list = [tool_errors, ModelCallLimitMiddleware(run_limit=lim.model_calls, exit_behavior="end")]
    if lim.tool_calls > 0:
        mw.append(ToolCallLimitMiddleware(run_limit=lim.tool_calls))
    fb = chat_model(cfg, "fallback") if fallback is _UNSET else fallback
    if fb is not None:
        mw.append(ModelFallbackMiddleware(fb))
    if role == "worker":
        mw.append(ReserveFinalCall(lim.model_calls))
        mw.append(ContextEditingMiddleware(edits=[ClearToolUsesEdit(trigger=8000, keep=4)]))
        mw.append(ToolRetryMiddleware(max_retries=1, on_failure="error", initial_delay=0.2, jitter=False))
    mw.append(refusal_middleware())
    return mw
