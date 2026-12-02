"""Offscreen load of the job card and the brief sheet with the real card shapes."""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QtMsgType, QUrl, qInstallMessageHandler
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine

import cabin.nav.live_map  # noqa: F401  registers MapFrame
from cabin.icons import IconProvider

ROOT = Path(__file__).resolve().parents[1]

RUNNING = {
    "kind": "job", "state": "running", "job_id": "j1", "title": "Research: tractors",
    "question": "I'll cover prices and subsidies. Add or drop anything?",
    "topics": [{"title": "Prices", "state": "done"}, {"title": "Subsidies", "state": "active"}],
    "credits": "11 of 40 credits",
    "say": ["also check dealers", "sounds good"],
    "rows": [{"icon": "pulse", "label": "Research", "value": "Researching 2 of 2"}],
    "actions": [{"key": "job_cancel", "text": "Cancel research", "icon": "close", "payload": {"job_id": "j1"}}],
    "sources": [],
}
DONE = {
    "kind": "job", "state": "done", "job_id": "j1", "title": "Small tractors in Tamil Nadu",
    "counts": {"confirmed": 2, "single": 1, "conflicting": 1, "unverified": 0},
    "rows": [{"icon": "globe", "label": "Prices", "value": "Mini tractors cost 3 to 7 lakh.", "tint": ""}],
    "sources": ["tn.gov.in"],
    "actions": [
        {"key": "open_brief", "text": "Open brief", "icon": "flag", "payload": {"job_id": "j1"}, "primary": True},
        {"key": "follow_up", "text": "Ask a follow-up", "icon": "mic", "payload": {"job_id": "j1"}},
        {"key": "send_to_phone", "text": "Send to phone", "icon": "phone",
         "payload": {"job_id": "j1", "title": "Small tractors in Tamil Nadu", "spoken": "Subsidies exist."}},
    ],
}
BRIEF = {
    "title": "Small tractors in Tamil Nadu",
    "spoken": "Subsidies exist for small farmers.",
    "job_id": "j1",
    "sections": [{
        "heading": "Prices",
        "claims": [
            {"text": "Mini tractors cost 3 to 7 lakh rupees.", "status": "confirmed",
             "sources": [{"url": "https://www.tn.gov.in/agri", "tier": "official"}]},
            {"text": "One page says 50 percent.", "status": "conflicting",
             "sources": [{"url": "https://www.tn.gov.in/a", "tier": "official"}]},
            {"text": "Another page says 60 percent.", "status": "conflicting",
             "sources": [{"url": "https://example.com/b", "tier": "web"}]},
        ],
    }],
    "questions_to_ask": ["What papers does the office need?"],
    "sources": [{"url": "https://www.tn.gov.in/agri", "tier": "official"}],
}


def _texts(obj):
    return obj.plainTexts()


def _load(engine, holder, name, prop, value):
    url = QUrl.fromLocalFile(str(ROOT / "qml" / "components" / name))
    comp = QQmlComponent(engine, url)
    holder.comps.append(comp)
    assert comp.status() == QQmlComponent.Ready, comp.errorString()
    obj = comp.create()
    assert obj is not None, comp.errorString()
    QQmlEngine.setObjectOwnership(obj, QQmlEngine.ObjectOwnership.CppOwnership)
    obj.setParent(holder)
    obj.setProperty("width", 1600)
    obj.setProperty("height", 900)
    obj.setProperty(prop, value)
    return obj


def test_job_card_and_brief_sheet_load_without_qml_errors():
    app = QGuiApplication.instance() or QGuiApplication([])
    warnings = []

    def handler(mode, _ctx, message):
        if mode in (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
            warnings.append(str(message))

    previous = qInstallMessageHandler(handler)
    engine = QQmlEngine()
    holder = QObject()
    holder.comps = []
    engine.addImportPath(str(ROOT / "qml"))
    engine.addImageProvider("icons", IconProvider())
    try:
        running = _load(engine, holder, "AssistantCard.qml", "card", RUNNING)
        running.setProperty("headline", "I'm looking into that now.")
        done = _load(engine, holder, "AssistantCard.qml", "card", DONE)
        done.setProperty("headline", "Subsidies exist.")
        sheet = _load(engine, holder, "BriefSheet.qml", "brief", BRIEF)
        app.processEvents()
        running_text = _texts(running)
        done_text = _texts(done)
        sheet_text = _texts(sheet)
    finally:
        qInstallMessageHandler(previous)
    assert not warnings, warnings
    assert "Subsidies" in running_text and "Cancel research" in running_text
    assert "11 of 40 credits" in running_text
    assert "Open brief" in done_text and "Small tractors in Tamil Nadu" in done_text
    assert "Ask the dealer or office" in sheet_text
    assert "Mini tractors cost 3 to 7 lakh rupees." in sheet_text
    assert "GOV" in sheet_text


def _find_prop(obj, prop):
    found = []

    def walk(o):
        if o.property(prop) is not None:
            found.append(o)
        for ch in o.children():
            walk(ch)
        for it in (o.childItems() if hasattr(o, "childItems") else []):
            walk(it)
    walk(obj)
    return found


def test_non_job_card_keeps_hex_row_tint():
    app = QGuiApplication.instance() or QGuiApplication([])
    engine = QQmlEngine()
    holder = QObject()
    holder.comps = []
    engine.addImportPath(str(ROOT / "qml"))
    engine.addImageProvider("icons", IconProvider())
    card = {"kind": "info", "title": "Weather",
            "rows": [{"icon": "globe", "label": "Now", "value": "Clear", "tint": "#ff0000"}]}
    obj = _load(engine, holder, "AssistantCard.qml", "card", card)
    app.processEvents()
    colors = [o.property("iconColor").name() for o in _find_prop(obj, "iconColor")]
    assert "#ff0000" in colors, colors


def test_headline_markup_is_escaped():
    app = QGuiApplication.instance() or QGuiApplication([])
    engine = QQmlEngine()
    holder = QObject()
    holder.comps = []
    engine.addImportPath(str(ROOT / "qml"))
    engine.addImageProvider("icons", IconProvider())
    obj = _load(engine, holder, "AssistantCard.qml", "card", {})
    obj.setProperty("headline", "R&D <b>x</b> 3 < 5")
    app.processEvents()
    assert "R&amp;D &lt;b&gt;x&lt;/b&gt; 3 &lt; 5" in _texts(obj)
