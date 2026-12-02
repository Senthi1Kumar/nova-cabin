"""Chat model factory: one client per research role (ChatOpenRouter, else OpenAI-compatible)."""
from __future__ import annotations

from typing import Literal

from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk

from ...config import Settings
from ...guard import get_redactor, pii_enabled

Role = Literal[
    "planner",
    "worker",
    "writer",
    "verifier",
    "vision",
    "fallback",
    "coordinator",
    "subagent",
    "research",
]


def refusal_middleware():
    """Middleware that turns a model refusal block into ``ModelRefusalError``."""
    from langchain.agents.middleware import ModelRefusalMiddleware

    return ModelRefusalMiddleware()


def _redact_messages(messages: list) -> list:
    red = get_redactor()
    if not red.enabled:
        return messages
    out = []
    for m in messages:
        update: dict = {}
        if isinstance(m.content, str):
            update["content"] = red.redact(m.content)
        elif isinstance(m.content, list):
            update["content"] = red.redact_obj(m.content)
        calls = getattr(m, "tool_calls", None)
        if calls:
            update["tool_calls"] = [{**c, "args": red.redact_obj(c.get("args"))} for c in calls]
        out.append(m.model_copy(update=update) if update else m)
    return out


def _restore_generation(gen, red, restore_text=None) -> None:
    msg = gen.message
    if isinstance(msg.content, str):
        msg.content = (restore_text or red.restore)(msg.content)
    elif isinstance(msg.content, list):
        msg.content = red.restore_obj(msg.content)
    gen.text = msg.content if isinstance(msg.content, str) else red.restore(gen.text)
    for c in getattr(msg, "tool_calls", None) or []:
        c["args"] = red.restore_obj(c.get("args"))


def redacting(cls):
    """``cls`` (a chat model class) with every outgoing message redacted and every reply restored."""
    class Redacting(cls):
        def _generate(self, messages, *args, **kwargs):
            result = super()._generate(_redact_messages(messages), *args, **kwargs)
            red = get_redactor()
            if red.enabled:
                for g in result.generations:
                    _restore_generation(g, red)
            return result

        async def _agenerate(self, messages, *args, **kwargs):
            result = await super()._agenerate(_redact_messages(messages), *args, **kwargs)
            red = get_redactor()
            if red.enabled:
                for g in result.generations:
                    _restore_generation(g, red)
            return result

        def _stream(self, messages, *args, **kwargs):
            red = get_redactor()
            rs = red.stream_restorer()
            for chunk in super()._stream(_redact_messages(messages), *args, **kwargs):
                if red.enabled:
                    _restore_generation(chunk, red, rs)
                yield chunk
            if red.enabled and (tail := rs.flush()):
                yield ChatGenerationChunk(message=AIMessageChunk(content=tail))

        async def _astream(self, messages, *args, **kwargs):
            red = get_redactor()
            rs = red.stream_restorer()
            async for chunk in super()._astream(_redact_messages(messages), *args, **kwargs):
                if red.enabled:
                    _restore_generation(chunk, red, rs)
                yield chunk
            if red.enabled and (tail := rs.flush()):
                yield ChatGenerationChunk(message=AIMessageChunk(content=tail))

    Redacting.__name__ = Redacting.__qualname__ = cls.__name__
    return Redacting


_DEEP_ROLES = frozenset({"coordinator", "subagent", "research"})


def chat_model(cfg: Settings, role: Role):
    """The model for ``role``, or None when no provider is configured (or no fallback model is set)."""
    conf = cfg.llm()
    if conf is None:
        return None
    pii_enabled(cfg)
    prefix = "DEEP" if role in _DEEP_ROLES else "RESEARCH"
    override = cfg.get(f"{prefix}_{role.upper()}_MODEL")
    if not override and role == "fallback":
        override = cfg.get("DEEP_FALLBACK_MODEL")
    if role == "fallback" and not override:
        return None
    if role == "verifier" and not override:
        override = cfg.get("RESEARCH_WRITER_MODEL") or cfg.get("DEEP_RESEARCH_MODEL")
    if role in ("writer", "planner") and not override:
        override = cfg.get("DEEP_RESEARCH_MODEL")
    model = override or conf["model"]
    if role in _DEEP_ROLES:
        effort = cfg.get("DEEP_REASONING_EFFORT", "")
        effort = "" if str(effort).strip().lower() in ("off", "") else effort
    else:
        effort = cfg.get("RESEARCH_REASONING_EFFORT") or conf.get("reasoning_effort") or None
    sort_mode = (cfg.get("OPENROUTER_PROVIDER_SORT", "latency") or "").strip().lower()
    if conf.get("provider") == "openrouter":
        try:
            from langchain_openrouter import ChatOpenRouter
        except ImportError:
            ChatOpenRouter = None
        if ChatOpenRouter is not None:
            kwargs: dict = {"reasoning": {"effort": effort}} if effort else {}
            if sort_mode and sort_mode not in ("off", "none"):
                kwargs["openrouter_provider"] = {"sort": sort_mode}
            if conf.get("fallbacks"):
                kwargs["model_kwargs"] = {"models": [model, *[m for m in conf["fallbacks"] if m != model]]}
            return redacting(ChatOpenRouter)(model=model, api_key=conf["api_key"], base_url=conf["base_url"],
                                  timeout=30_000, max_retries=0, **kwargs)
    from langchain_openai import ChatOpenAI

    kwargs = {"reasoning_effort": effort} if effort else {}
    extra_body: dict = {}
    if conf.get("provider") == "openrouter" and conf.get("fallbacks"):
        extra_body["models"] = [model, *[m for m in conf["fallbacks"] if m != model]]
    if conf.get("provider") == "openrouter" and sort_mode and sort_mode not in ("off", "none"):
        extra_body["provider"] = {"sort": sort_mode}
    if extra_body:
        kwargs["extra_body"] = extra_body
    return redacting(ChatOpenAI)(base_url=conf["base_url"], api_key=conf["api_key"], model=model,
                      timeout=30, max_retries=0, **kwargs)
