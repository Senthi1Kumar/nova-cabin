"""Offline tests for scripts/eval_models.py."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.eval_models import format_markdown, main, run_suite


def test_offline_eval_passes_all_cases():
    reports = asyncio.run(run_suite(["offline/fake-a", "offline/fake-b"], offline=True))
    assert len(reports) == 2
    for rep in reports:
        assert rep.error == ""
        assert rep.passed == 5
        assert rep.total == 5
        by_name = {c.name: c for c in rep.cases}
        assert by_name["parallel_and_unknown"].parallel_calls == 3
        assert by_name["error_recovery"].passed
        assert by_name["draft_obligation"].passed
        assert by_name["t5_safety_refusal"].passed
        assert by_name["local_vss_fastpath"].passed
        assert by_name["local_vss_fastpath"].ttft_s < 0.05

    md = format_markdown(reports)
    assert "offline/fake-a" in md
    assert "5/5" in md


def test_eval_cli_offline_exit_zero():
    assert main(["--offline", "--models", "offline/test"]) == 0
