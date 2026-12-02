"""Test doubles for LangChain models."""
from __future__ import annotations

from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field


class ScriptedChatModel(BaseChatModel):
    """Returns the scripted ``AIMessage`` objects in order; records the messages of every call."""

    script: list[AIMessage] = Field(default_factory=list)
    calls: list[list[Any]] = Field(default_factory=list)

    def __init__(self, script: list[AIMessage] | None = None, **kw: Any) -> None:
        super().__init__(script=list(script or []), **kw)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, *, tool_choice: Any = None, **kwargs: Any):
        return self

    def _next(self, messages: list[Any]) -> ChatResult:
        self.calls.append(list(messages))
        if not self.script:
            raise RuntimeError("ScriptedChatModel: script exhausted")
        return ChatResult(generations=[ChatGeneration(message=self.script.pop(0))])

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._next(messages)

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._next(messages)
