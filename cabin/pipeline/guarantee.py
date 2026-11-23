"""Tool-call guarantee and the "can't do that" check as a stage right after the model.

    CabinLLMService -> ToolGuarantee -> TurnTap -> LLMTextProcessor -> ...

The engine loop holds a round's text back when the request needs a tool (``needs``, from the planner) until it
knows whether the model called one. This stage does the same with frames:

* a round that starts with nothing run yet and ``needs`` set is held: its ``LLMTextFrame`` s are kept here;
* the round's end says what happened. ``LLMFullResponseEndFrame.had_tool_calls`` is stamped by the LLM service
  from the calls it ran, so the answer does not depend on how frames overtake each other (``FunctionCallsStartedFrame``
  is a system frame and can arrive ahead of the text before it). A call means the held text is released, as one
  frame, ahead of the end frame;
* no call, first time: the text is dropped, ``NUDGE`` goes into the hint and the model runs again (an
  ``LLMRunFrame`` pushed upstream; the system message is rebuilt on every inference). The round's end frame
  carries ``retry`` so the turn tap does not close the turn behind it;
* no call, second time: the request's rules call (``rules_call``) runs through the LLM service's own call path
  (``run_function_calls``, so the aggregator, the tool runner and the next round see an ordinary call), spoken
  as ``LET_ME_TRY`` first when the text said "can't"; with no rule that maps it, ``ASK_PLACE`` (or the held text
  when it was not a refusal) is the answer.

The same stage vets the first sentence of a reply to a request a rules call maps (``vet_sentence``, shared with
the engine loop): while no tool has run, a "can't do that" is replaced by ``LET_ME_TRY`` and the rest of the
reply is dropped; the rules call then runs when the round ends without one. Only that first sentence is held
back for it, and the speech stages wait for a whole first sentence anyway.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from pipecat.frames.frames import (DataFrame, Frame, FunctionCallInProgressFrame, FunctionCallResultFrame,
                                   InterruptionFrame, LLMFullResponseEndFrame, LLMFullResponseStartFrame, LLMRunFrame,
                                   LLMTextFrame, TTSSpeakFrame)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.llm_service import FunctionCallFromLLM

from ..brain.guarantee import ASK_PLACE, LET_ME_TRY, NUDGE, cant_first, rules_call, tool_names, vet_sentence
from ..brain.sentences import split_sentences

log = logging.getLogger("pipeline.guarantee")


@dataclass
class FirstTokenFrame(DataFrame):
    """The model's first token of a round arrived while its text is held; the turn tap takes it, nothing else sees it."""


class ToolGuarantee(FrameProcessor):
    def __init__(self, turn, **kwargs) -> None:
        super().__init__(**kwargs)
        self._turn = turn
        self.begin("", False)

    # ── per turn ─────────────────────────────────────────────────
    def begin(self, text: str, needs: bool) -> None:
        """A turn starts: whether it needs a tool, and the call the rules would make for it."""
        turn = self._turn
        self.needs = bool(needs)
        self.cant_call = rules_call(text, tool_names(turn.e.tools.schemas)) if text else None
        self.nudged = self.forced = False
        self.cant = False                    # the reply's first sentence said "can't": the rest of the round is dropped
        self.first = True                    # the first sentence has not been vetted yet
        self._ran = False                    # a tool ran in an earlier round (a round's own calls run alongside its text)
        self._reset_round(False)

    def _reset_round(self, held: bool) -> None:
        self._held_round = held              # this round's text waits for the end of the round
        self._held = ""
        self._buf = ""                       # the first sentence of a vetted reply, still being written
        self._noted = False

    @property
    def _vetting(self) -> bool:
        return self.cant_call is not None and self.first and not self._ran

    def _seen(self, call) -> bool:
        planner = self._turn.e.planner
        return bool(planner and planner.seen(*call))

    # ── frames ───────────────────────────────────────────────────
    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if direction != FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return
        try:
            if isinstance(frame, LLMFullResponseStartFrame):
                self._ran = bool(getattr(frame, "after_tools", False))
                self._reset_round(self.needs and not self._ran and not self.forced)
            elif isinstance(frame, LLMTextFrame):
                await self._text(frame)
                return
            elif isinstance(frame, (FunctionCallInProgressFrame, FunctionCallResultFrame)):
                await self._release()                    # a call arrived in order behind the text: the text goes first
            elif isinstance(frame, LLMFullResponseEndFrame):
                await self._round_end(frame)
                return
            elif isinstance(frame, InterruptionFrame):
                self._reset_round(False)
        except Exception:                                            # noqa: BLE001
            log.exception("tool guarantee failed")
        await self.push_frame(frame, direction)

    async def _text(self, frame: LLMTextFrame) -> None:
        withheld = self._held_round or self._vetting or self._buf
        if withheld and not self._noted:
            self._noted = True
            await self.push_frame(FirstTokenFrame())
        if self._held_round:
            self._held += frame.text
        elif withheld:
            await self._feed(frame.text)
        else:
            self._turn.wrote(frame.text)
            await self.push_frame(frame)

    async def _out(self, text: str) -> None:
        if text:
            self._turn.wrote(text)
            await self.push_frame(LLMTextFrame(text))

    async def _feed(self, text: str) -> None:
        """Text on its way out: while the first sentence is still to be vetted it is kept until it is whole."""
        if self.cant:
            return
        if not self._vetting:
            await self._out(self._buf + text)
            self._buf = ""
            return
        self._buf += text
        sentences, _rest = split_sentences(self._buf)
        if not sentences:
            return
        spoken, self.cant, self.first = vet_sentence(
            sentences[0], cant=False, first=self.first, outcomes=self._ran,
            cant_call=self.cant_call, seen=self._seen)
        raw, self._buf = self._buf, ""
        await self._out(f"{spoken} " if self.cant else raw)

    async def _release(self) -> None:
        if self._held_round:
            text, self._held, self._held_round = self._held, "", False
            await self._feed(text)

    async def _flush_tail(self) -> None:
        """The reply's last, unfinished piece goes out unvetted (the engine loop speaks it too) unless the reply was dropped."""
        tail, self._buf = self._buf, ""
        if tail.strip() and not self.cant:
            await self._out(tail)

    async def _end(self, frame: LLMFullResponseEndFrame, retry: bool = False) -> None:
        frame.retry = retry
        await self.push_frame(frame)

    async def _round_end(self, frame: LLMFullResponseEndFrame) -> None:
        turn = self._turn
        called = bool(getattr(frame, "had_tool_calls", False))
        if self.nudged and NUDGE in turn.hint:
            turn.hint = turn.hint.replace(NUDGE, "").strip()
        if turn.llm.deadline_hit:                                    # a cut-off round: the turn tap speaks the merged answer
            self._reset_round(False)
            await self._end(frame)
            return
        if self._held_round:
            held = self._held
            if called or getattr(frame, "last_round", False):
                await self._release()
            else:
                await self._unanswered(frame, held)
                return
        await self._flush_tail()
        retry = False
        if self.cant and not called and self.cant_call and not self.forced and not self._ran:
            self.forced = retry = True
        if called or retry:
            self.cant, self.first = False, False
        self._reset_round(False)
        await self._end(frame, retry)
        if retry:
            await self._force(self.cant_call)

    async def _unanswered(self, frame: LLMFullResponseEndFrame, held: str) -> None:
        """A held round ended without a call."""
        turn = self._turn
        refusal = cant_first(held)
        self._reset_round(False)
        if not self.nudged:
            self.nudged = True
            turn.hint = (turn.hint + "\n" + NUDGE).strip()
            log.info("tool-call guarantee: no tool call, nudging")
            await self._end(frame, retry=True)
            await self.push_frame(LLMRunFrame(), FrameDirection.UPSTREAM)
            return
        self.forced = True
        if self.cant_call:
            log.info("tool-call guarantee: rules path %s", self.cant_call[0])
            if refusal or not held.strip():
                await self.push_frame(TTSSpeakFrame(LET_ME_TRY, append_to_context=False))
            await self._end(frame, retry=True)
            await self._force(self.cant_call)
            return
        await self._out(ASK_PLACE if refusal or not held.strip() else held)
        await self._end(frame)

    async def _force(self, call: tuple[str, dict]) -> None:
        """Run the rules call as if the model had made it; the result starts the next round."""
        name, args = call
        await self._turn.llm.run_function_calls([FunctionCallFromLLM(
            context=self._turn.context, tool_call_id="rules-guarantee", function_name=name, arguments=args)])


__all__ = ["FirstTokenFrame", "ToolGuarantee"]
