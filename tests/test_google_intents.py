"""Fixed voice intents for the brief: each phrase routes, no brief gives a helpful line, the gate runs first."""
import pytest
from aio_helper import aio
from test_google_brief_save import BRIEF, confirm_up, last, make, until

from cabin.agents.jobs import Job
from cabin.google import briefsave
from cabin.google.mcp_http import ToolResult

SAVE = ["save it to drive", "Save this to my Drive", "save the brief to drive", "please save the brief to my drive",
        "save it to Google Drive", "Save it to my drive."]
EMAIL = ["email me this", "email me the brief", "email this to me", "Email me this brief", "email it"]
OPEN = ["open it in drive", "open the doc in Drive", "open the document in my drive"]


@pytest.mark.parametrize("phrase", SAVE)
def test_save_phrases_match(phrase):
    from cabin.payment import normalise
    assert briefsave.SAVE_RE.fullmatch(normalise(phrase))


@pytest.mark.parametrize("phrase", EMAIL)
def test_email_phrases_match(phrase):
    from cabin.payment import normalise
    assert briefsave.EMAIL_RE.fullmatch(normalise(phrase))


@pytest.mark.parametrize("phrase", OPEN)
def test_open_phrases_match(phrase):
    from cabin.payment import normalise
    assert briefsave.OPEN_RE.fullmatch(normalise(phrase))


@pytest.mark.parametrize("phrase", ["save my seat", "email the dealer", "open the brief", "save it to the cloud",
                                    "save the brief to drive and delete my files"])
def test_other_speech_is_left_to_the_brain(phrase):
    from cabin.payment import normalise
    t = normalise(phrase)
    assert not (briefsave.SAVE_RE.fullmatch(t) or briefsave.EMAIL_RE.fullmatch(t) or briefsave.OPEN_RE.fullmatch(t))


@aio
async def test_save_phrase_starts_the_job_on_the_latest_brief(tmp_path):
    eng, gate, mcp, jobs, _ = make(tmp_path)
    jobs.remember_brief(Job("b2", "research", "q2", {}, "t2", brief={**BRIEF, "title": "Newer brief"}))
    assert await eng.intercepts[1]("save it to drive") is True
    await until(lambda: confirm_up(eng))
    assert [j.context["brief_job"] for j in jobs.jobs.values() if j.agent == "workspace"] == ["b2"]
    await gate.intercept("no")
    await until(lambda: last(eng, "drive")["state"] == "idle")
    assert mcp.calls == []
    await jobs.close()


@aio
async def test_email_phrase_starts_the_email_job(tmp_path):
    eng, gate, mcp, jobs, _ = make(tmp_path, script=[ToolResult({"id": "M"}, "")])
    assert await eng.intercepts[1]("email me this") is True
    await until(lambda: confirm_up(eng))
    await gate.intercept("yes")
    await until(lambda: last(eng, "email")["state"] == "saved")
    assert mcp.calls[0][:2] == ("gmail", "create_draft")
    await jobs.close()


@aio
async def test_open_phrase_opens_the_saved_doc(tmp_path):
    url = "https://docs.google.com/document/d/D9/edit"
    eng, gate, _mcp, jobs, _ = make(tmp_path, script=[ToolResult({"id": "D9", "viewUrl": url}, "")])
    assert await eng.intercepts[1]("open it in drive") is True
    assert eng.spoken[-1] == briefsave.NO_DOC and eng.google.opened == []
    await eng.intercepts[1]("save it to drive")
    await until(lambda: confirm_up(eng))
    await gate.intercept("yes")
    await until(lambda: last(eng, "drive")["state"] == "saved")
    assert await eng.intercepts[1]("open it in drive") is True
    assert eng.google.opened == [url]
    await jobs.close()


@aio
async def test_no_recent_brief_gets_a_helpful_line(tmp_path):
    eng, _gate, mcp, jobs, _ = make(tmp_path)
    jobs._briefs.clear()
    for phrase in ("save it to drive", "email me this"):
        assert await eng.intercepts[1](phrase) is True
        assert eng.spoken[-1] == briefsave.NO_BRIEF
    assert mcp.calls == [] and not [j for j in jobs.jobs.values() if j.agent == "workspace"]


@aio
async def test_not_connected_is_spoken(tmp_path):
    eng, _gate, mcp, _jobs, _ = make(tmp_path, connected=False)
    assert await eng.intercepts[1]("save it to drive") is True
    assert eng.spoken[-1] == "Connect Google in your profile first."
    assert mcp.calls == []


@aio
async def test_the_gate_intercept_runs_first_and_consumes_a_pending_yes(tmp_path):
    eng, gate, _mcp, jobs, bw = make(tmp_path)
    assert eng.intercepts[0] == gate.intercept
    assert eng.intercepts.index(bw.intercept) > 0
    await eng.action_handlers["brief_save_drive"]({"job_id": "b1"})
    await until(lambda: confirm_up(eng))
    seen = []
    orig = bw.intercept

    async def spy(text):
        seen.append(text)
        return await orig(text)

    eng.intercepts[eng.intercepts.index(orig)] = spy
    for fn in eng.intercepts:                       # the engine's own loop
        if await fn("yes"):
            break
    assert seen == []
    await until(lambda: last(eng, "drive")["state"] in ("saved", "failed"))
    await jobs.close()
