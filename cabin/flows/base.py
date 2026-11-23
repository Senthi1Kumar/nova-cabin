"""Pieces shared by the flows: the flow interface and node / function builders."""
from __future__ import annotations

from collections.abc import Awaitable, Callable

from pipecat.flows import FlowsFunctionSchema, NodeConfig


class Flow:
    """One guided exchange (navigation confirm, payment) running on the shared ``FlowRuntime``."""

    name = ""
    node = ""

    def hint(self) -> str:
        """The current node's guidance for the model, added to the system message."""
        return ""

    def alive(self) -> bool:
        """False once the exchange is over or stale; the runtime then returns to free conversation."""
        return True

    async def intercept(self, text: str) -> bool:
        """The driver's words, before the model: True when the flow took them."""
        return False

    async def action(self, key: str) -> bool:
        """A button on the card: True when the flow took it."""
        return False


def function(name: str, description: str, handler: Callable[..., Awaitable], properties: dict | None = None,
             required: list[str] | None = None, *, rt=None, cancel_on_interruption: bool = False) -> FlowsFunctionSchema:
    """A node function. With ``rt`` its call counts as a tool run of the turn (the tool-call guarantee sees it)."""
    if rt is not None:
        handler = _tracked(rt, name, handler)
    return FlowsFunctionSchema(name=name, description=description, properties=properties or {},
                               required=required or [], handler=handler,
                               cancel_on_interruption=cancel_on_interruption)


def _tracked(rt, name: str, handler):
    async def wrapped(args, flow_manager):
        out = await handler(args, flow_manager)
        rt.record(name, dict(args), out[0] if isinstance(out, tuple) else out)
        return out
    return wrapped


def node(name: str, functions: list | None = None, *, respond: bool = False) -> NodeConfig:
    """A node. Guidance for the model goes through ``Flow.hint`` (the system message), not ``task_messages``, so the
    shared history carries no flow prompts. Without ``respond`` the model does not run on entry."""
    return {"name": name, "task_messages": [], "functions": list(functions or []), "respond_immediately": respond}
