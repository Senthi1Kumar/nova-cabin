"""Brief sheet state on the controller, and the open_brief action handler."""
from __future__ import annotations

import asyncio
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QGuiApplication
from test_agent_jobs import _Engine

from cabin.agents.jobs import AgentJobs, Job
from cabin.agents.plugin import install
from cabin.controller import AssistantController


def _app():
    return QGuiApplication.instance() or QGuiApplication([])


def test_open_brief_event_sets_brief_and_open():
    c = AssistantController()
    assert c.briefOpen is False
    seen = []
    c.briefChanged.connect(lambda: seen.append(1))
    c.apply("brief", {"title": "Tractors", "job_id": "abc", "spoken": "Short line."})
    assert c.briefOpen is True
    assert c.brief["title"] == "Tractors"
    assert c.brief["job_id"] == "abc"
    assert seen == [1]


def test_brief_close_clears_open():
    c = AssistantController()
    c.apply("brief", {"title": "Tractors", "job_id": "abc"})
    c.triggerAction("brief_close")
    assert c.briefOpen is False
    assert c.brief["title"] == "Tractors"


def test_open_brief_handler_emits_full_brief_for_job():
    eng = _Engine()
    install(eng)
    job = Job("abc", "research", "tractors", {}, "t", status="done",
              brief={"title": "Tractors", "spoken": "Short line.", "sections": [{"heading": "Prices"}]})
    eng.agent_jobs.remember_brief(job)
    asyncio.run(eng.action_handlers["open_brief"]({"job_id": "abc"}))
    briefs = [v for k, v in eng.events if k == "brief"]
    assert briefs and briefs[0]["title"] == "Tractors"
    assert briefs[0]["job_id"] == "abc"
    assert briefs[0]["sections"][0]["heading"] == "Prices"


def test_open_brief_unknown_job_toasts():
    eng = _Engine()
    install(eng)
    asyncio.run(eng.action_handlers["open_brief"]({"job_id": "missing"}))
    assert any(k == "toast" for k, _ in eng.events)
    assert not any(k == "brief" for k, _ in eng.events)


def test_send_to_phone_copies_spoken_and_title():
    _app()
    c = AssistantController()
    c.card = {"title": "ignored", "actions": [
        {"key": "send_to_phone", "payload": {"title": "Tractors", "spoken": "Subsidies exist."}}]}
    c.triggerAction("send_to_phone")
    text = QGuiApplication.clipboard().text()
    assert "Tractors" in text and "Subsidies exist." in text


def test_last_five_briefs_are_kept():
    jobs = AgentJobs(_Engine())
    for i in range(6):
        jobs.remember_brief(Job(f"j{i}", "research", "q", {}, "t", status="done", brief={"title": f"t{i}"}))
    assert jobs.brief_for("j0") is None
    assert jobs.brief_for("j1")["title"] == "t1"
    assert jobs.brief_for("j5")["title"] == "t5"
    assert len(jobs._briefs) == 5


def test_follow_up_closes_brief_and_forwards_action():
    c = AssistantController()
    c.apply("brief", {"title": "Tractors", "job_id": "abc"})
    seen = []
    c.actionTriggered.connect(lambda k, p: seen.append(k))
    c.triggerAction("follow_up")
    assert c.briefOpen is False
    assert seen == ["follow_up"]


def test_send_to_phone_uses_open_brief_not_replaced_card():
    _app()
    c = AssistantController()
    c._brief = {"title": "Brief A", "spoken": "Spoken A.", "job_id": "a"}
    c._brief_open = True
    c.card = {"title": "Job B", "actions": [
        {"key": "send_to_phone", "payload": {"title": "Brief B", "spoken": "Spoken B."}}]}
    c.triggerAction("send_to_phone")
    text = QGuiApplication.clipboard().text()
    assert "Brief A" in text and "Spoken A." in text and "B" not in text.replace("Brief A", "")
