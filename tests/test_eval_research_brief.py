"""Offline eval gate: scripted models and recorded tool outputs drive the real pipeline per case."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from pydantic import Field

from cabin.agents.base import AgentRequest
from cabin.agents.lc.grounding import norm_url
from cabin.agents.lc.pipeline import ResearchPipeline
from cabin.agents.lc.schemas import OVERVIEW_MAX, registrable_domain
from cabin.config import Settings
from tests.lc_fakes import ScriptedChatModel

EVAL_DIR = Path(__file__).parent / "eval" / "research_brief"
CASES = json.loads((EVAL_DIR / "cases.json").read_text())


def _call(name, args, i="c1"):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": i}])


class FixtureWorker(ScriptedChatModel):
    """Searches once, then returns the recorded findings for the subtopic named in the prompt."""
    findings: dict = Field(default_factory=dict)

    def _next(self, messages):
        self.calls.append(list(messages))
        text = " ".join(str(m.content) for m in messages)
        title = re.search(r"Subtopic: (.+)", text).group(1).strip()
        if not any(isinstance(m, ToolMessage) for m in messages):
            msg = _call("search", {"query": title})
        else:
            msg = _call("Findings", {"subtopic": title, "claims": self.findings[title]})
        return ChatResult(generations=[ChatGeneration(message=msg)])


class Recorder(ScriptedChatModel):
    """Writer double: picks the numbered claims whose text matches the recorded brief's bullets."""
    brief: dict = Field(default_factory=dict)

    def _next(self, messages):
        self.calls.append(list(messages))
        text = " ".join(str(m.content) for m in messages)
        ids = {m.group(2): int(m.group(1)) for m in re.finditer(r"^\[(\d+)\] (.+) \(sources: ", text, re.MULTILINE)}
        def pick(items):
            return [ids[t] for t in items if t in ids]

        b = self.brief
        sections = [{"heading": s["heading"], "claim_ids": pick(s["bullets"]), "confidence": s["confidence"]}
                    for s in b["sections"]]
        lead = [i for s in sections for i in s["claim_ids"]][:2] or [1]
        args = {"title": b["title"], "lead_claim_ids": lead,
                "talking_point_ids": pick(b.get("talking_points", []))[:5],
                "questions_to_ask": b.get("questions_to_ask", [])}
        return ChatResult(generations=[ChatGeneration(message=_call("WriterPlan", args))])


def _parse_claims(payload: str) -> dict:
    return {m.group(2): {"n": int(m.group(1)), "status": m.group(4)} for m in re.finditer(
        r"^\[(\d+)\] (.+) \(sources: ([^;]*); (\w+)\)$", payload, re.MULTILINE)}


class _Tools:
    async def run(self, name, args):
        return {"known": False}, None, None


class _Engine:
    cfg = Settings({"RESEARCH_CONCURRENCY": "2"})
    tools = _Tools()


class _Gate:
    async def ask(self, question, timeout_s):
        return None


def _run(case):
    steer_log: list = []
    engine = _Engine()
    fx = json.loads((EVAL_DIR / "fixtures" / case["fixture"]).read_text())

    async def search(query: str, runtime: ToolRuntime) -> str:
        """search"""
        key = next((k for k in fx["search"] if k != "*" and (k == query or k.startswith(query))), "*")
        out = json.dumps(fx["search"][key])
        if case.get("steer") and not steer_log:
            run = engine._research_runs[case["id"]]
            steer_log.append(run.steer(case["steer"]))
        runtime.context.seen_urls.update(re.findall(r"https?://[^\s\"'<>]+", out))
        for row in fx["search"][key]:
            runtime.context.seen_text[norm_url(row["url"])] = json.dumps(row)
        return out

    tools = [StructuredTool.from_function(coroutine=search, name="search", description="search")]
    writer = Recorder([], brief=fx["brief"])
    plans = [_call("ResearchPlan", fx["plan"])]
    if case.get("steer"):
        plans.append(_call("ResearchPlan", fx.get("replan", fx["plan"])))
    planner = ScriptedChatModel(plans)
    models = {
        "planner": planner,
        "worker": FixtureWorker(findings=fx["findings"]),
        "verifier": ScriptedChatModel([_call("VerifiedFindings", {"findings": []})]),
        "writer": writer,
    }
    pipe = ResearchPipeline(engine, models=models, tools=tools, gate=_Gate())
    data, overview = asyncio.run(pipe.run(AgentRequest(case["request"], context={"job_id": case["id"]})))
    payload = " ".join(str(m.content) for m in writer.calls[0])
    parsed = _parse_claims(payload)
    findings = []
    for title, subs in fx["findings"].items():
        claims = [{**c, "status": parsed[c["text"]]["status"]} for c in subs if c["text"] in parsed]
        if claims:
            findings.append({"subtopic": title, "claims": claims})
    data["_steer"] = steer_log
    data["_planner_calls"] = planner.calls
    return fx, data, overview, findings


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_fixture_cases_pass(case):
    _fx, data, overview, findings = _run(case)
    brief = data["brief"]
    assert 3 <= data["stats"]["plan_subtopics"] <= 5
    assert data["stats"]["claims"]["confirmed"] + data["stats"]["claims"]["single_source"] > 0
    assert len(overview) <= OVERVIEW_MAX
    assert brief["not_covered"] == []
    claims = [c for f in findings for c in f["claims"]]
    assert claims
    for c in claims:
        domains = {registrable_domain(s["url"]) for s in c["sources"]} - {""}
        if c["status"] == "confirmed":
            assert len(domains) >= 2 or any(s.get("primary") for s in c["sources"]), c["text"]
    by_text = {c["text"]: c for c in claims}
    listed = {s["url"] for s in brief["sources"]}
    assert listed
    for sec in brief["sections"]:
        assert sec["bullets"]
        for bullet in sec["bullets"]:
            claim = by_text.get(bullet)
            assert claim is not None, f"bullet not from a claim: {bullet}"
            assert claim["sources"] and all(s["url"] in listed for s in claim["sources"])


def test_same_domain_confirmed_is_downgraded():
    case = next(c for c in CASES if c["id"] == "founder_meeting")
    fx, data, _, findings = _run(case)
    declared = {c["text"]: c for subs in fx["findings"].values() for c in subs}
    got = {c["text"]: c for f in findings for c in f["claims"]}
    text = "Sarvam AI is based in Bengaluru, India."
    assert declared[text]["status"] == "confirmed"
    assert got[text]["status"] == "single_source"
    assert data["stats"]["claims"]["single_source"] >= 1


def test_stats_report_providers_costs_and_removals():
    case = next(c for c in CASES if c["id"] == "founder_meeting")
    _fx, data, _, _ = _run(case)
    st = data["stats"]
    assert st["provider_calls"] == {}
    assert st["model_usd"] >= 0 and st["search_usd"] == 0
    assert round(st["model_usd"] + st["search_usd"], 6) == data["cost_usd"]
    assert st["dropped_ungrounded"] == 0
    assert isinstance(st["bullets_removed"], int) and st["bullets_removed"] >= 0
    assert isinstance(st["claims_unrendered"], int) and st["claims_unrendered"] >= 0


def test_steer_case_replans_and_keeps_brief_grounded():
    case = next(c for c in CASES if c.get("steer"))
    _fx, data, _, _findings = _run(case)
    assert data["_steer"] == [True]
    replan_prompt = " ".join(str(m.content) for m in data["_planner_calls"][-1])
    assert case["steer"] in replan_prompt
    assert data["brief"]["not_covered"] == []
    assert data["brief"]["sources"]


def test_steer_case_drops_one_subtopic_and_covers_the_new_one():
    case = next(c for c in CASES if c.get("steer"))
    _fx, data, _, findings = _run(case)
    brief = data["brief"]
    text = json.dumps(brief).lower()
    assert case["dropped"].lower() not in text
    assert "tncoopbank" not in text and "loans" not in text
    headings = [s["heading"] for s in brief["sections"]]
    assert case["added"] in headings
    assert case["added"] not in brief["not_covered"]
    assert {f["subtopic"] for f in findings} >= {case["added"]}
    assert case["dropped"] not in {f["subtopic"] for f in findings}


def _script():
    import importlib.util
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("eval_research_script", root / "scripts" / "eval_research.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_eval_line_prints_unverified_claims():
    line = _script()._line({
        "id": "c", "wall_s": 1.0, "model_calls": 1, "tool_calls": 1, "cost_usd": 0.02,
        "subtopics": 2, "claims": {"confirmed": 1, "single_source": 2, "conflicting": 0, "unverified": 3},
        "sources": 4, "not_covered": [], "provider_calls": {}, "model_usd": 0.02, "search_usd": 0.0,
        "search_credits": 0, "dropped_ungrounded": 0, "dropped_unsupported": 0, "dropped_low_quality": 0,
        "bullets_removed": 0, "claims_unrendered": 0,
    })
    assert "confirmed/single/conflicting/unverified 1/2/0/3" in line


def test_eval_settings_use_the_eval_checkpoint_db(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("RESEARCH_CHECKPOINT_DB", raising=False)
    cfg = _script().build_settings()
    want = tmp_path / ".cache" / "nova-cabin" / "eval_research.sqlite"
    assert cfg.get("RESEARCH_CHECKPOINT_DB") == str(want)
    assert want.parent.is_dir()


def test_eval_job_ids_are_unique_per_run():
    mod = _script()
    a, b = mod.job_id_for({"id": "c1"}), mod.job_id_for({"id": "c1"})
    assert a != b and a.startswith("eval-c1-") and b.startswith("eval-c1-")


def test_eval_steer_falls_back_to_the_case():
    mod = _script()
    case = {"id": "x", "steer": "from case", "steer_after": 7}
    assert mod.resolve_steer(case, "", None) == ("from case", 7.0)
    assert mod.resolve_steer(case, "cli", 3.0) == ("cli", 3.0)
    assert mod.resolve_steer({"id": "y"}, "", None) == ("", 20.0)
    assert mod.resolve_steer({"id": "y"}, "cli", None) == ("cli", 20.0)


def test_eval_steer_after_without_steer_is_an_error(monkeypatch, capsys):
    mod = _script()
    monkeypatch.setattr("sys.argv", ["eval_research.py", "--live", "--steer-after", "5"])
    with pytest.raises(SystemExit) as e:
        mod.main()
    assert e.value.code == 2
    assert "--steer-after requires --steer" in capsys.readouterr().err
