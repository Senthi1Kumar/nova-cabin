"""Home, day brief and presence maps on the assistant controller."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QGuiApplication

from cabin.controller import AssistantController


def _app():
    return QGuiApplication.instance() or QGuiApplication([])


def test_apply_home_sets_property_and_signal():
    _app()
    c = AssistantController()
    seen = []
    c.homeChanged.connect(lambda: seen.append(dict(c.home)))
    payload = {
        "greeting": "Good evening, Alex",
        "prompt": "Rain after 6 — warm the seat?",
        "chips": [{"id": "news", "label": "TSMC 2nm yields up", "icon": "news"}],
    }
    c.apply("home", payload)
    assert c.home["greeting"] == "Good evening, Alex"
    assert c.home["prompt"] == "Rain after 6 — warm the seat?"
    assert c.home["chips"][0]["id"] == "news"
    assert len(seen) == 1 and seen[0]["greeting"] == "Good evening, Alex"
    c.apply("home", payload)
    assert len(seen) == 1
    c.apply("home", None)
    assert c.home == {}
    assert len(seen) == 2


def test_apply_day_brief_and_presence():
    _app()
    c = AssistantController()
    briefs, presence = [], []
    c.dayBriefChanged.connect(lambda: briefs.append(c.dayBrief["state"]))
    c.presenceChanged.connect(lambda: presence.append(c.presence["state"]))
    c.apply("day_brief", {"title": "Your day", "state": "ready", "items": [], "drafts": []})
    c.apply("presence", {"state": "driver", "name": "Alex", "camera": False, "recheck_min": 10})
    assert c.dayBrief["state"] == "ready"
    assert c.presence["name"] == "Alex" and c.presence["camera"] is False
    assert briefs == ["ready"] and presence == ["driver"]
    c.apply("day_brief", {})
    assert c.dayBrief == {}
