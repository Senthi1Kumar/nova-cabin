"""Voice checkpoint: a background research job asks the driver one question and waits for a spoken reply."""
from __future__ import annotations

import asyncio
import logging
import re
import time

from cabin.payment import drive_reply, normalise

from .schemas import ResearchPlan, Subtopic

log = logging.getLogger("nova.agents.lc.checkpoint")

POLL_S = 0.1
WAIT_FACTOR = 3
MIN_SUBTOPICS = 3
MAX_SUBTOPICS = 5
_OK_RE = re.compile(r"^(no need|go ahead|that's fine|thats fine|sounds good)\b")
_EDIT_RE = re.compile(r"^(add|also|include|drop|skip|remove)\b")
_DROP_RE = re.compile(r"^(drop|skip|remove)\b")
_FILLER = {"the", "a", "an", "also", "add", "include", "please", "and", "on", "about", "of", "for", "to", "in"}
_LEAD_RE = re.compile(r"^((yes|yeah|yep|no|nope|ok|okay|sure|but)\b\s*)+")


def _edit_part(t: str) -> str:
    rest = _LEAD_RE.sub("", t).strip()
    return rest if _EDIT_RE.match(rest) else ""


def payment_busy(engine) -> bool:
    pay = getattr(engine, "payment", None)
    if pay is None:
        return False
    try:
        return pay.snapshot().get("stage") != "closed"
    except Exception:                                                # noqa: BLE001
        return False


def _shaped(text: str) -> bool:
    t = normalise(text)
    return bool(t) and (bool(_edit_part(t)) or drive_reply(text) is not None or bool(_OK_RE.match(t)))


def _content_words(text: str) -> list[str]:
    return [w for w in normalise(text).split() if w not in _FILLER]


def apply_reply(plan: ResearchPlan, text: str | None) -> tuple[ResearchPlan, str]:
    """Edit the plan from the driver's reply; returns (plan, planner hint)."""
    if not text or not text.strip():
        return plan, ""
    t = normalise(text)
    edit = _edit_part(t)
    if not edit and (drive_reply(text) is not None or _OK_RE.match(t)):
        return plan, ""
    if not edit:
        return plan, text.strip()
    t = edit
    m = _EDIT_RE.match(t)
    subs = list(plan.subtopics)
    if _DROP_RE.match(t):
        words = set(_content_words(t[m.end():]))
        target = _content_words(t[m.end():])
        best, score = None, 0
        for i, s in enumerate(subs):
            n = len(words & set(normalise(s.title).split()))
            if n > score:
                best, score = i, n
        label = " ".join(target) or text.strip()
        if best is None:
            return plan, text.strip()
        if len(subs) <= MIN_SUBTOPICS:
            return plan, f"de-emphasise {label}"
        del subs[best]
        return plan.model_copy(update={"subtopics": subs}), ""
    topic = " ".join(_content_words(t[m.end():]) if m.group(1) != "also" else _content_words(t))
    if not topic:
        return plan, text.strip()
    new = Subtopic(title=topic, queries=[topic])
    if len(subs) >= MAX_SUBTOPICS:
        subs[-1] = new
    else:
        subs.append(new)
    return plan.model_copy(update={"subtopics": subs}), ""


def _queued(jobs, text: str) -> bool:
    fn = getattr(jobs, "queued", None)
    return fn(text) if fn is not None else text in getattr(jobs, "_announce_q", [])


def _withdraw(jobs, text: str) -> None:
    fn = getattr(jobs, "withdraw", None)
    if fn is not None:
        fn(text)
        return
    q = getattr(jobs, "_announce_q", None)
    if q is not None and text in q:
        q.remove(text)


class CheckpointGate:
    def __init__(self, engine) -> None:
        self.engine = engine
        self._future: asyncio.Future | None = None
        self._armed = False
        self._registered = False

    async def _intercept(self, text: str) -> bool:
        fut = self._future
        if not self._armed or fut is None or fut.done() or not _shaped(text):
            return False
        fut.set_result(text)
        self._armed = False
        return True

    async def ask(self, question: str, timeout_s: float) -> str | None:
        jobs = getattr(self.engine, "agent_jobs", None)
        if jobs is None:
            log.debug("checkpoint skipped: no agent jobs")
            return None
        if self._future is not None and not self._future.done():
            return None
        if not self._registered:
            self.engine.intercepts.append(self._intercept)
            self._registered = True
        loop = asyncio.get_running_loop()
        cap = time.monotonic() + WAIT_FACTOR * timeout_s
        self._future = fut = loop.create_future()
        queued = False
        try:
            while payment_busy(self.engine):
                if time.monotonic() >= cap:
                    return None
                await asyncio.sleep(POLL_S)
            jobs._announce(question)
            queued = True
            if not _queued(jobs, question):
                log.debug("checkpoint skipped: announcement not queued")
                return None
            while _queued(jobs, question) or not jobs._idle():
                if time.monotonic() >= cap:
                    return None
                await asyncio.sleep(POLL_S)
            queued = False
            self._armed = True
            try:
                return await asyncio.wait_for(asyncio.shield(fut), timeout_s)
            except TimeoutError:
                return fut.result() if fut.done() and not fut.cancelled() else None
        finally:
            self._armed = False
            if queued:
                _withdraw(jobs, question)
            if not fut.done():
                fut.cancel()
            self._future = None
