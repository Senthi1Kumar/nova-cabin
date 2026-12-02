import asyncio
import uuid

import pytest

pytest.importorskip("langchain_core")
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from cabin.agents.lc import tracing
from cabin.telemetry import otel
from tests.lc_fakes import ScriptedChatModel

SECRET = "SECRET-PROMPT-TEXT"


def _ai(cost, i=10, o=5):
    return AIMessage(content="ok", usage_metadata={"input_tokens": i, "output_tokens": o, "total_tokens": i + o},
                     response_metadata={"model_name": "m1", "token_usage": {"cost": cost}})


@pytest.fixture()
def spans():
    exp = InMemorySpanExporter()
    assert otel.setup_tracing({"OTEL_ENABLED": "1"}, exporter=exp)
    yield exp
    otel.shutdown()


def _finish(exp):
    otel._provider.force_flush()
    return exp.get_finished_spans()


def test_llm_and_tool_spans_nest_under_milestone(spans):
    cb = tracing.SpanCallback()
    model = ScriptedChatModel([_ai(0.01), _ai(0.01)])

    @tool
    def search(q: str) -> str:
        """search"""
        return "RESULT-TEXT"

    async def run():
        async with tracing.milestone("plan", job="j1"):
            await model.ainvoke([HumanMessage(SECRET)], config={"callbacks": [cb]})
            await search.ainvoke({"q": SECRET}, config={"callbacks": [cb]})
            await model.ainvoke([HumanMessage(SECRET)], config={"callbacks": [cb]})

    asyncio.run(run())
    got = {s.name: s for s in _finish(spans)}
    ms = got["research.plan"]
    llms = [s for s in _finish(spans) if s.name == "llm"]
    assert len(llms) == 2
    assert all(s.parent.span_id == ms.context.span_id for s in llms)
    assert got["tool.search"].parent.span_id == ms.context.span_id
    assert got["tool.search"].attributes["ok"] is True
    a = llms[0].attributes
    assert a["gen_ai.usage.input_tokens"] == 10 and a["gen_ai.usage.output_tokens"] == 5
    assert "latency_ms" in a and "gen_ai.request.model" in a
    for s in _finish(spans):
        for v in s.attributes.values():
            assert SECRET not in str(v) and "RESULT-TEXT" not in str(v)
    assert cb.total_cost_usd == pytest.approx(0.02)


def test_tool_error_marks_not_ok(spans):
    cb = tracing.SpanCallback()

    @tool
    def boom(q: str) -> str:
        """boom"""
        raise ValueError("x")

    async def run():
        async with tracing.milestone("gather"):
            with pytest.raises(ValueError):
                await boom.ainvoke({"q": "a"}, config={"callbacks": [cb]})

    asyncio.run(run())
    t = next(s for s in _finish(spans) if s.name == "tool.boom")
    assert t.attributes["ok"] is False


def test_inactive_is_noop():
    otel.shutdown()
    cb = tracing.SpanCallback()
    model = ScriptedChatModel([_ai(0.03)])

    async def run():
        async with tracing.milestone("plan"):
            await model.ainvoke([HumanMessage("hi")], config={"callbacks": [cb]})

    asyncio.run(run())
    assert cb.total_cost_usd == pytest.approx(0.03)


def test_cost_read_from_top_level_response_metadata():
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, LLMResult

    cb = tracing.SpanCallback()
    msg = AIMessage(content="x", response_metadata={"cost": 0.03})
    res = LLMResult(generations=[[ChatGeneration(message=msg)]])
    asyncio.run(cb.on_llm_end(res, run_id=uuid.uuid4()))
    assert cb.total_cost_usd == pytest.approx(0.03)


def test_cost_added_to_ledger():
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, LLMResult

    from cabin.agents.lc.search import CostLedger

    ledger = CostLedger(1.0)
    cb = tracing.SpanCallback(ledger=ledger)
    msg = AIMessage(content="x", response_metadata={"cost": 0.03})
    asyncio.run(cb.on_llm_end(LLMResult(generations=[[ChatGeneration(message=msg)]]), run_id=uuid.uuid4()))
    assert ledger.spent == pytest.approx(0.03)
