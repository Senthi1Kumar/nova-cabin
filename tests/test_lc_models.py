import asyncio

from langchain_core.messages import AIMessage

from cabin.agents.lc import available
from cabin.agents.lc.models import chat_model
from cabin.config import Settings
from tests.lc_fakes import ScriptedChatModel

BASE = {"OPENROUTER_API_KEY": "k", "OPENROUTER_MODEL": "m-main"}


def test_available():
    assert available() is True


def test_role_model_overrides_main():
    cfg = Settings({**BASE, "RESEARCH_WORKER_MODEL": "m-w"})
    assert chat_model(cfg, "worker").model_name == "m-w"
    assert chat_model(cfg, "planner").model_name == "m-main"


def test_no_provider_returns_none():
    assert chat_model(Settings({}), "planner") is None


def test_fallback_needs_explicit_model():
    assert chat_model(Settings(BASE), "fallback") is None
    cfg = Settings({**BASE, "RESEARCH_FALLBACK_MODEL": "m-fb"})
    assert chat_model(cfg, "fallback").model_name == "m-fb"


def test_scripted_fake_returns_in_order():
    fake = ScriptedChatModel([AIMessage(content="a"), AIMessage(content="b")])
    assert fake.bind_tools([]) is fake
    out = [asyncio.run(fake.ainvoke("x")).content, asyncio.run(fake.ainvoke("y")).content]
    assert out == ["a", "b"] and len(fake.calls) == 2


def test_openrouter_uses_chatopenrouter():
    from langchain_openrouter import ChatOpenRouter

    m = chat_model(Settings(BASE), "planner")
    assert isinstance(m, ChatOpenRouter) and m.model_name == "m-main" and m.max_retries == 0
    assert m.request_timeout == 30000
    assert m.openrouter_api_key.get_secret_value() == "k"
    assert m.openrouter_api_base == "https://openrouter.ai/api/v1"
    assert m.reasoning is None


def test_reasoning_effort_carries_over():
    m = chat_model(Settings({**BASE, "LLM_REASONING_EFFORT": "low"}), "planner")
    assert m.reasoning == {"effort": "low"}


def test_falls_back_to_chatopenai_when_missing(monkeypatch):
    import sys

    from langchain_openai import ChatOpenAI

    monkeypatch.setitem(sys.modules, "langchain_openrouter", None)
    assert isinstance(chat_model(Settings(BASE), "planner"), ChatOpenAI)


def test_verifier_role_defaults_to_writer():
    cfg = Settings({**BASE, "RESEARCH_WRITER_MODEL": "m-w"})
    assert chat_model(cfg, "verifier").model_name == "m-w"
    cfg = Settings({**BASE, "RESEARCH_WRITER_MODEL": "m-w", "RESEARCH_VERIFIER_MODEL": "m-v"})
    assert chat_model(cfg, "verifier").model_name == "m-v"


def test_refusal_middleware():
    from langchain.agents.middleware import ModelRefusalMiddleware

    from cabin.agents.lc.models import refusal_middleware

    assert isinstance(refusal_middleware(), ModelRefusalMiddleware)


def test_reasoning_effort_applies_to_override_and_research_setting():
    cfg = Settings({**BASE, "LLM_REASONING_EFFORT": "low", "RESEARCH_WORKER_MODEL": "m-w"})
    assert chat_model(cfg, "worker").reasoning == {"effort": "low"}
    cfg = Settings({**BASE, "LLM_REASONING_EFFORT": "low", "RESEARCH_REASONING_EFFORT": "high"})
    assert chat_model(cfg, "planner").reasoning == {"effort": "high"}


def test_deep_research_model_wires_planner_writer_verifier_and_keeps_worker_fast():
    cfg = Settings({**BASE, "DEEP_RESEARCH_MODEL": "openai/gpt-6.1-terra"})
    assert chat_model(cfg, "research").model_name == "openai/gpt-6.1-terra"
    assert chat_model(cfg, "planner").model_name == "openai/gpt-6.1-terra"
    assert chat_model(cfg, "writer").model_name == "openai/gpt-6.1-terra"
    assert chat_model(cfg, "verifier").model_name == "openai/gpt-6.1-terra"
    assert chat_model(cfg, "worker").model_name == "m-main"

    cfg_override = Settings({
        **BASE,
        "DEEP_RESEARCH_MODEL": "openai/gpt-6.1-terra",
        "RESEARCH_PLANNER_MODEL": "m-p",
        "RESEARCH_WRITER_MODEL": "m-w",
        "RESEARCH_VERIFIER_MODEL": "m-v",
    })
    assert chat_model(cfg_override, "planner").model_name == "m-p"
    assert chat_model(cfg_override, "writer").model_name == "m-w"
    assert chat_model(cfg_override, "verifier").model_name == "m-v"
