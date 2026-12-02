"""Save a research brief to Google Drive or draft it by email, as a Workspace job.

The brief sheet's buttons (``brief_save_drive``, ``brief_email_me``, ``brief_open_drive``) and the spoken intents
all land here. Each save or email runs as an ``AgentJobs`` job for the ``workspace`` agent, which calls the fixed
``Workspace`` functions; those ask the driver for a spoken or tapped yes before anything leaves the car. The
outcome is kept per brief and pushed to the sheet as ``brief_state``.

The Google account used is the driver profile's. Nothing here reads Workspace content back.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import logging
import re
from urllib.parse import urlparse

from ..agents.base import Agent, AgentRequest, AgentResult
from ..agents.jobs import WORKSPACE_AGENT, WORKSPACE_CANCELLED, WORKSPACE_FAILED, Job
from ..agents.research import build_brief_from_hits
from ..orchestration.context import resolve_active_pid
from .account import GoogleError
from .mcp_http import McpError
from .workspace import Declined

log = logging.getLogger("google.briefsave")

CONNECT_FIRST = "Connect Google in your profile first."
RECONNECT_EMAIL = "Reconnect Google to enable email."
NO_BRIEF = "There's no brief to use yet. Ask me to research something first."
NO_DOC = "I haven't saved a brief to Drive yet."
BRIEF_GONE = "That brief isn't available."
BUSY = "That is already in progress."
TIMED_OUT = "Google didn't answer in time."
JOB_BUDGET_S = 90.0

_LEAD = r"(?:(?:okay|ok|hey nova|nova) )?(?:please )?(?:(?:can|could) you )?(?:please )?"
SAVE_RE = re.compile(
    rf"^{_LEAD}save (?:it|this|that|the brief|this brief|the latest brief|my brief|the research|this research|"
    r"my research|that research|the deep research|this deep research|my deep research) "
    r"(?:to|in|into|on) (?:my )?(?:google )?drive(?: please)?$"
)
EMAIL_RE = re.compile(
    rf"^{_LEAD}(?:email (?:me )?(?:it|this|that|the brief|this brief|the research|this research)(?: to me)?|"
    r"(?:save|draft) (?:it|this|that|the brief|this brief|the latest brief|my brief|the research|this research|"
    r"my research|that research|the deep research|this deep research|my deep research)?\s*"
    r"(?:as (?:a )?(?:gmail )?draft(?: (?:e?mail|message))?|in (?:my )?gmail(?: drafts)?))"
    r"(?: please)?$"
)
OPEN_RE = re.compile(
    rf"^{_LEAD}open (?:it|that|the doc|the document) (?:in|on) (?:my )?(?:google )?drive(?: please)?$"
)

_STATUS = {"confirmed": "Confirmed", "single_source": "Single source", "conflicting": "Disagree",
           "unverified": "Unverified"}


def _line(text: object) -> str:
    return " ".join(str(text or "").split())


def render_brief(brief: dict) -> str:
    """Plain text: headline, overview, deduplicated section claims with status tags, questions, then sources."""
    out: list[str] = [_line(brief.get("title")) or "Brief", ""]
    overview = _line(brief.get("overview") or brief.get("spoken"))
    if overview:
        out += [overview, ""]
    seen_lines: set[str] = set()
    for sec in brief.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        heading = _line(sec.get("heading"))
        sec_lines: list[str] = []
        for c in sec.get("claims") or []:
            if not isinstance(c, dict) or not _line(c.get("text")):
                continue
            claim_line = _line(c["text"])
            key = claim_line.lower()[:120]
            if key in seen_lines:
                continue
            seen_lines.add(key)
            tag = _STATUS.get(str(c.get("status") or "single_source"), "Single source")
            hosts = _claim_hosts(c)
            sec_lines.append(f"- [{tag}] {claim_line}" + (f" ({', '.join(hosts)})" if hosts else ""))
        for b in sec.get("bullets") or []:
            bullet_line = _line(b)
            if not bullet_line:
                continue
            key = bullet_line.lower()[:120]
            if key in seen_lines:
                continue
            seen_lines.add(key)
            sec_lines.append(f"- {bullet_line}")
        if sec_lines:
            if heading:
                out.append(heading)
            out.extend(sec_lines)
            out.append("")
    questions = [_line(q) for q in brief.get("questions_to_ask") or [] if _line(q)]
    if questions:
        out += ["Questions to ask"] + [f"- {q}" for q in questions] + [""]
    sources = []
    for s in brief.get("sources") or []:
        url = _line(s.get("url") if isinstance(s, dict) else s)
        if url:
            name = _line(s.get("title")) if isinstance(s, dict) else ""
            sources.append(f"- {name}: {url}" if name else f"- {url}")
    if sources:
        out += ["Sources"] + sources
    return "\n".join(out).rstrip() + "\n"


def _claim_hosts(claim: dict) -> list[str]:
    hosts: list[str] = []
    for s in claim.get("sources") or []:
        host = urlparse(str(s.get("url", "") if isinstance(s, dict) else "")).netloc.removeprefix("www.")
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def render_brief_html(brief: dict) -> str:
    """Gemini-style structured HTML report for native Google Docs import via ``contentMimeType='text/html'``.

    Deduplicates findings globally and uses an executive section index table so claims are never repeated.
    """
    title = _line(brief.get("title")) or "Research Brief"
    overview = _line(brief.get("overview") or brief.get("spoken"))
    sources = brief.get("sources") or []
    today = dt.date.today().isoformat()

    parts: list[str] = [
        "<!DOCTYPE html><html><head><meta charset='utf-8'>",
        f"<title>{html.escape(title)}</title></head>",
        "<body style='font-family:Arial,sans-serif;line-height:1.5;color:#1f2937;'>",
        f"<h1>{html.escape(title)}</h1>",
        f"<p style='color:#6b7280;font-size:11pt;'>Nova Deep Research &middot; {today} &middot; {len(sources)} sources</p>",
    ]
    if overview:
        parts.extend([
            "<div style='background:#f3f4f6;border-left:4px solid #2563eb;padding:12px 16px;margin:12px 0;'>",
            "<h2>Executive Summary</h2>",
            f"<p>{html.escape(overview)}</p></div>",
        ])

    summary_rows: list[str] = []
    sections_html: list[str] = []
    seen_lines: set[str] = set()
    for sec in brief.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        heading = _line(sec.get("heading"))
        bullets_html: list[str] = []
        sec_hosts: list[str] = []
        sec_statuses: set[str] = set()
        for c in sec.get("claims") or []:
            if not isinstance(c, dict) or not _line(c.get("text")):
                continue
            claim_text = _line(c["text"])
            key = claim_text.lower()[:120]
            if key in seen_lines:
                continue
            seen_lines.add(key)
            tag = _STATUS.get(str(c.get("status") or "single_source"), "Single source")
            sec_statuses.add(tag)
            hosts = _claim_hosts(c)
            for h in hosts:
                if h not in sec_hosts:
                    sec_hosts.append(h)
            host_str = ", ".join(hosts)
            line_text = f"[{tag}] {claim_text}" + (f" ({host_str})" if host_str else "")
            bullets_html.append(f"<li>{html.escape(line_text)}</li>")
        for b in sec.get("bullets") or []:
            bullet_text = _line(b)
            if not bullet_text:
                continue
            key = bullet_text.lower()[:120]
            if key in seen_lines:
                continue
            seen_lines.add(key)
            bullets_html.append(f"<li>{html.escape(bullet_text)}</li>")
        if bullets_html:
            status_label = "Confirmed" if "Confirmed" in sec_statuses else (
                "Disagree" if "Disagree" in sec_statuses else "Single source"
            )
            summary_rows.append(
                f"<tr><td>{html.escape(heading or 'General')}</td>"
                f"<td><b>{html.escape(status_label)}</b></td>"
                f"<td>{len(bullets_html)}</td>"
                f"<td>{html.escape(', '.join(sec_hosts) or '—')}</td></tr>"
            )
            if heading:
                sections_html.append(f"<h2>{html.escape(heading)}</h2>")
            sections_html.append("<ul>" + "".join(bullets_html) + "</ul>")

    if summary_rows:
        parts.extend([
            "<h2>Key Findings Summary</h2>",
            "<table border='1' cellpadding='6' cellspacing='0' style='border-collapse:collapse;width:100%;'>",
            "<tr><th>Section</th><th>Status</th><th>Findings</th><th>Sources</th></tr>",
            "".join(summary_rows),
            "</table>",
        ])

    parts.extend(sections_html)

    questions = [_line(q) for q in brief.get("questions_to_ask") or [] if _line(q)]
    if questions:
        parts.append("<h2>Questions to Ask</h2><ul>" + "".join(f"<li>{html.escape(q)}</li>" for q in questions) + "</ul>")

    src_items: list[str] = []
    for s in sources:
        url = _line(s.get("url") if isinstance(s, dict) else s)
        if not url:
            continue
        name = _line(s.get("title")) if isinstance(s, dict) else ""
        safe_url = html.escape(url, quote=True)
        label = html.escape(name or url)
        src_items.append(
            f"<li><a href='{safe_url}'>{label}</a> — {html.escape(url)}</li>"
            if name else f"<li><a href='{safe_url}'>{safe_url}</a></li>"
        )
    if src_items:
        parts.append("<h2>Sources</h2><ol>" + "".join(src_items) + "</ol>")

    parts.append("</body></html>")
    return "\n".join(parts)


def driver_profile(engine) -> str | None:
    """The person profile with the driver role, or None."""
    sheet = getattr(engine, "driver_sheet", None)
    profiles = getattr(sheet, "profiles", None)
    if profiles is None:
        return None
    return next((str(p["id"]) for p in profiles.all() if p.get("role") == "driver"), None)


def _resolve_save_pid(engine) -> str | None:
    """Resolve active driver profile id while still returning None if a profile list exists without a driver."""
    pid = driver_profile(engine)
    if pid:
        return pid
    resolved = resolve_active_pid(engine)
    if resolved != "driver":
        return resolved
    sheet = getattr(engine, "driver_sheet", None)
    if getattr(sheet, "profiles", None) is not None:
        return None
    return resolved


class WorkspaceAgent(Agent):
    """Runs one Workspace action for a finished brief. Fixed code: no model call."""

    description = (
        "Saves the latest or named completed research brief to Google Drive as a structured Doc, or creates a Gmail draft "
        "(use foreground read tools like gmail_inbox_read / drive_files_read / calendar_agenda_read to read existing items). "
        "Pass context.op ('save_drive' or 'email_me') and optional context.brief_job (or context.job_id; "
        "omit to use the most recent completed research brief)."
    )

    def __init__(self, engine) -> None:
        super().__init__(WORKSPACE_AGENT, engine)

    def job_budget_s(self, cfg) -> float | None:
        return JOB_BUDGET_S

    async def run(self, request: AgentRequest, timeout_s: float | None = None) -> AgentResult:
        budget = JOB_BUDGET_S if timeout_s is None else timeout_s
        try:
            data, summary = await asyncio.wait_for(self.execute(request), budget)
        except TimeoutError:
            return AgentResult(self.name, False, error=TIMED_OUT)
        except asyncio.CancelledError:
            raise
        except Declined:
            return AgentResult(self.name, False, error=WORKSPACE_CANCELLED)
        except (GoogleError, McpError) as e:
            return AgentResult(self.name, False, error=str(e))
        except Exception:
            log.exception("workspace action failed")
            return AgentResult(self.name, False, error=WORKSPACE_FAILED)
        return AgentResult(self.name, True, data=data, summary=summary)

    @staticmethod
    def _infer_op(ctx: dict, request_text: str) -> str:
        op = str(ctx.get("op") or "").strip().lower()
        if op in ("save_drive", "email_me"):
            return op
        hint = f"{ctx.get('destination') or ''} {request_text}".lower()
        if any(w in hint for w in ("email", "gmail", "mail")):
            return "email_me"
        if any(w in hint for w in ("drive", "doc", "save", "export")):
            return "save_drive"
        return ""

    @staticmethod
    def _fallback_brief_from_job(job: Job) -> dict | None:
        if not job.finished:
            return None
        summary = str(job.summary or "").strip()
        if not summary:
            return None
        return build_brief_from_hits(job.title or job.request, summary, [])

    async def execute(self, request: AgentRequest) -> tuple[dict, str]:
        ctx = request.context
        engine = self.engine
        jobs = engine.agent_jobs
        brief_id = str(ctx.get("brief_job") or ctx.get("job_id") or "").strip() or jobs.latest_brief_id()
        brief = jobs.brief_for(brief_id) if brief_id else None
        if not brief and brief_id and (job := jobs.jobs.get(brief_id)) is not None:
            if not job.finished:
                raise GoogleError("That research is still running. I'll let you know as soon as it finishes.")
            brief = self._fallback_brief_from_job(job)
        if not brief:
            raise GoogleError(BRIEF_GONE if brief_id else NO_BRIEF)
        pid = str(ctx.get("pid") or "").strip() or _resolve_save_pid(engine) or ""
        op = self._infer_op(ctx, request.request)
        google = getattr(engine, "google", None)
        if op in ("save_drive", "email_me") and google is not None:
            svc = "drive" if op == "save_drive" else "gmail"
            svc_fn = getattr(google, "service_enabled", None)
            if callable(svc_fn):
                if not pid or not svc_fn(pid, svc):
                    raise GoogleError(
                        "Connect Google Drive in Driver -> Apps first."
                        if svc == "drive" else "Connect Gmail in Driver -> Apps first."
                    )
            elif not pid or not google.status(pid)["connected"]:
                raise GoogleError(CONNECT_FIRST)
        title = _line(brief.get("title")) or "Research brief"
        text = render_brief(brief)
        ws = engine.workspace
        broker = getattr(getattr(engine, "orchestrator", None), "broker", None)
        if op == "save_drive":
            out = await ws.save_doc(pid, title, text, html=render_brief_html(brief), broker=broker)
            actions = [{"key": "brief_open_drive", "text": "Open in Drive", "icon": "share", "primary": True,
                        "payload": {"job_id": brief_id}}] if out["url"] else []
            bw = getattr(engine, "brief_workspace", None)
            if bw is not None:
                bw._set(brief_id, "drive", state="saved", url=out["url"], error="")
            return ({"id": out["id"], "url": out["url"], "title": title, "brief_job": brief_id, "actions": actions},
                    "Saved to Drive.")
        if op == "email_me":
            email = google.status(pid)["email"] if google is not None else ""
            if not email:
                raise GoogleError(RECONNECT_EMAIL)
            out = await ws.draft_email(pid, email, title, text, broker=broker)
            bw = getattr(engine, "brief_workspace", None)
            if bw is not None:
                bw._set(brief_id, "email", state="saved", error="")
            return {"id": out["id"], "url": out["url"], "brief_job": brief_id}, "Email draft created."
        raise GoogleError(WORKSPACE_FAILED)


class BriefWorkspace:
    """Per-brief Save to Drive and Email me state, the three action handlers and the voice intents."""

    def __init__(self, engine, jobs) -> None:
        self.engine = engine
        self.jobs = jobs
        self.state: dict[str, dict] = {}
        jobs.on_finish.append(self._finished)
        jobs.brief_extra = self.extra
        handlers = getattr(engine, "action_handlers", None)
        if handlers is not None:
            handlers["brief_save_drive"] = self.save_action
            handlers["brief_email_me"] = self.email_action
            handlers["brief_open_drive"] = self.open_action
        intercepts = getattr(engine, "intercepts", None)
        if intercepts is not None:
            intercepts.append(self.intercept)

    # ── state shown on the sheet ──
    def _entry(self, brief_id: str) -> dict:
        return self.state.setdefault(brief_id, {"drive": {"state": "idle", "url": "", "error": ""},
                                                "email": {"state": "idle", "error": ""}})

    def extra(self, brief_id: str) -> dict:
        return {"workspace": self._entry(brief_id)}

    def _set(self, brief_id: str, part: str, **fields) -> None:
        entry = self._entry(brief_id)
        entry[part].update(fields)
        self.engine.emit("brief_state", {"job_id": brief_id, "workspace": entry})

    def _pid(self) -> str | None:
        return _resolve_save_pid(self.engine)

    # ── starting a job ──
    def _problem(self, brief_id: str, op: str) -> str:
        """Why this action cannot start now, or an empty string."""
        if not brief_id or not self.jobs.brief_for(brief_id):
            return BRIEF_GONE if brief_id else NO_BRIEF
        pid = self._pid()
        google = getattr(self.engine, "google", None)
        if pid is None or google is None or not google.status(pid)["connected"]:
            return CONNECT_FIRST
        svc_fn = getattr(google, "service_enabled", None)
        if callable(svc_fn):
            svc = "drive" if op == "save_drive" else "gmail"
            if not svc_fn(pid, svc):
                return CONNECT_FIRST
        if op == "email_me" and not google.status(pid)["email"]:
            return RECONNECT_EMAIL
        part = "drive" if op == "save_drive" else "email"
        if self._entry(brief_id)[part]["state"] == "saving":
            return BUSY
        return ""

    async def start(self, brief_id: str, op: str) -> str:
        """Begin the job; returns an empty string, or the one-sentence reason it could not start."""
        why = self._problem(brief_id, op)
        part = "drive" if op == "save_drive" else "email"
        if why:
            if why not in (NO_BRIEF, BUSY) and brief_id:
                self._set(brief_id, part, state="failed", error=why)
            return why
        agent = self.jobs.agent(WORKSPACE_AGENT)
        if agent is None:
            return WORKSPACE_FAILED
        self._set(brief_id, part, state="saving", error="")
        text = "Save the brief to Drive" if op == "save_drive" else "Email the brief to me"
        await self.jobs.start(agent, AgentRequest(text, {"op": op, "brief_job": brief_id,
                                                         "pid": self._pid() or ""}))
        return ""

    def _finished(self, job: Job) -> None:
        if job.agent != WORKSPACE_AGENT:
            return
        brief_id, op = str(job.context.get("brief_job") or ""), job.context.get("op")
        part = "drive" if op == "save_drive" else "email"
        if job.status == "done":
            url = str(job.result.get("url") or "")
            if part == "drive":
                self._set(brief_id, "drive", state="saved", url=url, error="")
            else:
                self._set(brief_id, "email", state="saved", error="")
            self.engine.emit("toast", "Saved to Drive" if part == "drive" else "Email draft created")
        elif job.error == WORKSPACE_CANCELLED or job.status == "cancelled":
            self._set(brief_id, part, state="idle", error="")
        else:
            self._set(brief_id, part, state="failed", error=job.error or WORKSPACE_FAILED)

    # ── buttons ──
    async def _tap(self, payload: dict, op: str) -> None:
        brief_id = str((payload or {}).get("job_id") or "") or self.jobs.latest_brief_id()
        why = await self.start(brief_id, op)
        if why:
            self.engine.emit("toast", why.rstrip("."))

    async def save_action(self, payload: dict) -> None:
        await self._tap(payload, "save_drive")

    async def email_action(self, payload: dict) -> None:
        await self._tap(payload, "email_me")

    async def open_action(self, payload: dict) -> None:
        brief_id = str((payload or {}).get("job_id") or "") or self.jobs.latest_brief_id()
        if not self._open(brief_id):
            self.engine.emit("toast", NO_DOC.rstrip("."))

    def _open(self, brief_id: str) -> bool:
        url = self.state.get(brief_id, {}).get("drive", {}).get("url", "")
        google = getattr(self.engine, "google", None)
        return bool(url and google is not None and google.open_url(url))

    # ── voice ──
    async def intercept(self, text: str) -> bool:
        from ..payment import normalise
        t = normalise(text)
        op = ("save_drive" if SAVE_RE.fullmatch(t) else "email_me" if EMAIL_RE.fullmatch(t)
              else "open_drive" if OPEN_RE.fullmatch(t) else "")
        if not op:
            return False
        brief_id = self.jobs.latest_brief_id()
        if op == "open_drive":
            if not self._open(brief_id):
                await self._say(NO_DOC)
            return True
        why = await self.start(brief_id, op)
        if why:
            await self._say(why)
        return True

    async def _say(self, text: str) -> None:
        gate = getattr(self.engine, "google_gate", None)
        if gate is not None:
            await gate.say(text)
            return
        self.engine.emit("reply", text)


def install(engine, jobs, registry) -> BriefWorkspace | None:
    """Wire the brief actions when the Workspace service exists; otherwise leave them out."""
    if getattr(engine, "workspace", None) is None:
        return None
    registry.register(WorkspaceAgent(engine))
    engine.brief_workspace = BriefWorkspace(engine, jobs)
    return engine.brief_workspace
