import asyncio

import pytest
from aio_helper import aio
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from cabin.events import EventBus
from cabin.telemetry import genai, otel

USER_TEXT = "navigate to my secret address"


@pytest.fixture()
def spans():
    exp = InMemorySpanExporter()
    assert otel.setup_tracing({"OTEL_ENABLED": "1"}, exporter=exp)
    yield exp
    otel.shutdown()


def finished(exp):
    otel._provider.force_flush()
    return {s.name: s for s in exp.get_finished_spans()}


def test_helpers_are_noops_while_tracing_is_off():
    assert not otel.active()
    with genai.span_tool("lights_on", "T1") as span:
        span.policy("allow")
    assert genai.traceparent() is None


def test_genai_spans_names_and_no_content(spans):
    with genai.span_agent("nova"):
        with genai.span_tool("lights_on", "T1") as t:
            t.policy("allow")
            t.set("nova.note", USER_TEXT)                          # only primitives reach a span, by the caller's choice
        with genai.span_chat("m1") as c:
            c.redactions(2)
        with genai.span_workflow("brief"):
            pass
    by = finished(spans)
    assert set(by) == {"invoke_agent nova", "execute_tool lights_on", "chat m1", "invoke_workflow brief"}
    tool = by["execute_tool lights_on"]
    assert tool.attributes["gen_ai.operation.name"] == "execute_tool"
    assert tool.attributes["gen_ai.tool.name"] == "lights_on" and tool.attributes["nova.tool.class"] == "T1"
    assert by["chat m1"].attributes["nova.redactions"] == 2
    assert by["invoke_agent nova"].attributes["gen_ai.agent.name"] == "nova"
    assert tool.parent.span_id == by["invoke_agent nova"].context.span_id
    for name in ("invoke_agent nova", "chat m1", "invoke_workflow brief"):
        assert USER_TEXT not in str(dict(by[name].attributes))


@aio
async def test_event_ctx_parents_presence_span_under_session(spans):
    bus = EventBus()
    q = bus.subscribe("presence.")
    tracer = otel._provider.get_tracer("t")
    with tracer.start_as_current_span("session") as session:
        bus.publish("presence.arrived", {"pid": "a"})
    ev = q.get_nowait()
    assert ev.ctx is not None
    with tracer.start_as_current_span("presence.arrived", context=ev.ctx):
        pass
    by = finished(spans)
    assert by["presence.arrived"].parent.span_id == session.get_span_context().span_id


@aio
async def test_event_ctx_is_none_while_tracing_off():
    bus = EventBus()
    q = bus.subscribe("x.")
    bus.publish("x.y", {})
    assert q.get_nowait().ctx is None


def test_traceparent_round_trip(spans):
    tracer = otel._provider.get_tracer("t")
    with tracer.start_as_current_span("parent") as parent:
        header = genai.traceparent()
    assert header and header.startswith("00-")
    ctx = genai.from_traceparent(header)
    remote = trace.get_current_span(ctx).get_span_context()
    assert remote.trace_id == parent.get_span_context().trace_id
    assert remote.span_id == parent.get_span_context().span_id and remote.is_remote


# ── engine: policy spans, turn state, barge-in ──
from respond_rig import Rig, ScriptedLLM, call, run, text


def test_tool_span_records_policy_verdict_and_rule(spans):
    from cabin.guard.classes import Guard

    async def go():
        rig = Rig(llm=None)
        rig.eng.guard = Guard()
        rig.eng.guard.mark_tainted()
        await rig.eng._timed_tool("get_datetime", {"secret": USER_TEXT})
        await rig.eng._timed_tool("navigate_to", {"secret": USER_TEXT})
    run(go())
    otel._provider.force_flush()
    got = {s.name: s for s in spans.get_finished_spans()}
    allow, deny = got["execute_tool get_datetime"], got["execute_tool navigate_to"]
    assert allow.attributes["nova.policy.verdict"] == "allow" and "nova.policy.rule" not in allow.attributes
    assert deny.attributes["nova.policy.verdict"] == "deny"
    assert "navigate_to" in deny.attributes["nova.policy.rule"]
    for s in (allow, deny):
        assert USER_TEXT not in str(dict(s.attributes))


def test_set_state_emits_turn_state_with_ids_and_reason():
    async def go():
        rig = Rig(llm=None)
        eng = rig.eng
        eng.events = EventBus()
        q = eng.events.subscribe("turn.")
        eng._span_begin()
        eng._set_state("thinking", "Thinking")
        eng._set_state("thinking")
        eng._pending_reason = "degraded_offline"
        eng._set_state("idle", "")
        out = []
        while not q.empty():
            out.append(q.get_nowait().data)
        return out, eng.turn_id()
    out, turn_id = run(go())
    assert [(d["state"], d["prev"], d["reason"]) for d in out] == [("thinking", "idle", ""),
                                                                   ("idle", "thinking", "degraded_offline")]
    assert all(d["turn_id"] == turn_id and set(d) == {"session_id", "turn_id", "state", "prev", "reason"} for d in out)


def test_turn_state_is_a_span_event_on_the_open_turn(spans):
    async def go():
        rig = Rig(llm=None)
        tracer = otel._provider.get_tracer("t")
        span = tracer.start_span("turn")

        class Obs:
            _current_span = span
        worker = type("W", (), {"_turn_trace_observer": Obs()})()
        otel.attach(worker, "assistant")
        rig.eng._set_state("thinking")
        span.end()
        return worker
    keep = run(go())
    otel._provider.force_flush()
    turn = next(s for s in spans.get_finished_spans() if s.name == "turn")
    assert [e.name for e in turn.events] == ["nova.turn.state"]
    assert turn.events[0].attributes["state"] == "thinking" and keep is not None


def test_barge_in_mid_tool_marks_interrupted_and_runs_no_later_tool():
    async def go():
        gate = asyncio.Event()

        async def tool(name, args):
            if name == "slow":
                await gate.wait()
            return {"ok": True}, None, None
        rig = Rig(llm=ScriptedLLM([call("slow")], [call("later"), text("done")]), run=tool)
        eng = rig.eng
        eng.events = EventBus()
        q = eng.events.subscribe("turn.")
        eng.submit_text("do the thing")
        while not rig.tool_calls:
            await asyncio.sleep(0.01)
        await eng._interrupt_to_idle()
        gate.set()
        await asyncio.sleep(0.05)
        out = []
        while not q.empty():
            out.append(q.get_nowait().data)
        return rig, out
    rig, out = run(go())
    assert [n for n, _ in rig.tool_calls] == ["slow"]
    assert out[-1]["state"] == "idle" and out[-1]["reason"] == "interrupted"
