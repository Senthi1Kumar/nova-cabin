"""The cabin LLM step as a Pipecat service.

    make_llm_service(Settings) -> an OpenAI-compatible ``LLMService`` (OpenRouter, OpenAI or a compatible
    base URL, Groq, xAI, Gemini and Claude through their OpenAI-compatible endpoints) with the behaviours the
    stock services lack:

* the system message is rebuilt from a callable on every inference (time, GPS, battery, plugin lines);
* a provider that rejects ``stream_options`` gets one retry without it and is remembered;
* the end of each model round says whether the round called tools (``had_tool_calls``) and whether it was the
  last one the cap allows (``last_round``), so a stage downstream knows the turn's end without watching the tool
  frames;
* the start of each round says whether a tool had already run this turn (``after_tools``, from ``tools_ran``),
  read when the round begins, before its own calls can run;
* a round cap: from the ``tool_cap``-th inference of a turn on, no tools are offered (``inference_count`` is
  reset by the turn);
* a turn deadline (``deadline``, a monotonic time): a round that is still streaming when it passes ends there, and
  a round that would start after it gets an empty stream and no provider call; ``deadline_hit`` says so, and any
  tool call the cut round had begun is dropped;
* usage is requested only from providers that accept ``stream_options`` (Claude's endpoint does not, so its
  rounds record no token counts, as on the engine loop);
* streamed tool-call chunks that lack ``index`` or ``id``, or carry several calls in one chunk, are
  rewritten into the one-call-per-chunk, indexed form Pipecat's parser reads.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable

import httpx
from openai import BadRequestError
from pipecat.frames.frames import LLMFullResponseEndFrame, LLMFullResponseStartFrame
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.services.openrouter.llm import OpenRouterLLMService

from ..config import Settings

log = logging.getLogger("pipeline.llm")

SystemFactory = Callable[[], dict]
ErrorHook = Callable[[BaseException], None]

CONNECT_TIMEOUT_S = 10.0
READ_TIMEOUT_S = 60.0


def rejects_stream_options(error: BaseException) -> bool:
    text = str(error)
    return getattr(error, "status_code", None) == 400 and ("stream_options" in text or "include_usage" in text)


class _CallIndex:
    """Which call a tool-call fragment belongs to, for providers that leave out ``index``."""

    def __init__(self) -> None:
        self.by_id: dict[str, int] = {}
        self.ids: dict[int, str] = {}
        self.count = 0
        self.last = -1

    def resolve(self, index: int | None, call_id: str | None) -> int:
        if index is None:
            if call_id and call_id in self.by_id:
                index = self.by_id[call_id]
            elif call_id or self.count == 0:
                index = self.count
            else:
                index = self.last                           # a continuation joins the call in progress
        if call_id:
            self.by_id.setdefault(call_id, index)
            self.ids.setdefault(index, call_id)
        if index >= self.count:
            self.count = index + 1
        self.last = index
        return index


def normalise_tool_calls(chunk, state: _CallIndex) -> list:
    """One chunk in, one or more chunks out, each with at most one indexed, identified tool call."""
    choices = getattr(chunk, "choices", None) or []
    if not choices or not getattr(choices[0], "delta", None):
        return [chunk]
    calls = getattr(choices[0].delta, "tool_calls", None)
    if not calls:
        return [chunk]
    out = []
    for call in calls:
        i = state.resolve(getattr(call, "index", None), getattr(call, "id", None))
        call.index = i
        fn = getattr(call, "function", None)
        if fn is not None and getattr(fn, "name", None) and not getattr(call, "id", None):
            # Pipecat takes the id from the fragment that carries the name, so a name fragment must have one
            call.id = state.ids.setdefault(i, f"call_{i}")
        piece = chunk.model_copy(deep=False) if len(calls) > 1 else chunk
        if piece is not chunk:
            piece.choices = [choices[0].model_copy(deep=False), *choices[1:]]
            piece.choices[0].delta = choices[0].delta.model_copy(deep=False)
        piece.choices[0].delta.tool_calls = [call]
        out.append(piece)
    return out


class _NormalisedStream:
    """The provider's chunk stream with tool calls normalised; closes the provider stream with it."""

    def __init__(self, stream, deadline: float | None = None, on_deadline: Callable[[], None] | None = None) -> None:
        self._stream = stream
        self._deadline = deadline
        self._on_deadline = on_deadline

    def __aiter__(self) -> AsyncIterator:
        return self._iter()

    async def _iter(self):
        state = _CallIndex()
        if self._stream is None:
            return
        it = self._stream.__aiter__()
        while True:
            try:
                if self._deadline is None:
                    chunk = await it.__anext__()
                else:
                    chunk = await asyncio.wait_for(it.__anext__(), max(0.0, self._deadline - time.monotonic()))
            except StopAsyncIteration:
                return
            except TimeoutError:
                if self._deadline is None or time.monotonic() < self._deadline:
                    raise
                if self._on_deadline is not None:
                    self._on_deadline()
                return
            for piece in normalise_tool_calls(chunk, state):
                yield piece

    async def close(self) -> None:
        closer = getattr(self._stream, "close", None) or getattr(self._stream, "aclose", None)
        if closer is not None:
            await closer()


class CabinLLMMixin:
    """Cabin behaviour for any Pipecat OpenAI-compatible service class it is mixed into."""

    def __init__(self, *args, system: SystemFactory | None = None, on_error: ErrorHook | None = None,
                 send_usage: bool = True, **kwargs) -> None:
        self._system_factory = system
        self.on_error = on_error
        self.send_usage = send_usage
        self.usage_cost = 0.0
        self.inference_count = 0
        self.tool_cap: int | None = None
        self.deadline: float | None = None
        self.deadline_hit = False
        self.tools_ran: Callable[[], bool] | None = None
        self._round_called = False
        super().__init__(*args, **kwargs)

    def create_client(self, *args, **kwargs):
        client = super().create_client(*args, **kwargs)
        return client.with_options(timeout=httpx.Timeout(READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S), max_retries=0)

    def build_chat_completion_params(self, params_from_context) -> dict:
        params = super().build_chat_completion_params(params_from_context)
        if not self.send_usage:
            params.pop("stream_options", None)
        if self.tool_cap is not None and self.inference_count >= self.tool_cap:
            params.pop("tools", None)
            params.pop("tool_choice", None)
        if self._system_factory is not None:
            messages = list(params.get("messages") or [])
            system = self._system_factory()
            if messages and isinstance(messages[0], dict) and messages[0].get("role") == "system":
                messages[0] = system
            else:
                messages.insert(0, system)
            params["messages"] = messages
        return params

    def _hit_deadline(self) -> None:
        self.deadline_hit = True

    async def run_function_calls(self, function_calls):
        if self.deadline_hit:
            return                                                   # a call the cut round had only begun
        if function_calls:
            self._round_called = True
        await super().run_function_calls(function_calls)

    async def push_frame(self, frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
        if isinstance(frame, LLMFullResponseStartFrame):
            self._round_called = False
            frame.after_tools = bool(self.tools_ran()) if self.tools_ran is not None else False
        elif isinstance(frame, LLMFullResponseEndFrame):
            frame.had_tool_calls = self._round_called
            frame.last_round = self.tool_cap is not None and self.inference_count >= self.tool_cap
        await super().push_frame(frame, direction)

    async def get_chat_completions(self, context):
        self.inference_count += 1
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self.deadline_hit = True
            return _NormalisedStream(None)
        try:
            stream = await super().get_chat_completions(context)
        except BadRequestError as e:
            if not (self.send_usage and rejects_stream_options(e)):
                raise
            log.info("provider rejected stream_options; retrying without it")
            self.send_usage = False
            stream = await super().get_chat_completions(context)
        return _NormalisedStream(stream, self.deadline, self._hit_deadline)

    def _token_usage(self, usage):
        self.usage_cost = float(getattr(usage, "cost", None) or 0.0)
        for name in ("prompt_tokens", "completion_tokens"):          # some providers leave counts out
            if getattr(usage, name, None) is None:
                setattr(usage, name, 0)
        if getattr(usage, "total_tokens", None) is None:
            usage.total_tokens = usage.prompt_tokens + usage.completion_tokens
        return super()._token_usage(usage)

    async def push_error(self, error_msg: str, exception=None, *args, **kwargs):
        if self.on_error is not None:
            try:
                self.on_error(exception if exception is not None else RuntimeError(error_msg))
            except Exception:                                        # noqa: BLE001
                log.exception("llm error hook failed")
        await super().push_error(error_msg, exception, *args, **kwargs)
        await self.set_usable(True)                                  # one failed turn must not retire the service


class CabinLLMService(CabinLLMMixin, OpenAILLMService):
    """OpenAI and any OpenAI-compatible base URL."""


class CabinOpenRouterLLMService(CabinLLMMixin, OpenRouterLLMService):
    pass


def _groq():
    from pipecat.services.groq.llm import GroqLLMService
    return type("CabinGroqLLMService", (CabinLLMMixin, GroqLLMService), {})


def _xai():
    from pipecat.services.xai.llm import GrokLLMService
    return type("CabinGrokLLMService", (CabinLLMMixin, GrokLLMService), {})


# Gemini and Claude go through their OpenAI-compatible endpoints, not Pipecat's native services: those need the
# ``google-genai`` and ``anthropic`` packages (not dependencies of the cabin app) and build the request, the
# system prompt, the tool list and the stream in their own code, so the per-inference system swap, the tool cap
# and the turn deadline above would each have to be written a second and third time.
NO_STREAM_OPTIONS = frozenset({"anthropic"})


def make_llm_service(cfg: Settings, *, system: SystemFactory | None = None, on_error: ErrorHook | None = None):
    """The Pipecat service for ``Settings.llm()``; None when no provider has a key.

    Raises ``NotImplementedError`` for a provider this pipeline does not drive (the caller keeps the engine loop)."""
    conf = cfg.llm()
    if conf is None:
        return None
    provider = conf["provider"]
    kwargs: dict = {"system": system, "on_error": on_error, "api_key": conf["api_key"]}
    if provider == "openrouter":
        cls = CabinOpenRouterLLMService
        kwargs["default_headers"] = {"HTTP-Referer": "https://elevatics.ai/cabin-assistant", "X-Title": "Cabin Assistant"}
    elif provider in ("openai", "gemini", "anthropic"):
        cls = CabinLLMService
        kwargs["send_usage"] = provider not in NO_STREAM_OPTIONS
    elif provider == "groq":
        cls = _groq()
    elif provider == "xai":
        cls = _xai()
    else:
        raise NotImplementedError(f"LLM_PIPELINE=pipecat does not drive {provider!r} yet")
    kwargs["base_url"] = conf["base_url"]
    fields: dict = {}
    if conf.get("model"):
        fields["model"] = conf["model"]
    if conf.get("temperature"):
        fields["temperature"] = float(conf["temperature"])
    if conf.get("reasoning_effort"):
        fields["extra"] = {"reasoning_effort": conf["reasoning_effort"]}
    kwargs["settings"] = cls.Settings(**fields)
    return cls(**kwargs)


__all__ = ["CabinLLMMixin", "CabinLLMService", "CabinOpenRouterLLMService", "make_llm_service",
           "normalise_tool_calls", "rejects_stream_options"]
