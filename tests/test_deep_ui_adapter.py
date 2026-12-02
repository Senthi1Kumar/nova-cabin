"""Tests for AgentUIAdapter, AssistantController deep properties, and QML component loading."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cabin.agents.deep.ui_adapter import AgentUIAdapter
from cabin.controller import AssistantController
from cabin.icons import IconProvider


def _app() -> QGuiApplication:
    return QGuiApplication.instance() or QGuiApplication([])


def test_ui_adapter_throttles_and_emits_lifecycle():
    emitted: list[tuple[str, dict]] = []
    now = {"t": 1.0}
    eng = SimpleNamespace(emit=lambda k, v: emitted.append((k, dict(v))))
    adapter = AgentUIAdapter(eng, job_id="job1", clock=lambda: now["t"])

    adapter.start("Checking EV trip")
    assert emitted[-1] == (
        "agent_run",
        {"active": True, "job_id": "job1", "phase": "Checking EV trip", "todos": [], "subagents": [], "canCancel": True},
    )

    before = len(emitted)
    now["t"] = 1.02  # within 10 Hz window
    adapter.set_phase("Routing")
    assert len(emitted) == before

    now["t"] = 1.20
    adapter.set_phase("Routing")
    assert emitted[-1][1]["phase"] == "Routing"

    adapter.set_todos([{"content": "Read VSS", "status": "completed"}])
    adapter.update_subagent("vss-vehicle", "running", "Reading tires")
    assert emitted[-1][1]["subagents"][0]["name"] == "vss-vehicle"

    adapter.request_approval(
        approval_id="a1",
        tool="shop_request_checkout",
        title="Confirm checkout",
        summary="Pay $5.00 with Visa 4242?",
        auth_required="face",
    )
    assert emitted[-1][0] == "approval"
    assert emitted[-1][1]["open"] is True
    assert emitted[-1][1]["authRequired"] == "face"

    adapter.clear_approval()
    adapter.finish("Completed")
    assert emitted[-1][1]["active"] is False


def test_controller_properties_is_driving_and_slots():
    _app()
    ctrl = AssistantController()
    actions: list[tuple[str, dict]] = []
    ctrl.actionTriggered.connect(lambda k, p: actions.append((k, dict(p))))

    assert ctrl.isDriving is False
    ctrl.apply("vehicle", {"cabin_temp_f": 72, "speed_mps": 10.0})
    assert ctrl.isDriving is True
    ctrl.apply("vehicle", {"cabin_temp_f": 72, "speed_mps": 0.1})
    assert ctrl.isDriving is False

    ctrl.apply("agent_run", {"active": True, "job_id": "j99", "phase": "Working"})
    assert ctrl.agentRun["job_id"] == "j99"
    ctrl.cancelDeepRun()
    assert actions[-1] == ("deep_cancel", {"job_id": "j99"})

    ctrl.apply("approval", {"open": True, "id": "ap1", "title": "Confirm"})
    assert ctrl.approval["open"] is True
    ctrl.respondApproval("ap1", "approve")
    assert ctrl.approval["open"] is False
    assert actions[-1] == ("approval_respond", {"id": "ap1", "decision": "approve"})

    ctrl.toggleVehiclePanel()
    assert actions[-1] == ("vss_panel_toggle", {})
    ctrl.vssAction("defrost", {"value": True})
    assert actions[-1] == ("vss_action", {"action": "defrost", "value": True})


def test_new_qml_components_compile_cleanly():
    _app()
    ctrl = AssistantController()
    engine = QQmlEngine()
    engine.addImageProvider("icons", IconProvider())
    engine.rootContext().setContextProperty("assistant", ctrl)

    qml_dir = ROOT / "qml" / "components"
    for fname in ("AgentRunCard.qml", "VehicleControlCard.qml", "ApprovalOverlay.qml"):
        comp = QQmlComponent(engine, QUrl.fromLocalFile(str(qml_dir / fname)))
        assert comp.status() == QQmlComponent.Ready, f"{fname} errors: {comp.errorString()}"
        obj = comp.create()
        assert obj is not None
        obj.deleteLater()
