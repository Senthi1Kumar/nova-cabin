"""Day Brief card: sensitive rows, warning line, drafts, and the hide timer."""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Property, QObject, QUrl, Q_ARG, QMetaObject, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine
from PySide6.QtQuick import QQuickItem, QQuickWindow
from PySide6.QtTest import QTest

from cabin.icons import IconProvider

ROOT = Path(__file__).resolve().parents[1]

SENSITIVE = "You've got an email from Priya about a private matter. I haven't opened it — please read it yourself."
WARNING = "1 message looks like phishing or tries to give me instructions. I ignored it."
SNIPPET = "secret body about the divorce"


def _brief():
    return {
        "title": "Your day",
        "state": "ready",
        "items": [
            {"id": "i1", "source": "calendar", "line": "Board sync at 10 — mail asha@elevatics.ai",
             "who": "Priya", "when": "10:00", "kind": "normal", "actions": ["navigate", "remind"]},
            {"id": "i2", "source": "gmail", "line": SENSITIVE, "who": "Priya", "when": "",
             "kind": "sensitive", "actions": ["draft_reply"], "snippet": SNIPPET},
            {"id": "i3", "source": "gmail", "line": WARNING, "kind": "warning", "actions": ["dismiss"]},
        ],
        "drafts": [{
            "item_id": "i5", "to": "asha@elevatics.ai", "subject": "Re: Q4 deck",
            "body": "See you at 10.", "state": "proposed",
        }],
    }


class Assistant(QObject):
    actionTriggered = Signal(str, "QVariantMap")
    dayBriefChanged = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._brief: dict = {}
        self.actions: list[tuple[str, dict]] = []
        self.actionTriggered.connect(lambda k, p: self.actions.append((k, dict(p))))

    def _brief_get(self):
        return self._brief

    def set_brief(self, value) -> None:
        self._brief = dict(value or {})
        self.dayBriefChanged.emit()

    dayBrief = Property("QVariantMap", _brief_get, notify=dayBriefChanged)


class Rig:
    def __init__(self) -> None:
        self.app = QGuiApplication.instance() or QGuiApplication([])
        self.engine = QQmlEngine()
        self.engine.addImportPath(str(ROOT / "qml"))
        self.engine.addImageProvider("icons", IconProvider())
        self.assistant = Assistant()
        self.engine.rootContext().setContextProperty("assistant", self.assistant)
        self.comp = QQmlComponent(self.engine, QUrl.fromLocalFile(str(ROOT / "qml" / "components" / "DayBriefCard.qml")))
        assert self.comp.status() == QQmlComponent.Ready, self.comp.errorString()
        self.obj = self.comp.create()
        assert self.obj is not None, self.comp.errorString()
        self.obj.setProperty("width", 1000)
        self.window = QQuickWindow()
        self.window.setColor("#050913")
        self.obj.setParentItem(self.window.contentItem())
        self.window.resize(1000, 800)
        self.window.show()
        self.app.processEvents()

    def find(self, name: str):
        def walk(item):
            if item.objectName() == name:
                return item
            if isinstance(item, QQuickItem):
                for child in item.childItems():
                    found = walk(child)
                    if found is not None:
                        return found
            return None
        return walk(self.obj)

    def texts(self) -> list[str]:
        found = []

        def walk(item):
            value = item.property("text")
            if isinstance(value, str) and value:
                found.append(value)
            if isinstance(item, QQuickItem):
                for child in item.childItems():
                    walk(child)
        walk(self.obj)
        return found

    def show(self, brief: dict) -> None:
        self.assistant.set_brief(brief)
        self.app.processEvents()

    def call(self, fn: str, *args):
        QMetaObject.invokeMethod(self.obj, fn, *[Q_ARG("QVariant", a) for a in args])
        self.app.processEvents()


def test_daybrief_sensitive_row_has_no_actions():
    rig = Rig()
    rig.show(_brief())
    assert rig.obj.property("visible") is True
    assert rig.find("briefTitle").property("text") == "Your day"
    assert rig.find("briefLine_i2").property("text") == SENSITIVE
    assert rig.find("briefLock_i2").property("visible") is True
    assert rig.find("briefAction_i2_draft_reply") is None
    assert rig.find("briefLine_i3").property("text") == WARNING
    assert rig.find("briefShield_i3").property("visible") is True
    assert rig.find("briefAction_i3_dismiss") is None
    row = rig.find("briefRow_i1")
    assert row is not None and row.property("height") >= 60
    nav = rig.find("briefAction_i1_navigate")
    assert nav is not None and nav.property("height") >= 60
    shown = "\n".join(rig.texts())
    assert SNIPPET not in shown
    assert "asha@elevatics.ai" not in shown
    assert "a…@elevatics.ai" in shown


def test_draft_save_payload():
    rig = Rig()
    rig.show(_brief())
    assert rig.find("draftTo_i5").property("text") == "a…@elevatics.ai"
    assert rig.find("draftSave_i5").property("height") >= 60
    assert rig.find("draftDiscard_i5") is not None
    rig.call("decide", "i5", "save")
    rig.call("act", "i1", "navigate")
    assert rig.assistant.actions == [
        ("day_brief_draft", {"item_id": "i5", "decision": "save"}),
        ("day_brief_action", {"item_id": "i1", "action": "navigate"}),
    ]


def test_saved_draft_shows_the_message_then_leaves():
    rig = Rig()
    brief = _brief()
    brief["drafts"][0]["state"] = "saved"
    rig.show(brief)
    assert rig.find("draftStatus_i5").property("text") == "Saved to Gmail Drafts — review and send it from Gmail"
    assert rig.find("draftMail_i5").property("visible") is True
    QTest.qWait(5600)
    assert rig.find("briefDraft_i5") is None


def test_late_saved_after_missed_shows_the_saved_message():
    rig = Rig()
    brief = _brief()
    rig.show(brief)
    rig.call("markMissed", "i5")
    assert rig.find("draftStatus_i5").property("text") == "Draft not saved"
    brief["drafts"][0]["state"] = "saved"
    rig.show(brief)
    assert rig.find("briefDraft_i5") is not None
    assert rig.find("draftStatus_i5").property("text") == "Saved to Gmail Drafts — review and send it from Gmail"
    assert rig.find("briefDraft_i5").property("opacity") == 1


def test_declined_draft_leaves_after_two_seconds():
    rig = Rig()
    brief = _brief()
    brief["drafts"][0]["state"] = "declined"
    rig.show(brief)
    assert rig.find("draftStatus_i5").property("text") == "Draft discarded"
    QTest.qWait(2600)
    assert rig.find("briefDraft_i5") is None


def test_new_draft_after_dismissal_reappears():
    rig = Rig()
    rig.show({"title": "Your day", "state": "done", "items": [
        {"id": "i1", "source": "calendar", "line": "Board sync", "kind": "normal", "actions": []}], "drafts": []})
    assert rig.obj.property("visible") is True
    rig.obj.setProperty("dismissed", True)
    rig.app.processEvents()
    assert rig.obj.property("visible") is False
    rig.show({"title": "Your day", "state": "done", "items": [
        {"id": "i1", "source": "calendar", "line": "Board sync", "kind": "normal", "actions": []}],
        "drafts": [{"item_id": "i9", "to": "_a@x.com", "subject": "Hello",
                    "body": "First line\nSecond line", "state": "proposed"}]})
    assert rig.obj.property("visible") is True
    assert rig.find("briefDraft_i9") is not None
    assert rig.find("draftTo_i9").property("text") == "a…@x.com"
    assert rig.find("draftBody_i9").property("text") == "First line"
    assert rig.find("draftSave_i9") is not None
    assert "Second line" not in "\n".join(rig.texts())


def test_daybrief_hides_on_a_30s_timer_after_done():
    rig = Rig()
    assert rig.obj.property("visible") is False
    rig.show({"title": "Your day", "state": "loading", "items": [], "drafts": []})
    assert rig.obj.property("visible") is True
    assert rig.find("briefLoading").property("text") == "Getting your day ready"
    assert rig.obj.property("hideRunning") is False
    done = _brief()
    done["state"] = "done"
    rig.show(done)
    assert rig.obj.property("visible") is True
    assert rig.obj.property("hideAfterMs") == 30000
    assert rig.obj.property("hideRunning") is True
    rig.show({})
    assert rig.obj.property("visible") is False
    assert rig.obj.property("hideRunning") is False
