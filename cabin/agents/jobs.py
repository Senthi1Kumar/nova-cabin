"""Background agent jobs on Pipecat workers.

A slow specialist (deep research) must not hold the driver's turn. The tool call hands the request to an
``AgentJobWorker`` over the Pipecat worker bus and returns at once; progress and the result come back to an
``AgentJobClient`` worker, which drives a ``job`` card on the screen and, once the engine is idle, one spoken
follow-up. Cancellation and the time budget are the bus's job cancellation and job timeout.

The runner starts on the first job, so a car that never runs one pays nothing.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlparse

from pipecat.pipeline.job_context import JobGroupParams, JobStatus
from pipecat.workers.base_worker import BaseWorker
from pipecat.workers.runner import WorkerRunner

from .base import AgentRequest, AgentResult

log = logging.getLogger("agents.jobs")

DEFAULT_JOB_TIMEOUT_S = 90.0
WORKER_NAME = "agent-jobs"
CLIENT_NAME = "agent-jobs-client"
BACKSTOP_S = 5.0                 # the bus timeout fires this long after the agent's own budget
SPOKEN_MAX = 320
APOLOGY = "Sorry, I couldn't finish looking into that."
STARTED_MESSAGE = "I'm looking into that now"
_URL = re.compile(r"https?://[^\s)\]>\"']+")


@dataclass
class Job:
    id: str
    agent: str
    request: str
    context: dict
    title: str
    status: str = "running"            # running | done | failed | cancelled
    progress: str = "Starting"
    summary: str = ""
    error: str = ""
    sources: list[str] = field(default_factory=list)
    bus_id: str = ""

    @property
    def finished(self) -> bool:
        return self.status != "running"


def _sources(data: dict) -> list[str]:
    out: list[str] = []
    for hit in (data or {}).get("searches") or []:
        if not isinstance(hit, dict):
            continue
        names = [str(r.get("source", "")) for r in hit.get("results") or [] if isinstance(r, dict)]
        names += [urlparse(u).netloc.removeprefix("www.") for u in _URL.findall(str(hit.get("text", "")))]
        if not names and hit.get("source"):
            names = [str(hit["source"])]
        for n in names:
            if n and n not in out:
                out.append(n)
    return out[:5]


class AgentJobWorker(BaseWorker):
    """Runs the requested agent; one handler task per job, so jobs overlap and cancel independently."""

    def __init__(self, jobs: "AgentJobs") -> None:
        super().__init__(WORKER_NAME)
        self.jobs = jobs

    async def on_job_request(self, message) -> None:
        payload = message.payload or {}
        job_id = message.job_id
        tag = {"job": payload.get("job")}
        agent = self.jobs.agent(str(payload.get("agent", "")))
        if agent is None:
            await self.send_job_response(job_id, {**tag, "error": "unknown agent"}, status=JobStatus.FAILED)
            return

        async def progress(text: str) -> None:
            await self.send_job_update(job_id, {**tag, "progress": text})

        budget = float(payload.get("budget_s") or DEFAULT_JOB_TIMEOUT_S)
        request = AgentRequest(str(payload.get("request", "")), dict(payload.get("context") or {}),
                               progress=progress, budget_s=budget)
        try:
            res = await agent.run(request, timeout_s=budget)
        except Exception as e:                                       # noqa: BLE001
            log.exception("agent job %s crashed", agent.name)
            await self.send_job_response(job_id, {**tag, "error": f"{type(e).__name__}"[:120]},
                                         status=JobStatus.ERROR)
            return
        body = {**tag, "ok": res.ok, "summary": res.summary, "error": res.error, "data": res.data}
        await self.send_job_response(job_id, body, status=JobStatus.COMPLETED if res.ok else JobStatus.FAILED)


class AgentJobClient(BaseWorker):
    """Requester side: turns bus updates and responses into job state."""

    def __init__(self, jobs: "AgentJobs") -> None:
        super().__init__(CLIENT_NAME)
        self.jobs = jobs
        self.cancel_reasons: dict[str, str] = {}

    async def cancel_job_group(self, job_id: str, *, reason: str | None = None) -> None:
        self.cancel_reasons[job_id] = reason or ""
        await super().cancel_job_group(job_id, reason=reason)

    async def on_job_update(self, message) -> None:
        self.jobs.on_update(message.job_id, message.update or {})

    async def on_job_response(self, message) -> None:
        self.jobs.on_response(message.job_id, str(message.status), message.response or {},
                              self.cancel_reasons.get(message.job_id, ""))


class AgentJobs:
    """Owns the worker runner, the live jobs and the queue of spoken follow-ups."""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.jobs: dict[str, Job] = {}
        self._bus_ids: dict[str, str] = {}
        self._runner: WorkerRunner | None = None
        self._runner_task: asyncio.Task | None = None
        self._client: AgentJobClient | None = None
        self._start_lock = asyncio.Lock()
        self._dispatches: set[asyncio.Task] = set()
        self._announce_q: list[str] = []
        self._drain_task: asyncio.Task | None = None
        self._speaking = False
        self._shown: dict | None = None            # the card on screen, from the engine's event stream
        self._closed = False
        self._install_tap()

    # ── configuration ────────────────────────────────────────
    @property
    def cfg(self):
        return self.engine.cfg

    @property
    def timeout_s(self) -> float:
        return max(1.0, self.cfg.num("AGENT_JOB_TIMEOUT_S", DEFAULT_JOB_TIMEOUT_S))

    def mode(self, agent_name: str) -> str:
        names = {n.strip().lower() for n in self.cfg.get("AGENT_JOB_AGENTS", "research").split(",") if n.strip()}
        return "job" if agent_name.lower() in names else "sync"

    def agent(self, name: str):
        registry = getattr(self.engine, "agents", None)
        return registry.get(name) if registry is not None else None

    # ── public API ───────────────────────────────────────────
    async def start(self, agent, request: AgentRequest) -> Job:
        """Register the job and its card, hand it to the worker in the background, and return at once."""
        job_id = uuid.uuid4().hex[:8]
        title = f"{agent.name.capitalize()}: {request.request.strip()[:60]}".strip()
        job = Job(job_id, agent.name, request.request, dict(request.context), title)
        self.jobs[job_id] = job
        task = asyncio.ensure_future(self._dispatch(job))
        self._dispatches.add(task)
        task.add_done_callback(self._dispatches.discard)
        return job

    async def cancel(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job is None or job.finished or self._client is None or not job.bus_id:
            return False
        await self._client.cancel_job_group(job.bus_id, reason="cancelled")
        return True

    async def close(self) -> None:
        """App stop: cancel every running job and stop the workers."""
        self._closed = True
        for t in list(self._dispatches):
            t.cancel()
        for job in list(self.jobs.values()):
            if not job.finished and self._client is not None and job.bus_id:
                with contextlib.suppress(Exception):
                    await self._client.cancel_job_group(job.bus_id, reason="shutdown")
        if self._drain_task is not None:
            self._drain_task.cancel()
        runner, task = self._runner, self._runner_task
        self._runner = self._runner_task = None
        if runner is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(runner.cancel("shutdown"), 2)
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, 3)
        for job in self.jobs.values():
            if not job.finished:
                job.status, job.progress = "cancelled", "Cancelled"
        await asyncio.gather(*self._dispatches, return_exceptions=True)

    # ── bus plumbing ─────────────────────────────────────────
    async def _ensure_runner(self) -> AgentJobClient:
        async with self._start_lock:
            if self._client is None:
                runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
                client = AgentJobClient(self)
                await runner.add_workers(AgentJobWorker(self), client)
                self._runner = runner
                self._runner_task = asyncio.ensure_future(runner.run(auto_end=False))
                self._client = client
            return self._client

    async def _dispatch(self, job: Job) -> None:
        try:
            client = await self._ensure_runner()
            budget = self.timeout_s
            group = await client.create_job_group_and_request_job(
                [WORKER_NAME],
                params=JobGroupParams(
                    name=job.agent, label=job.title, timeout=budget + BACKSTOP_S, cancel_on_error=False,
                    payload={"job": job.id, "agent": job.agent, "request": job.request,
                             "context": job.context, "budget_s": budget}))
            job.bus_id = group.job_id
            self._bus_ids[group.job_id] = job.id
        except asyncio.CancelledError:
            raise
        except Exception as e:                                       # noqa: BLE001
            log.warning("could not start agent job %s: %s", job.id, type(e).__name__)
            self._fail(job, f"{type(e).__name__}")

    def _lookup(self, bus_id: str, body: dict) -> Job | None:
        return self.jobs.get(str(body.get("job") or "")) or self.jobs.get(self._bus_ids.get(bus_id, ""))

    def on_update(self, bus_id: str, update: dict) -> None:
        job = self._lookup(bus_id, update)
        text = str(update.get("progress") or "").strip()
        if job is None or job.finished or not text:
            return
        job.progress = text[:120]
        self._show(job)

    def on_response(self, bus_id: str, status: str, response: dict, cancel_reason: str) -> None:
        job = self._lookup(bus_id, response)
        if job is None or job.finished:
            return
        if status == JobStatus.COMPLETED:
            job.summary = str(response.get("summary") or "").strip()
            job.sources = _sources(response.get("data") or {})
            job.status, job.progress = "done", "Done"
            self._show(job)
            self._announce(self._spoken(job))
        elif status == JobStatus.CANCELLED and cancel_reason in ("cancelled", "shutdown"):
            job.status, job.progress = "cancelled", "Cancelled"
            self._show(job)
        else:
            reason = "timeout" if cancel_reason == "timeout" else str(response.get("error") or status)
            self._fail(job, reason)

    def _fail(self, job: Job, reason: str) -> None:
        if job.finished:
            return
        job.status, job.error, job.progress = "failed", reason, "Failed"
        self._show(job)
        self._announce(APOLOGY)

    # ── card ─────────────────────────────────────────────────
    def card(self, job: Job) -> dict:
        rows: list[dict] = []
        if job.status == "running":
            # The QML card shows rows, sources and actions but not title/subtitle, so progress is a row.
            rows.append({"icon": "pulse", "label": job.title, "value": job.progress or "Working"})
        elif job.status == "done" and job.summary:
            rows.append({"icon": "globe", "label": "Summary", "value": job.summary})
        elif job.status == "failed":
            rows.append({"icon": "globe", "label": "Problem", "value": job.error or "failed"})
        card = {"kind": "job", "job_id": job.id, "title": job.title, "subtitle": job.progress,
                "status": job.status, "hero": None, "rows": rows, "sources": list(job.sources), "actions": []}
        if job.status == "running":
            card["actions"] = [{"key": "job_cancel", "text": "Cancel", "icon": "close",
                                "payload": {"job_id": job.id}}]
        return card

    def _may_show(self, job: Job) -> bool:
        """A card of another kind on screen (a checkout, a place) is never replaced; another job's card
        only gives way to a finished job."""
        shown = self._shown
        if shown is None:
            return True
        if shown.get("kind") != "job":
            return False
        return shown.get("job_id") == job.id or job.finished

    def _show(self, job: Job) -> None:
        if not self._may_show(job):
            return
        card = self.card(job)
        self.engine.last_card = card
        self.engine.emit("card", card)

    # ── spoken follow-up ─────────────────────────────────────
    @staticmethod
    def _spoken(job: Job) -> str:
        text = job.summary or "I found something."
        if len(text) > SPOKEN_MAX:
            cut = text[:SPOKEN_MAX]
            end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
            text = cut[:end + 1] if end > 80 else cut.rstrip() + "…"
        return f"Here's what I found. {text}"

    def _announce(self, text: str) -> None:
        if not self.cfg.flag("AGENT_JOB_ANNOUNCE", True) or self._closed:
            return
        self._announce_q.append(text)
        self._kick()

    def _install_tap(self) -> None:
        def tap(kind: str, value: object) -> None:
            if kind == "card":
                self._shown = value if isinstance(value, dict) else None
            elif kind == "state" and value == "idle" and self._announce_q:
                self._kick()
        taps = getattr(self.engine, "event_taps", None)
        if taps is not None:
            taps.append(tap)

    def _idle(self) -> bool:
        eng = self.engine
        if getattr(eng, "state", "idle") != "idle" or self._speaking:
            return False
        pay = getattr(eng, "payment", None)
        return getattr(pay, "co", None) is None                       # never talk over a checkout

    def _kick(self) -> None:
        if self._drain_task is not None and not self._drain_task.done():
            return
        try:
            self._drain_task = asyncio.get_running_loop().create_task(self._drain())
        except RuntimeError:
            pass

    async def _drain(self) -> None:
        while self._announce_q and self._idle() and not self._closed:
            text = self._announce_q.pop(0)
            self._speaking = True
            eng = self.engine
            try:
                eng.emit("reply", text)
                q: asyncio.Queue = asyncio.Queue()
                q.put_nowait(text)
                q.put_nowait(None)
                await eng._speak_loop(q)
                if getattr(eng, "messages", None) is not None:
                    eng.messages.append({"role": "assistant", "content": text})
            except asyncio.CancelledError:
                raise
            except Exception:                                        # noqa: BLE001
                log.exception("agent job follow-up failed")
            finally:
                self._speaking = False
                if getattr(eng, "state", "") == "speaking":
                    eng._set_state("idle", "")


def make_job_tool_result(job: Job) -> dict:
    return {"status": "started", "job_id": job.id, "agent": job.agent, "message": STARTED_MESSAGE,
            "instruction": "Tell the driver in one short sentence that you are looking into it. "
                           "Do not answer the question yet; the result is announced when it is ready."}


__all__ = ["AgentJobs", "AgentJobWorker", "AgentJobClient", "Job", "AgentResult", "make_job_tool_result"]
