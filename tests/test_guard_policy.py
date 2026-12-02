"""Tests for Policy-as-Code reliability triad (arXiv:2609.29251)."""
from __future__ import annotations

import pytest

from cabin.guard.policy import (
    UNKNOWN_SENTINEL,
    ResponseObligations,
    TurnOutcomes,
    contains_unknown,
    normalize_unknowns,
)


def test_response_obligations_appends_only_missing_disclosures():
    ob = ResponseObligations()
    ob.require("toll_road")
    ob.require("temp_split")
    out = ob.enforce("Take I-280 via the toll bridge.")
    assert "toll" in out.lower()
    assert out.count("tolls") == 0
    assert "3 degrees" in out
    assert ob.pending() == ()


def test_response_obligations_draft_and_rejects_unknown_key():
    ob = ResponseObligations()
    ob.require("draft_not_sent")
    assert ob.enforce("Done.") == "Done. Saved as a draft \u2014 not sent."
    with pytest.raises(ValueError):
        ob.require("nonexistent")


def test_unknown_sentinel_normalizes_and_detects():
    clean = normalize_unknowns({"range_km": "unknown", "nested": ["ok", "N/A"]})
    assert clean["range_km"] == UNKNOWN_SENTINEL
    assert clean["nested"] == ["ok", UNKNOWN_SENTINEL]
    assert contains_unknown(clean) is True
    assert contains_unknown({"range_km": 320, "nested": ["ok"]}) is False


def test_turn_outcomes_tracks_mutations_per_turn():
    outcomes = TurnOutcomes()
    outcomes.record("gmail_create_draft", "priya@example.com", False, "timeout")
    assert outcomes.failed("gmail_create_draft", "priya@example.com") is True
    assert outcomes.succeeded("gmail_create_draft", "priya@example.com") is False
    assert outcomes.detail("gmail_create_draft", "priya@example.com") == "timeout"
    outcomes.record("set_climate", "driver", True)
    assert outcomes.succeeded("set_climate", "driver") is True
    outcomes.reset()
    assert outcomes.summary() == {}
