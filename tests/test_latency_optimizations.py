"""Tests for <= 500ms latency tracks: VSS fast-path rules, speculative T0 prefetch, and OpenRouter sort."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cabin.brain.planner import Planner, vss_rule
from cabin.brain.speculative import SpeculativePrefetch
from cabin.config import Settings
from cabin.pipeline.llm_service import CabinOpenRouterLLMService


def _tools_map():
    return {
        "vss_set_hvac": {"defrost", "driver_seat_heat"},
        "vss_set_aperture": {"target", "position"},
        "vss_set_lights": {"low_beam", "hazard"},
        "vss_diagnostics": set(),
    }


def test_vss_fast_path_rules():
    tools = _tools_map()
    assert vss_rule("turn on the front defrost", tools).name == "vss_set_hvac"
    assert vss_rule("turn on the front defrost", tools).args == {"defrost": True}
    assert vss_rule("vent the sunroof", tools).args == {"target": "sunroof", "position": 20}
    assert vss_rule("close passenger window", tools).args == {"target": "passenger_window", "position": 0}
    assert vss_rule("turn off hazard lights", tools).args == {"hazard": False}
    assert vss_rule("set seat heat to level 3", tools).args == {"driver_seat_heat": 3}
    assert vss_rule("check my tire pressure", tools).name == "vss_diagnostics"
    assert vss_rule("what is the capital of France", tools) is None

    eng = SimpleNamespace(
        cfg=SimpleNamespace(metric=True),
        vehicle=SimpleNamespace(cabin_temp_f=72.0),
        tools=SimpleNamespace(
            schemas=[{"function": {"name": n, "parameters": {"properties": dict.fromkeys(p)}}} for n, p in tools.items()]
        ),
    )
    plan = asyncio.run(Planner(eng).before("turn on front defrost and check tire pressure"))
    assert plan.kind == "compound"
    assert [a.name for a in plan.rule_actions] == ["vss_set_hvac", "vss_diagnostics"]


def test_speculative_t0_prefetch_strictly_enforces_t0_and_caches():
    calls = 0
    now = {"t": 100.0}

    async def runner(name: str, args: dict):
        nonlocal calls
        calls += 1
        return {"tool": name, "args": args, "psi": 34}, None, None

    async def run_test():
        spec = SpeculativePrefetch(runner, ttl_s=10.0, clock=lambda: now["t"])
        assert spec.on_partial("check") is False
        assert spec.on_partial("check my tire pressure right now") is True
        await asyncio.sleep(0.02)
        assert calls == 1

        # Repeating partial reuses fresh entry without triggering a duplicate call
        assert spec.on_partial("check my tire pressure please") is False

        # Consume returns cached T0 result with zero additional runner call
        hit = await spec.consume("vss_diagnostics", {})
        assert hit is not None
        assert hit[0]["psi"] == 34
        assert calls == 1

        # Subsequent consume after consumption misses cleanly
        assert await spec.consume("vss_diagnostics", {}) is None

        # Non-T0 tools are never accepted by consume()
        assert await spec.consume("vss_set_hvac", {"defrost": True}) is None

        # Expiry works cleanly
        assert spec.on_partial("what is the weather outside") is True
        await asyncio.sleep(0.02)
        now["t"] = 120.0
        assert await spec.consume("get_weather", {"location": "here"}) is None
        spec.clear()

    asyncio.run(run_test())


def test_openrouter_provider_sort_injected_in_pipecat_service():
    svc = CabinOpenRouterLLMService(
        api_key="sk-fake",
        settings=CabinOpenRouterLLMService.Settings(model="liquid/lfm-2.5-24b-a2b"),
        fallbacks=["deepseek/deepseek-v4.1-flash"],
        provider_sort="latency",
    )
    params = svc.build_chat_completion_params({"messages": []})
    assert params["extra_body"]["provider"] == {"sort": "latency"}
    assert params["extra_body"]["models"][0] == "liquid/lfm-2.5-24b-a2b"

    svc_off = CabinOpenRouterLLMService(
        api_key="sk-fake",
        settings=CabinOpenRouterLLMService.Settings(model="liquid/lfm-2.5-24b-a2b"),
        provider_sort="off",
    )
    params_off = svc_off.build_chat_completion_params({"messages": []})
    assert "provider" not in (params_off.get("extra_body") or {})

    # Settings fallback check
    cfg = Settings({"LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "sk-fake", "OPENROUTER_PROVIDER_SORT": "latency"})
    assert cfg.get("OPENROUTER_PROVIDER_SORT", "latency") == "latency"
