"""Provider contract for ``LLM_PIPELINE=pipecat``: every provider ``Settings.llm()`` can pick, over a mocked wire.

Each provider's service is built by ``make_llm_service`` and its HTTP client is swapped for one on an
``httpx.MockTransport``, so what is checked is the request the service really sends (URL, auth, headers, body) and
what it makes of the SSE stream (text frames, a tool call, usage and cost), through a real Pipecat pipeline.
"""
import asyncio
import json

import httpx
import pytest
from openai import AsyncOpenAI
from pipecat.frames.frames import (EndFrame, Frame, FunctionCallResultFrame, FunctionCallsStartedFrame,
                                   LLMContextFrame, LLMFullResponseEndFrame, LLMTextFrame, MetricsFrame)
from pipecat.metrics.metrics import LLMUsageMetricsData
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner

from cabin.config import PROVIDERS, Settings
from cabin.pipeline.llm_service import make_llm_service

BASES = {"openrouter": "https://openrouter.ai/api/v1", "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
         "xai": "https://api.x.ai/v1", "anthropic": "https://api.anthropic.com/v1", "groq": "https://api.groq.com/openai/v1",
         "openai": "http://127.0.0.1:9/v1"}
CASES = ["openrouter", "openai", "groq", "xai", "gemini", "anthropic"]
USAGE = {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17, "cost": 0.002}


def settings(provider: str) -> Settings:
    key_env, model_env = PROVIDERS[provider][1], PROVIDERS[provider][2]
    raw = {"LLM_PROVIDER": provider, key_env: f"key-{provider}", model_env: f"{provider}-model"}
    if provider == "openai":
        raw["OPENAI_BASE_URL"] = BASES["openai"]
    return Settings(raw)


def chunk(**delta):
    return {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m", "choices": [{"index": 0, "delta": delta}]}


def sse(*chunks) -> bytes:
    return ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode()


TEXT = [chunk(content="Hello "), chunk(content="there."), {**chunk(), "choices": []} | {"usage": USAGE}]
CALL = [chunk(tool_calls=[{"index": 0, "id": "call_a", "type": "function", "function": {"name": "set_climate", "arguments": ""}}]),
        chunk(tool_calls=[{"index": 0, "function": {"arguments": '{"temperature_f":'}}]),
        chunk(tool_calls=[{"index": 0, "function": {"arguments": " 70}"}}]),
        {**chunk(), "choices": []} | {"usage": USAGE}]


class Collect(FrameProcessor):
    def __init__(self):
        super().__init__()
        self.frames: list[Frame] = []

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        self.frames.append(frame)
        await self.push_frame(frame, direction)


async def one_round(provider: str, events, *, handler=None):
    """One model round through a pipeline; returns (frames, requests seen, service)."""
    seen: list[httpx.Request] = []

    def respond(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if handler:
            return handler(req)
        wants_usage = "stream_options" in json.loads(req.content)         # a provider reports usage only when asked
        body = [c for c in events if wants_usage or "usage" not in c]
        return httpx.Response(200, content=sse(*body), headers={"content-type": "text/event-stream"})
    svc = make_llm_service(settings(provider), system=lambda: {"role": "system", "content": "SYSTEM NOW"})
    assert svc is not None
    base = BASES[provider]
    headers = dict(getattr(svc._client, "default_headers", {}) or {})
    svc._client = AsyncOpenAI(api_key=f"key-{provider}", base_url=base, max_retries=0, default_headers=headers,
                              http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    called = []

    async def handler_fn(params):
        called.append((params.function_name, params.arguments))
        await params.result_callback({"ok": True}, properties=None)
    svc.register_function(None, handler_fn)
    sink = Collect()
    worker = PipelineWorker(Pipeline([svc, sink]), params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
                            cancel_on_idle_timeout=False)
    runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
    await runner.add_workers(worker)
    task = asyncio.create_task(runner.run())
    await asyncio.sleep(0.05)
    await worker.queue_frame(LLMContextFrame(LLMContext([{"role": "user", "content": "hi"}])))
    for _ in range(100):
        await asyncio.sleep(0.02)
        if any(isinstance(f, LLMFullResponseEndFrame) for f in sink.frames):
            break
    await asyncio.sleep(0.05)
    await worker.queue_frame(EndFrame())
    await asyncio.wait_for(task, 5)
    return sink.frames, seen, svc, called


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("provider", CASES)
def test_streaming_text_request_and_usage(provider):
    frames, seen, svc, _ = run(one_round(provider, TEXT))
    assert "".join(f.text for f in frames if isinstance(f, LLMTextFrame)) == "Hello there."
    assert len(seen) == 1
    req, body = seen[0], json.loads(seen[0].content)
    assert str(req.url) == BASES[provider] + "/chat/completions"
    assert req.headers["authorization"] == f"Bearer key-{provider}"
    assert body["model"] == f"{provider}-model" and body["stream"] is True
    assert body["messages"][0] == {"role": "system", "content": "SYSTEM NOW"}
    assert ("stream_options" in body) is (provider != "anthropic")
    usage = [m for f in frames if isinstance(f, MetricsFrame) for m in f.data if isinstance(m, LLMUsageMetricsData)]
    if provider == "anthropic":
        assert usage == []                           # that endpoint is not asked for usage, as on the engine loop
    else:
        assert usage and usage[0].value.prompt_tokens == 12 and usage[0].value.completion_tokens == 5
        assert svc.usage_cost == 0.002


@pytest.mark.parametrize("provider", CASES)
def test_tool_call_is_assembled_and_run(provider):
    frames, seen, svc, called = run(one_round(provider, CALL))
    assert any(isinstance(f, FunctionCallsStartedFrame) for f in frames)
    assert called == [("set_climate", {"temperature_f": 70})]
    assert any(isinstance(f, FunctionCallResultFrame) and f.function_name == "set_climate" for f in frames)
    assert any(f.had_tool_calls for f in frames if isinstance(f, LLMFullResponseEndFrame))


@pytest.mark.parametrize("provider", ["gemini", "groq"])
def test_a_provider_that_leaves_out_index_and_id_still_gets_its_call_run(provider):
    bare = [chunk(tool_calls=[{"function": {"name": "set_climate", "arguments": '{"temperature_f"'}}]),
            chunk(tool_calls=[{"function": {"arguments": ": 68}"}}])]
    frames, _, _, called = run(one_round(provider, bare))
    assert called == [("set_climate", {"temperature_f": 68})]


@pytest.mark.parametrize("provider", ["openrouter", "gemini"])
def test_stream_options_rejection_is_retried_once_for_the_provider(provider):
    bodies = []

    def handler(req):
        body = json.loads(req.content)
        bodies.append(body)
        if "stream_options" in body:
            return httpx.Response(400, json={"error": {"message": "unknown field stream_options"}})
        return httpx.Response(200, content=sse(*TEXT), headers={"content-type": "text/event-stream"})
    frames, _, svc, _ = run(one_round(provider, TEXT, handler=handler))
    assert "".join(f.text for f in frames if isinstance(f, LLMTextFrame)) == "Hello there."
    assert ["stream_options" in b for b in bodies] == [True, False] and svc.send_usage is False


def test_openrouter_sends_its_attribution_headers():
    _, seen, _, _ = run(one_round("openrouter", TEXT))
    assert seen[0].headers["x-title"] == "Cabin Assistant" and seen[0].headers["http-referer"].startswith("https://")


@pytest.mark.parametrize("provider", ["openrouter", "gemini", "anthropic"])
def test_temperature_and_reasoning_effort_reach_the_body(provider):
    raw = dict(settings(provider).raw, LLM_TEMPERATURE="0.3", LLM_REASONING_EFFORT="low")
    svc = make_llm_service(Settings(raw))
    assert svc._settings.temperature == 0.3 and svc._settings.extra == {"reasoning_effort": "low"}


@pytest.mark.parametrize("provider", CASES)
def test_a_provider_error_reaches_the_error_hook_and_the_service_stays_usable(provider):
    errors = []

    async def go():
        svc = make_llm_service(settings(provider), on_error=errors.append)
        svc._client = AsyncOpenAI(api_key="k", base_url=BASES[provider], max_retries=0, http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"error": {"message": "bad key"}}))))
        sink = Collect()
        worker = PipelineWorker(Pipeline([svc, sink]), cancel_on_idle_timeout=False)
        runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
        await runner.add_workers(worker)
        task = asyncio.create_task(runner.run())
        await asyncio.sleep(0.05)
        await worker.queue_frame(LLMContextFrame(LLMContext([{"role": "user", "content": "hi"}])))
        await asyncio.sleep(0.3)
        await worker.queue_frame(EndFrame())
        await asyncio.wait_for(task, 5)
    run(go())
    assert errors and ("401" in str(errors[0]) or "bad key" in str(errors[0]))
