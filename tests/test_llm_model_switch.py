"""The Models page changes LLM_MODEL in memory; the next request on each LLM path asks for the new model."""
import asyncio
import json

import httpx

from cabin.config import Settings
from cabin.llm import ChatClient
from cabin.pipeline.llm_service import CabinOpenRouterLLMService, make_llm_service

OR = {"OPENROUTER_API_KEY": "k", "OPENROUTER_MODEL": "primary/model", "LLM_MODEL": "first/model"}
SSE = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'


def _legacy(cfg, seen):
    def handler(req):
        seen.append(json.loads(req.content)["model"])
        return httpx.Response(200, content=SSE)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ChatClient(http, cfg.llm(), cfg=cfg)


async def _ask(client):
    return [ev async for ev in client.stream([{"role": "user", "content": "hi"}])]


def test_legacy_client_uses_the_model_set_after_startup():
    cfg, seen = Settings(dict(OR)), []
    client = _legacy(cfg, seen)

    async def go():
        await _ask(client)
        cfg.set("LLM_MODEL", "second/model")
        await _ask(client)
        cfg.set("LLM_MODEL", None)
        await _ask(client)
    asyncio.run(go())
    assert seen == ["first/model", "second/model", "primary/model"]
    assert client.model == "primary/model"


def test_legacy_client_without_settings_keeps_its_model():
    http = httpx.AsyncClient()
    c = ChatClient(http, {"provider": "openai", "label": "X", "base_url": "http://x", "api_key": "k", "model": "m"})
    assert c.model == "m"


def test_pipecat_service_asks_for_the_model_set_after_startup():
    cfg = Settings(dict(OR))
    svc = make_llm_service(cfg)
    ctx = {"messages": [{"role": "user", "content": "hi"}]}
    assert isinstance(svc, CabinOpenRouterLLMService)
    assert svc.build_chat_completion_params(dict(ctx))["model"] == "first/model"
    cfg.set("LLM_MODEL", "second/model")
    params = svc.build_chat_completion_params(dict(ctx))
    assert params["model"] == "second/model"
    assert params["extra_body"]["models"][0] == "second/model"
    assert params["extra_body"]["models"][1:] == cfg.llm()["fallbacks"]


def test_fallbacks_stay_on_both_paths():
    cfg = Settings({**OR, "LLM_FALLBACK_MODELS": "a/b, c/d"})
    cfg.set("LLM_MODEL", "second/model")
    svc = make_llm_service(cfg)
    params = svc.build_chat_completion_params({"messages": [{"role": "user", "content": "hi"}]})
    assert params["extra_body"]["models"] == ["second/model", "a/b", "c/d"]


def test_pipecat_metrics_follow_the_new_model():
    cfg = Settings(dict(OR))
    svc = make_llm_service(cfg)
    ctx = {"messages": [{"role": "user", "content": "hi"}]}
    svc.build_chat_completion_params(dict(ctx))
    assert svc._metrics._core_metrics_data.model == "first/model"
    cfg.set("LLM_MODEL", "second/model")
    svc.build_chat_completion_params(dict(ctx))
    assert svc._metrics._core_metrics_data.model == "second/model"
