import asyncio
from types import SimpleNamespace

import httpx
from aio_helper import aio
from respond_rig import Rig, ScriptedLLM, call, chunk, run, text

from cabin.config import Settings
from cabin.events import EventBus
from cabin.orchestra import OFFLINE_LINE
from cabin.pipeline.llm_service import (
    CabinLLMService,
    CabinOpenRouterLLMService,
    _NormalisedStream,
    make_llm_service,
    same_model,
)

OR = {"OPENROUTER_API_KEY": "k", "OPENROUTER_MODEL": "primary/model"}


def service(**kw):
    kw.setdefault("fallbacks", ["deepseek/deepseek-v4.1-flash"])
    return CabinOpenRouterLLMService(api_key="k", base_url="http://x/v1",
                                     settings=CabinOpenRouterLLMService.Settings(model="primary/model"), **kw)


CTX = {"messages": [{"role": "user", "content": "hi"}]}


def test_openrouter_params_carry_models_list():
    params = service().build_chat_completion_params(dict(CTX))
    assert params["extra_body"]["models"] == ["primary/model", "deepseek/deepseek-v4.1-flash"]


def test_openrouter_params_keep_existing_extra_body():
    svc = service()
    svc._settings.extra = {"extra_body": {"provider": {"order": ["x"]}}}
    body = svc.build_chat_completion_params(dict(CTX))["extra_body"]
    assert body["provider"] == {"order": ["x"]} and body["models"][0] == "primary/model"


def test_no_models_list_without_fallbacks():
    assert "models" not in (service(fallbacks=[]).build_chat_completion_params(dict(CTX)).get("extra_body") or {})


def test_fallback_env_overrides_and_other_providers_have_none():
    assert Settings(dict(OR)).llm()["fallbacks"] == ["deepseek/deepseek-v4.1-flash"]
    assert Settings({**OR, "LLM_FALLBACK_MODELS": "a/b, c/d"}).llm()["fallbacks"] == ["a/b", "c/d"]
    assert Settings({**OR, "LLM_FALLBACK_MODELS": ""}).llm()["fallbacks"] == []
    other = Settings({"OPENAI_API_KEY": "k", "LLM_PROVIDER": "openai"}).llm()
    assert other["fallbacks"] == []
    svc = make_llm_service(Settings(dict(OR)))
    assert isinstance(svc, CabinOpenRouterLLMService) and svc.fallbacks == ["deepseek/deepseek-v4.1-flash"]
    assert isinstance(make_llm_service(Settings({"OPENAI_API_KEY": "k", "LLM_PROVIDER": "openai"})), CabinLLMService)


def test_langchain_openrouter_model_gets_the_same_list():
    from cabin.agents.lc.models import chat_model
    m = chat_model(Settings(dict(OR)), "planner")
    assert m.model_kwargs["models"] == ["primary/model", "deepseek/deepseek-v4.1-flash"]


def stream_of(model, n=3):
    async def gen():
        for _ in range(n):
            c = chunk()
            c.model = model
            yield c
    return gen()


@aio
async def test_served_model_differs_emits_degraded_once_per_turn():
    bus = EventBus()
    q = bus.subscribe("runtime.")
    svc = service(health_bus=bus)
    async for _ in _NormalisedStream(stream_of("deepseek/deepseek-v4.1-flash"), on_model=svc._note_served):
        pass
    assert q.qsize() == 1
    ev = q.get_nowait()
    assert ev.data == {"child": "llm", "state": "degraded", "restarts": 0, "error": "",
                       "served": "deepseek/deepseek-v4.1-flash"}


@aio
async def test_served_model_same_as_asked_is_quiet():
    bus = EventBus()
    q = bus.subscribe("runtime.")
    svc = service(health_bus=bus)
    async for _ in _NormalisedStream(stream_of("primary/model-20260101:free"), on_model=svc._note_served):
        pass
    assert q.empty()


def test_served_model_is_set_on_the_span():
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    from cabin.telemetry import otel
    exp = InMemorySpanExporter()
    assert otel.setup_tracing({"OTEL_ENABLED": "1"}, exporter=exp)
    try:
        with otel._provider.get_tracer("t").start_as_current_span("chat"):
            service()._note_served("other/model")
        otel._provider.force_flush()
        assert exp.get_finished_spans()[0].attributes["gen_ai.response.model"] == "other/model"
    finally:
        otel.shutdown()


CLIMATE = {"type": "function", "function": {"name": "set_climate", "parameters": {"properties": {"temperature_f": {}}}}}


def offline_rig(**kw):
    rig = Rig(llm=ScriptedLLM(httpx.ConnectError("no route")), **kw)
    rig.clock = SimpleNamespace(now=1000.0)
    rig.eng._offline_clock = lambda: rig.clock.now
    return rig


async def flush(rig):
    for t in list(rig.eng._oot_tasks):
        await t


def test_connection_error_speaks_offline_line_once_per_minute():
    async def go():
        rig = offline_rig()
        await rig.turn("tell me a story")
        await flush(rig)
        assert rig.spoken == [OFFLINE_LINE]
        rig.clock.now += 30
        await rig.turn("and another")
        await flush(rig)
        assert rig.spoken == [OFFLINE_LINE]
        rig.clock.now += 31
        await rig.turn("once more")
        await flush(rig)
        assert rig.spoken == [OFFLINE_LINE, OFFLINE_LINE]
    run(go())


def test_non_connection_error_does_not_speak_offline_line():
    async def go():
        rig = Rig(llm=ScriptedLLM(ValueError("bad")))
        await rig.turn("hello")
        await flush(rig)
        assert rig.spoken == []
    run(go())


def test_rules_planner_car_command_runs_when_llm_unreachable():
    async def go():
        rig = offline_rig(planner=True, schemas=[CLIMATE])
        await rig.turn("set temperature to 21")
        await flush(rig)
        assert [(n, a) for n, a in rig.tool_calls] == [("set_climate", {"temperature_f": 70})]
        assert rig.spoken == [OFFLINE_LINE]
    run(go())


@aio
async def test_pipecat_llm_error_hook_reaches_the_offline_line():
    import tempfile
    from pathlib import Path

    from cabin.engine import Engine
    eng = Engine(Settings({**OR, "LLM_PIPELINE": "pipecat"}), lambda k, v: None, Path(tempfile.mkdtemp()))
    eng.events = EventBus()
    brain = eng._make_brain()
    assert brain is not None and brain.llm.health_bus is eng.events
    brain.llm.on_error(httpx.ConnectError("down"))
    assert eng._offline_at is not None and brain.error is not None
    await asyncio.gather(*eng._oot_tasks, return_exceptions=True)


def test_tool_connect_error_does_not_speak_offline_line():
    async def go():
        async def failing(name, args):
            raise httpx.ConnectError("tool host down")
        rig = Rig(llm=ScriptedLLM([call("find_places", {"query": "x"})], [text("ok")]), run=failing)
        await rig.turn("find a cafe")
        await flush(rig)
        assert rig.spoken == [] and rig.eng._offline_at is None
    run(go())


def test_offline_line_not_spoken_when_voice_busy_can_speak_next_time():
    async def go():
        rig = offline_rig()
        eng = rig.eng
        eng.state = "listening"                                  # the driver is already talking
        eng.offline_line(httpx.ConnectError("x"))
        await flush(rig)
        assert rig.spoken == [] and eng._offline_at is None
        eng.state = "idle"
        eng.offline_line(httpx.ConnectError("x"))
        await flush(rig)
        assert rig.spoken == [OFFLINE_LINE]
    run(go())


def test_same_model_ignores_variant_and_date_but_not_siblings():
    assert same_model("deepseek/deepseek-v4.1-flash", "deepseek/deepseek-v4.1-flash-1017")
    assert same_model("openai/gpt-4o", "openai/gpt-4o-2024-08-06")
    assert same_model("a/b", "a/b-20261017") and same_model("a/b:free", "a/b") and same_model("a/b", "a/b-0731")
    assert not same_model("openai/gpt-4o", "openai/gpt-4o-mini")
    assert not same_model("primary/model", "deepseek/deepseek-v4.1-flash")


def test_set_state_survives_a_failing_turn_state_publish():
    rig = Rig(llm=None)

    class Broken:
        def publish(self, *a):
            raise RuntimeError("bus down")
    rig.eng.events = Broken()
    rig.eng._set_state("thinking")
    rig.eng._set_state("idle", "")
    assert rig.eng.state == "idle" and ("level", 0.0) in rig.events


def test_langchain_openrouter_models_reach_the_sdk_request():
    from langchain_core.messages import HumanMessage

    from cabin.agents.lc.models import chat_model
    m = chat_model(Settings(dict(OR)), "planner")
    seen = {}

    async def fake_send(**kw):
        seen.update(kw)
        raise RuntimeError("stop")
    m.client.chat.send_async = fake_send
    try:
        asyncio.run(m._agenerate([HumanMessage("hi")]))
    except RuntimeError:
        pass
    assert seen["models"] == ["primary/model", "deepseek/deepseek-v4.1-flash"] and seen["model"] == "primary/model"
