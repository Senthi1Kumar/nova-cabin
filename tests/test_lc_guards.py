from __future__ import annotations

import asyncio

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

from cabin.agents.lc.guards import limits_for, middleware_for
from cabin.config import Settings
from tests.lc_fakes import ScriptedChatModel


class RaisingModel(ScriptedChatModel):
    def _next(self, messages):
        self.calls.append(list(messages))
        raise RuntimeError("primary down")


def _cfg(tmp_path=None, **env):
    return Settings(dict(env))


@tool
def echo(text: str) -> str:
    """Echo."""
    return text


def _call(i):
    return AIMessage(content="", tool_calls=[{"name": "echo", "args": {"text": "x"}, "id": f"c{i}"}])


def test_limits_scale_with_cost(tmp_path):
    assert limits_for(_cfg(tmp_path, RESEARCH_MAX_COST_USD="1.0"), "worker").model_calls == 12
    assert limits_for(_cfg(tmp_path, RESEARCH_MAX_COST_USD="0.05"), "planner").model_calls >= 1
    base = limits_for(_cfg(tmp_path), "verifier")
    assert (base.model_calls, base.tool_calls) == (2, 0)


def test_worker_stops_at_model_limit(tmp_path):
    cfg = _cfg(tmp_path)
    fake = ScriptedChatModel([_call(i) for i in range(8)])
    agent = create_agent(fake, tools=[echo], middleware=middleware_for(cfg, "worker", fallback=None))
    asyncio.run(agent.ainvoke({"messages": [HumanMessage("go")]}))
    assert len(fake.calls) == 6


def test_fallback_used_on_error(tmp_path):
    cfg = _cfg(tmp_path)
    primary = RaisingModel([])
    fb = ScriptedChatModel([AIMessage(content="from fallback")])
    agent = create_agent(primary, tools=[echo], middleware=middleware_for(cfg, "writer", fallback=fb))
    out = asyncio.run(agent.ainvoke({"messages": [HumanMessage("go")]}))
    assert out["messages"][-1].content == "from fallback"


@pytest.mark.parametrize("role", ["verifier", "worker"])
def test_tool_exception_becomes_message(tmp_path, role):
    @tool
    def boom(text: str) -> str:
        """Boom."""
        raise ValueError("x")

    cfg = _cfg(tmp_path)
    fake = ScriptedChatModel([
        AIMessage(content="", tool_calls=[{"name": "boom", "args": {"text": "a"}, "id": "b1"}]),
        AIMessage(content="done"),
    ])
    mw = middleware_for(cfg, role, fallback=None)
    agent = create_agent(fake, tools=[boom], middleware=mw)
    out = asyncio.run(agent.ainvoke({"messages": [HumanMessage("go")]}))
    tm = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    assert tm and tm[0].content.startswith("ERROR: ValueError")


def test_reserve_final_call_forces_findings(tmp_path):
    from langchain.agents.structured_output import ToolStrategy

    from cabin.agents.lc.schemas import Findings

    tools_seen = []

    class Spy(ScriptedChatModel):
        def bind_tools(self, tools, *, tool_choice=None, **kwargs):
            tools_seen.append(([getattr(t, "name", None) for t in tools], tool_choice))
            return self

    cfg = _cfg(tmp_path)
    final = AIMessage(content="", tool_calls=[{"name": "Findings", "id": "f", "args": {"subtopic": "s", "claims": []}}])
    fake = Spy([_call(i) for i in range(5)] + [final])
    agent = create_agent(fake, tools=[echo], response_format=ToolStrategy(Findings),
                         middleware=middleware_for(cfg, "worker", fallback=None))
    out = asyncio.run(agent.ainvoke({"messages": [HumanMessage("go")]}))
    assert len(fake.calls) == 6
    assert all("echo" in names for names, _ in tools_seen[:5])
    assert tools_seen[5][0] == ["Findings"]
    assert out["structured_response"].subtopic == "s"


def test_refusal_middleware_in_every_role(tmp_path):
    from langchain.agents.middleware import ModelRefusalMiddleware

    for role in ("planner", "worker", "verifier", "writer"):
        mw = middleware_for(_cfg(tmp_path), role, fallback=None)
        assert any(isinstance(m, ModelRefusalMiddleware) for m in mw)


def test_worker_clears_old_tool_results(tmp_path):
    from langchain.agents.middleware import ContextEditingMiddleware

    mw = middleware_for(_cfg(tmp_path), "worker", fallback=None)
    assert any(isinstance(m, ContextEditingMiddleware) for m in mw)
    assert not any(isinstance(m, ContextEditingMiddleware) for m in middleware_for(_cfg(tmp_path), "writer", fallback=None))
