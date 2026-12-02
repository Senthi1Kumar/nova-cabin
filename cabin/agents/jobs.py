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
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlparse

from pipecat.pipeline.job_context import JobGroupParams, JobStatus
from pipecat.workers.base_worker import BaseWorker
from pipecat.workers.runner import WorkerRunner

from ..orchestration.delivery import DeliveryCoordinator
from .base import AgentRequest, AgentResult

log = logging.getLogger("agents.jobs")

DEFAULT_JOB_TIMEOUT_S = 90.0
WORKER_NAME = "agent-jobs"
CLIENT_NAME = "agent-jobs-client"
BACKSTOP_S = 5.0                 # the bus timeout fires this long after the agent's own budget
SPOKEN_MAX = 320
LAST_BRIEF_TTL_S = 1800.0        # how long the brain is told which brief is the latest
APOLOGY = "Sorry, I couldn't finish looking into that."
WORKSPACE_AGENT = "workspace"
WORKSPACE_CANCELLED = "Okay, cancelled."
WORKSPACE_FAILED = "That didn't work."
STARTED_MESSAGE = "I'm looking into that now"
BRIEF_READY_TOAST = "Brief ready. Say “open the brief”."
_URL = re.compile(r"https?://[^\s)\]>\"']+")


_PROGRESS_FIXED = frozenset({
    "Starting", "Searching", "Reading pages", "Mapping site", "Crawling site", "Delegated research",
    "Searching the web", "Falling back to a quick search", "Writing the summary", "Checking what I already have",
    "Planning", "Plan set", "Waiting for you", "Updating the plan", "Checking sources", "Writing the brief",
})
_PROGRESS_COUNTED = re.compile(r"(?:Researching|Search) \d{1,3} of \d{1,3}(?: done)?")


def _safe_progress(text: str) -> str:
    """Progress for the brain's system line: only known fixed phrases, else a neutral word."""
    return text if text in _PROGRESS_FIXED or _PROGRESS_COUNTED.fullmatch(text) else "working"


def _plain(text: str) -> str:
    return " ".join(re.sub(r'["\r\n]', " ", str(text)).split())[:80]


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
    brief: dict = field(default_factory=dict)
    cancel_requested: bool = False
    topics: list[dict] = field(default_factory=list)   # [{title, state: done | active | waiting | not_covered | dropped}]
    credits: str = ""
    question: str = ""                                 # the checkpoint question while the gate waits
    result: dict = field(default_factory=dict)         # structured result of a finished job, minus the brief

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


def _brief_sources(brief: dict, limit: int | None = 5) -> list[str]:
    out: list[str] = []
    for src in brief.get("sources") or []:
        host = urlparse(str(src.get("url", "") if isinstance(src, dict) else "")).netloc.removeprefix("www.")
        if host and host not in out:
            out.append(host)
    return out if limit is None else out[:limit]


class AgentJobWorker(BaseWorker):
    """Runs the requested agent; one handler task per job, so jobs overlap and cancel independently."""

    def __init__(self, jobs: AgentJobs) -> None:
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

        async def update(fields: dict) -> None:
            await self.send_job_update(job_id, {**tag, "data": fields})

        budget = float(payload.get("budget_s") or DEFAULT_JOB_TIMEOUT_S)
        request = AgentRequest(str(payload.get("request", "")), dict(payload.get("context") or {}),
                               progress=progress, budget_s=budget, update=update)
        try:
            res = await agent.run(request, timeout_s=budget)
        except Exception as e:
            log.exception("agent job %s crashed", agent.name)
            await self.send_job_response(job_id, {**tag, "error": f"{type(e).__name__}"[:120]},
                                         status=JobStatus.ERROR)
            return
        body = {**tag, "ok": res.ok, "summary": res.summary, "error": res.error, "data": res.data}
        await self.send_job_response(job_id, body, status=JobStatus.COMPLETED if res.ok else JobStatus.FAILED)


class AgentJobClient(BaseWorker):
    """Requester side: turns bus updates and responses into job state."""

    def __init__(self, jobs: AgentJobs) -> None:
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
        self.delivery = DeliveryCoordinator(engine)
        self._shown: dict | None = None            # the card on screen, from the engine's event stream
        self._closed = False
        self._line = ""                            # the "Running ..." / "Last brief" lines in engine.system_extra
        self._done_line = ""                       # completed brief summary line kept separate for test parity
        self._last_brief: tuple[str, str, float] | None = None
        self._recent_done: list[tuple[str, str, str, str, float]] = []
        self._briefs: dict[str, dict] = {}          # last five finished briefs, oldest first
        self._held_done: str = ""                   # a finished job whose done card was refused while another card was up
        self.on_finish: list = []                   # callables ``fn(job)`` run once a job leaves the running state
        self.brief_extra = None                     # optional ``fn(job_id) -> dict`` merged into the opened brief
        self._install_tap()

    # ── configuration ────────────────────────────────────────
    @property
    def cfg(self):
        return self.engine.cfg

    @property
    def timeout_s(self) -> float:
        return max(1.0, self.cfg.num("AGENT_JOB_TIMEOUT_S", DEFAULT_JOB_TIMEOUT_S))

    def mode(self, agent_name: str) -> str:
        default_agents = "research,deep" if self.cfg.get("AGENT_HARNESS", "legacy").strip().lower() == "deep" else "research"
        names = {n.strip().lower() for n in self.cfg.get("AGENT_JOB_AGENTS", default_agents).split(",") if n.strip()}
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
        self._refresh_line()
        task = asyncio.ensure_future(self._dispatch(job))
        self._dispatches.add(task)
        task.add_done_callback(self._dispatches.discard)
        return job

    async def cancel(self, job_id: str) -> bool:
        if self._held_done == job_id:
            self._held_done = ""
        self.delivery.drop_job(job_id)
        job = self.jobs.get(job_id)
        if job is None or job.finished or self._client is None or not job.bus_id:
            return False
        job.cancel_requested = True
        await self._client.cancel_job_group(job.bus_id, reason="cancelled")
        return True

    def steer_status(self, job_id: str, instruction: str) -> str:
        """Queue a mid-run change for a running job: queued | too_late | not_ready | not_found."""
        job = self.jobs.get(job_id)
        if job is None or job.finished or job.cancel_requested or not instruction.strip():
            return "not_found"
        run = (getattr(self.engine, "_research_runs", None) or {}).get(job_id)
        if run is not None:
            return "queued" if run.steer(instruction.strip()) else "too_late"
        agent = self.agent(job.agent)
        steer_fn = getattr(agent, "steer", None) if agent is not None else None
        if callable(steer_fn):
            return "queued" if steer_fn(job_id, instruction.strip()) else "too_late"
        return "not_ready"

    async def steer(self, job_id: str, instruction: str) -> bool:
        return self.steer_status(job_id, instruction) == "queued"

    async def close(self) -> None:
        """App stop: cancel every running job and stop the workers."""
        self._closed = True
        self._held_done = ""
        for t in list(self._dispatches):
            t.cancel()
        for job in list(self.jobs.values()):
            if not job.finished and self._client is not None and job.bus_id:
                with contextlib.suppress(Exception):
                    await self._client.cancel_job_group(job.bus_id, reason="shutdown")
        self.delivery.close()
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
        self._refresh_line()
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
            agent = self.agent(job.agent)
            budget = (agent.job_budget_s(self.cfg) if agent is not None else None) or self.timeout_s
            group = await client.create_job_group_and_request_job(
                [WORKER_NAME],
                params=JobGroupParams(
                    name=job.agent, label=job.title, timeout=budget + BACKSTOP_S, cancel_on_error=False,
                    payload={"job": job.id, "agent": job.agent, "request": job.request,
                             "context": {**job.context, "job_id": job.id}, "budget_s": budget}))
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
        if job is None or job.finished:
            return
        data = update.get("data")
        if isinstance(data, dict):
            self._apply_data(job, data)
        text = str(update.get("progress") or "").strip()
        if not text and not isinstance(data, dict):
            return
        if text:
            job.progress = text[:120]
        self._refresh_line()
        self._show(job)

    @staticmethod
    def _apply_data(job: Job, data: dict) -> None:
        topics = data.get("topics")
        if isinstance(topics, list):
            job.topics = [{"title": str(t.get("title", ""))[:80], "state": str(t.get("state", "waiting"))}
                          for t in topics if isinstance(t, dict) and t.get("title")]
        if "credits" in data:
            job.credits = str(data.get("credits") or "")[:40]
        if "question" in data:
            job.question = str(data.get("question") or "")[:300]

    def on_response(self, bus_id: str, status: str, response: dict, cancel_reason: str) -> None:
        job = self._lookup(bus_id, response)
        if job is None or job.finished:
            return
        if job.cancel_requested:
            job.status, job.progress = "cancelled", "Cancelled"
            self._refresh_line()
            self._show(job)
            self._finished(job)
            return
        if status == JobStatus.COMPLETED:
            job.summary = str(response.get("summary") or "").strip()
            data = response.get("data") or {}
            if isinstance(data, dict):
                job.result = {k: v for k, v in data.items() if k != "brief"}
            brief = data.get("brief")
            job.brief = brief if isinstance(brief, dict) else {}
            if job.brief:
                self.remember_brief(job)
            job.sources = (_brief_sources(job.brief) or _sources(data)) if job.brief else _sources(data)
            job.status, job.progress, job.question = "done", "Done", ""
            if job.agent in ("research", "deep"):
                title = " ".join(re.sub(r'["\r\n]', " ", str(job.brief.get("title") or job.title)).split())[:80]
                if job.brief and job.sources:
                    self._last_brief = (job.id, title, time.monotonic())
                excerpt = _plain(job.brief.get("overview") or job.summary)[:160]
                self._recent_done = [r for r in self._recent_done if r[0] != job.id]
                self._recent_done.append((job.id, job.agent, title, excerpt, time.monotonic()))
                self._recent_done = self._recent_done[-5:]
            self._refresh_line()
            self._show(job)
            self._announce(self._spoken(job), job.id)
            self._finished(job)
        elif status == JobStatus.CANCELLED and cancel_reason in ("cancelled", "shutdown"):
            job.status, job.progress = "cancelled", "Cancelled"
            self._refresh_line()
            self._show(job)
            self._finished(job)
        else:
            reason = "timeout" if cancel_reason == "timeout" else str(response.get("error") or status)
            self._fail(job, reason)

    def _fail(self, job: Job, reason: str) -> None:
        if job.finished:
            return
        if job.agent == WORKSPACE_AGENT:
            self._fail_workspace(job, reason)
            return
        job.status, job.error, job.progress = "failed", reason, "Failed"
        self._refresh_line()
        self._show(job)
        self._announce(APOLOGY, job.id)
        self._finished(job)

    def _fail_workspace(self, job: Job, reason: str) -> None:
        """A Workspace job's error is already a sentence for the driver; a decline leaves no card behind."""
        sentence = reason if " " in reason.strip() else WORKSPACE_FAILED
        job.error, job.progress = sentence, "Failed"
        if sentence == WORKSPACE_CANCELLED:
            job.status, job.progress = "cancelled", "Cancelled"
            self._refresh_line()
        else:
            job.status = "failed"
            self._refresh_line()
            self._show(job)
            self._announce(sentence, job.id)
        self._finished(job)

    def _finished(self, job: Job) -> None:
        for fn in tuple(self.on_finish):
            try:
                fn(job)
            except Exception:
                log.warning("job finish listener failed", exc_info=True)

    def _refresh_line(self) -> None:
        """Keep system lines listing running and recently completed research/deep briefs so the brain never guesses."""
        extra = getattr(self.engine, "system_extra", None)
        if extra is None:
            return
        now = time.monotonic()
        running = [j for j in self.jobs.values() if not j.finished]
        lines = [f'Running {j.agent}: {j.id} "{_plain(j.title)}" ({_safe_progress(j.progress)})' for j in running]
        last = self._last_brief
        if last is not None and now - last[2] <= LAST_BRIEF_TTL_S:
            lines.append(f'Last brief: {last[0]} "{last[1]}"')
        line = "\n".join(lines)
        if line != self._line:
            if self._line and self._line in extra:
                extra.remove(self._line)
            self._line = line
            if line:
                extra.append(line)

        done_lines = []
        for jid, agent, title, excerpt, ts in self._recent_done:
            if now - ts <= LAST_BRIEF_TTL_S:
                detail = f" — {excerpt}" if excerpt else ""
                done_lines.append(
                    f'Completed {agent} brief (ready to discuss or save via agent_workspace with brief_job="{jid}"): '
                    f'{jid} "{title}"{detail}'
                )
        done_line = "\n".join(done_lines)
        if done_line != self._done_line:
            if self._done_line and self._done_line in extra:
                extra.remove(self._done_line)
            self._done_line = done_line
            if done_line:
                extra.append(done_line)

    # ── card ─────────────────────────────────────────────────
    def card(self, job: Job) -> dict:
        rows: list[dict] = []
        if job.status == "running":
            # The QML card shows rows, sources and actions but not title/subtitle, so progress is a row.
            rows.append({"icon": "pulse", "label": job.title, "value": job.progress or "Working"})
        elif job.status == "done" and job.brief:
            return self._done_card(job)
        elif job.status == "done" and job.summary:
            rows.append({"icon": "globe", "label": "Summary", "value": job.summary})
        elif job.status == "failed":
            rows.append({"icon": "globe", "label": "Problem", "value": job.error or "failed"})
        card = {"kind": "job", "job_id": job.id, "title": job.title, "subtitle": job.progress,
                "status": job.status, "state": job.status, "hero": None, "rows": rows,
                "sources": list(job.sources), "actions": []}
        if job.status == "running":
            card["question"] = job.question
            card["topics"] = [dict(t) for t in job.topics]
            card["credits"] = job.credits
            if job.question:
                card["say"] = self._say_chips(job)
            card["actions"] = [{"key": "job_cancel", "text": "Cancel research" if job.agent == "research" else "Cancel",
                                "icon": "close", "payload": {"job_id": job.id}}]
        elif job.status == "done" and isinstance(job.result.get("actions"), list):
            card["actions"] = [dict(a) for a in job.result["actions"] if isinstance(a, dict)]
        return card

    @staticmethod
    def _say_chips(job: Job) -> list[str]:
        chips = ["also check dealers"]
        live = [t for t in job.topics if t.get("state") not in ("dropped", "not_covered")]
        if live:
            chips.append(f"drop {live[-1]['title'].lower()}")
        chips.append("sounds good")
        return chips

    @staticmethod
    def _cut(text: str, limit: int = 60) -> str:
        text = " ".join(str(text).split())
        if len(text) <= limit:
            return text
        room = text[:limit - 1]
        if text[limit - 1] != " " and " " in room:
            room = room[:room.rindex(" ")]
        return room.rstrip(" ,;:.") + "…"

    def _done_card(self, job: Job) -> dict:
        brief = job.brief
        counts = {"confirmed": 0, "single": 0, "conflicting": 0, "unverified": 0}
        rows: list[dict] = []
        for sec in brief.get("sections") or []:
            if not isinstance(sec, dict):
                continue
            claims = [c for c in sec.get("claims") or [] if isinstance(c, dict)]
            for c in claims:
                key = "single" if c.get("status") == "single_source" else c.get("status")
                if key in counts:
                    counts[key] += 1
            if len(rows) < 4 and sec.get("heading"):
                first = str(claims[0].get("text", "")) if claims else str((sec.get("bullets") or [""])[0])
                row = {"icon": "globe", "label": str(sec["heading"]), "value": self._cut(first), "tint": ""}
                if any(c.get("status") == "conflicting" for c in claims):
                    row["tint"] = "action"
                rows.append(row)
        domains = _brief_sources(brief, limit=None)
        sources = domains[:4] + ([f"+{len(domains) - 4}"] if len(domains) > 4 else [])
        payload = {"job_id": job.id}
        phone = {**payload, "title": str(brief.get("title") or job.title),
                 "spoken": str(brief.get("spoken") or brief.get("overview") or "")}
        actions = [{"key": "open_brief", "text": "Open brief", "icon": "flag", "payload": payload, "primary": True},
                   {"key": "follow_up", "text": "Ask a follow-up", "icon": "mic", "payload": payload},
                   {"key": "send_to_phone", "text": "Send to phone", "icon": "phone", "payload": phone}]
        return {"kind": "job", "state": "done", "status": "done", "job_id": job.id,
                "title": str(brief.get("title") or job.title), "subtitle": job.progress, "hero": None,
                "counts": counts, "rows": rows, "sources": sources, "actions": actions}

    def remember_brief(self, job: Job) -> None:
        """Keep the last five finished briefs so Open brief still works after the job leaves the live map."""
        if not job.brief:
            return
        self._briefs.pop(job.id, None)
        self._briefs[job.id] = dict(job.brief)
        while len(self._briefs) > 5:
            self._briefs.pop(next(iter(self._briefs)))

    def brief_for(self, job_id: str) -> dict | None:
        found = self._briefs.get(job_id)
        if found:
            return found
        job = self.jobs.get(job_id)
        if job is not None and job.brief:
            return job.brief
        return None

    def latest_brief_id(self) -> str:
        return next(reversed(self._briefs), "")

    def open_brief(self, job_id: str = "") -> bool:
        """Put a finished brief on screen; an empty id means the latest. False when there is none."""
        job_id = job_id or self.latest_brief_id()
        brief = self.brief_for(job_id) if job_id else None
        if not brief:
            return False
        if self._held_done == job_id:
            self._held_done = ""
        data = {**brief, "job_id": job_id}
        if self.brief_extra is not None:
            data.update(self.brief_extra(job_id))
        self.engine.emit("brief", data)
        return True

    def _hold_done(self, job: Job) -> None:
        if self._held_done == job.id:
            return
        self._held_done = job.id
        self.engine.emit("toast", BRIEF_READY_TOAST)

    def _release_held(self) -> None:
        job = self.jobs.get(self._held_done)
        if job is None or self._shown is not None or getattr(self.engine, "state", "idle") != "idle":
            return
        self._held_done = ""
        self._show(job)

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
            if job.status == "done" and job.brief and job.agent in ("research", "deep"):
                self._hold_done(job)
            return
        card = self.card(job)
        self.engine.last_card = card
        self.engine.emit("card", card)

    # ── spoken follow-up ─────────────────────────────────────
    @staticmethod
    def _spoken(job: Job) -> str:
        if getattr(job, "agent", "") == WORKSPACE_AGENT and job.summary:
            return job.summary
        brief = job.brief or {}
        text = brief.get("spoken") or brief.get("overview") or job.summary or "I found something."
        if len(text) > SPOKEN_MAX:
            cut = text[:SPOKEN_MAX]
            end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
            text = cut[:end + 1] if end > 80 else cut.rstrip() + "…"
        return f"Here's what I found. {text}"

    def _announce(self, text: str, job_id: str = "") -> None:
        if not self.cfg.flag("AGENT_JOB_ANNOUNCE", True) or self._closed:
            return
        self.delivery.enqueue(text, job_id=job_id, should_coalesce=False)

    @property
    def _drain_task(self) -> asyncio.Task | None:
        return self.delivery._drain_task

    @property
    def _speaking(self) -> bool:
        return self.delivery.is_speaking

    @property
    def _announce_q(self):
        return _PendingQueueView(self.delivery)

    def queued(self, text: str) -> bool:
        return self.delivery.queued(text)

    def withdraw(self, text: str) -> bool:
        return self.delivery.withdraw(text)

    def _install_tap(self) -> None:
        def tap(kind: str, value: object) -> None:
            if kind == "card":
                self._shown = value if isinstance(value, dict) else None
                if self._shown is None and self._held_done:
                    self._later(self._release_held)
            elif kind == "state" and value == "idle":
                if self.delivery._drain_task is None or self.delivery._drain_task.done():
                    if any(it.state == "pending" for it in self.delivery.items):
                        self._kick()
                if self._held_done:
                    self._later(self._release_held)
        taps = getattr(self.engine, "event_taps", None)
        if taps is not None:
            taps.append(tap)

    @staticmethod
    def _later(fn) -> None:
        try:
            asyncio.get_running_loop().call_soon(fn)
        except RuntimeError:
            pass

    def _idle(self) -> bool:
        return self.delivery.can_deliver()

    def _kick(self) -> None:
        self.delivery.kick(wait_coalesce=False)

    def stop_speaking(self) -> bool:
        """Cut the job announcement being spoken; queued announcements stay queued. True when one was cut."""
        return self.delivery.stop_speaking()


class _PendingQueueView(list):
    """List-compatible view over pending DeliveryCoordinator items for legacy tests."""

    def __init__(self, delivery: DeliveryCoordinator) -> None:
        super().__init__(delivery.pending_pairs())
        self._delivery = delivery

    def extend(self, iterable) -> None:
        items = list(iterable)
        self._delivery.extend_pairs(items)
        super().extend(items)

    def append(self, item) -> None:
        self._delivery.extend_pairs([item])
        super().append(item)


def make_job_tool_result(job: Job) -> dict:
    return {"status": "started", "job_id": job.id, "agent": job.agent, "message": STARTED_MESSAGE,
            "instruction": "Tell the driver in one short sentence that you are looking into it. "
                           "Do not answer the question yet; the result is announced when it is ready."}


__all__ = ["AgentJobClient", "AgentJobWorker", "AgentJobs", "AgentResult", "Job", "make_job_tool_result"]
