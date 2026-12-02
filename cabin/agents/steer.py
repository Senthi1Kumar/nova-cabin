"""Brain tools to steer or cancel a running background job by voice."""
from __future__ import annotations

ACK = ("Acknowledge in one short sentence and keep the conversation going; do not wait for the job and "
       "do not repeat the whole plan.")


def install(engine, jobs) -> None:
    schemas = [
        {"type": "function", "function": {
            "name": "research_steer",
            "description": "Change what a running research job covers, for example 'also check dealers' or "
                           "'focus on second-hand'. The change is applied by the job at its next safe point. "
                           "Acknowledge briefly in your own reply and keep the conversation going.",
            "parameters": {"type": "object", "properties": {
                "job_id": {"type": "string", "description": "Id from the 'Running research' line"},
                "instruction": {"type": "string", "description": "The driver's change, in plain words"}},
                "required": ["job_id", "instruction"]}}},
        {"type": "function", "function": {
            "name": "research_cancel",
            "description": "Stop a running research job when the driver says to forget it or cancel it. "
                           "Acknowledge in a few words; nothing more is announced about that job.",
            "parameters": {"type": "object", "properties": {
                "job_id": {"type": "string", "description": "Id from the 'Running research' line"}},
                "required": ["job_id"]}}},
        {"type": "function", "function": {
            "name": "research_open_brief",
            "description": "Put a finished research brief on the screen when the driver asks to see or open it. "
                           "Without a job id it opens the latest one. Say in a few words that it is on the screen.",
            "parameters": {"type": "object", "properties": {
                "job_id": {"type": "string", "description": "Id from the 'Last brief' line; leave empty for the latest"}},
                "required": []}}},
    ]

    async def research_steer(job_id: str = "", instruction: str = ""):
        status = jobs.steer_status(str(job_id), str(instruction))
        if status == "queued":
            return {"status": "queued", "job_id": job_id, "instruction": ACK}, None, None
        if status == "too_late":
            return {"status": "too_late", "job_id": job_id,
                    "instruction": "Say: That brief is almost done; I'll start a new one after."}, None, None
        if status == "not_ready":
            return {"status": "not_ready", "job_id": job_id,
                    "instruction": "Say honestly that you can't change that one now, but you can cancel it "
                                   "or start a new one."}, None, None
        return {"status": "not_found", "job_id": job_id,
                "instruction": "Tell the driver that research is not running any more."}, None, None

    async def research_cancel(job_id: str = ""):
        if await jobs.cancel(str(job_id)):
            return {"status": "cancelled", "job_id": job_id,
                    "instruction": "Say in a few words that you stopped it. Nothing will be announced later."}, None, None
        return {"status": "not_found", "job_id": job_id,
                "instruction": "Tell the driver that research is not running any more."}, None, None

    async def research_open_brief(job_id: str = ""):
        if jobs.open_brief(str(job_id or "")):
            return {"status": "opened", "job_id": job_id or jobs.latest_brief_id(),
                    "instruction": "Say in a few words that the brief is on the screen."}, None, None
        return {"status": "not_found", "job_id": job_id,
                "instruction": "Tell the driver there is no brief to open yet."}, None, None

    engine.tools.extend(schemas, {"research_steer": research_steer, "research_cancel": research_cancel,
                                  "research_open_brief": research_open_brief},
                        {"research_steer": "Updating the research", "research_cancel": "Stopping the research",
                         "research_open_brief": "Opening the brief"})
