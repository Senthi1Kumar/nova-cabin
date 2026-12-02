"""Offscreen load of the Workspace UI: confirm card, the profile Google row and the brief sheet buttons."""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import (
    QMetaObject,
    QObject,
    QtMsgType,
    QUrl,
    Signal,
    Slot,
    qInstallMessageHandler,
)
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine, QQmlExpression

import cabin.nav.live_map  # noqa: F401  registers MapFrame
from cabin.icons import IconProvider

ROOT = Path(__file__).resolve().parents[1]
CONFIRM = {"kind": "confirm", "action": "save_doc", "service": "drive", "tool": "create_file", "target": "Drive",
           "title": "Tractors <b>2026</b> & subsidies", "details": "412 words",
           "google_prompt": "Create the file <i>Brief</i>?"}
IDLE = {"stage": "idle", "op": "", "id": "", "message": "", "caption": "", "failures": 0,
        "max_failures": 3, "phone_masked": "", "sim": False}


def profile(google):
    return {"items": [{"id": "asha", "name": "Asha", "role": "driver", "phone_masked": "•••• 3210",
                       "face_linked": True, "google": google}],
            "faces": [], "confirm_sms": True, "change": IDLE}


def g(**kw):
    return {"available": True, "connected": False, "email": "", "busy": False, "error": "", **kw}


BRIEF = {"title": "Small tractors", "job_id": "j1", "spoken": "Subsidies exist.",
         "sections": [{"heading": "Prices", "claims": [{"text": "Cheap.", "status": "confirmed", "sources": []}]}],
         "sources": [{"url": "https://www.tn.gov.in/agri", "tier": "official"}]}


class Assistant(QObject):
    actionTriggered = Signal(str, "QVariantMap")
    triggered = Signal(str)

    @Slot(str)
    def triggerAction(self, key):
        self.triggered.emit(key)


class Rig:
    def __init__(self, name: str, prop: str, value) -> None:
        self.app = QGuiApplication.instance() or QGuiApplication([])
        self.engine = QQmlEngine()
        self.engine.addImportPath(str(ROOT / "qml"))
        self.engine.addImageProvider("icons", IconProvider())
        self.assistant = Assistant()
        self.actions: list[tuple[str, dict]] = []
        self.taps: list[str] = []
        self.assistant.actionTriggered.connect(lambda k, p: self.actions.append((k, dict(p))))
        self.assistant.triggered.connect(self.taps.append)
        self.engine.rootContext().setContextProperty("assistant", self.assistant)
        self.comp = QQmlComponent(self.engine, QUrl.fromLocalFile(str(ROOT / "qml" / "components" / name)))
        assert self.comp.status() == QQmlComponent.Ready, self.comp.errorString()
        self.obj = self.comp.create()
        assert self.obj is not None, self.comp.errorString()
        self.obj.setProperty("width", 1600)
        self.obj.setProperty("height", 800)
        self.set(prop, value)

    def set(self, prop, value) -> None:
        self.obj.setProperty(prop, value)
        self.app.processEvents()

    def find(self, name: str):
        return self.obj.findChild(QObject, name)

    def plain(self, name: str) -> bool:
        item = self.find(name)
        expr = QQmlExpression(self.engine.contextForObject(item), item, "textFormat === Text.PlainText")
        return bool(expr.evaluate()[0])

    def click(self, name: str) -> None:
        item = self.find(name)
        assert item is not None, name
        QMetaObject.invokeMethod(item, "clicked")
        self.app.processEvents()

    def text(self) -> str:
        from PySide6.QtCore import Q_RETURN_ARG
        return str(QMetaObject.invokeMethod(self.obj, "plainTexts", Q_RETURN_ARG("QVariant")))


def quiet(fn):
    warnings: list[str] = []

    def handler(mode, _ctx, message):
        if mode in (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
            warnings.append(str(message))

    previous = qInstallMessageHandler(handler)
    try:
        fn()
    finally:
        qInstallMessageHandler(previous)
    return warnings


# ── C2 confirm card ──
def test_confirm_card_shows_google_prompt_plain_text():
    holder = {}

    def go():
        rig = holder["rig"] = Rig("AssistantCard.qml", "card", CONFIRM)
        rig.set("headline", "Save to your Drive as 'x'? Say yes or no.")

    assert not quiet(go)
    rig = holder["rig"]
    assert rig.find("confirmBlock").property("visible") is True
    title, prompt = rig.find("confirmTitle"), rig.find("googlePrompt")
    assert title.property("text") == "Tractors <b>2026</b> & subsidies"
    assert prompt.property("text") == "Google asks: Create the file <i>Brief</i>?"
    for name in ("confirmTitle", "googlePrompt", "confirmDetails", "confirmTarget"):
        assert rig.plain(name), name
    assert prompt.property("visible") is True
    assert rig.find("confirmTarget").property("text") == "Drive"


def test_confirm_card_without_google_prompt_hides_the_line():
    rig = Rig("AssistantCard.qml", "card", {**CONFIRM, "google_prompt": ""})
    assert rig.find("googlePrompt").property("visible") is False


def test_confirm_buttons_send_the_answer_and_are_touch_sized():
    rig = Rig("AssistantCard.qml", "card", CONFIRM)
    yes, no = rig.find("confirmYes"), rig.find("confirmNo")
    assert yes.property("primary") is True and no.property("primary") is False
    assert yes.property("height") >= 60 and no.property("height") >= 60
    rig.click("confirmYes")
    rig.click("confirmNo")
    assert rig.actions == [("workspace_confirm", {"answer": "yes"}), ("workspace_confirm", {"answer": "no"})]


def test_other_cards_have_no_confirm_block():
    rig = Rig("AssistantCard.qml", "card", {"kind": "info", "title": "Weather", "rows": []})
    assert rig.find("confirmBlock").property("visible") is False
    assert rig.find("confirmYes").property("visible") is False


# ── C1 Google row ──
def test_google_row_states():
    rig = Rig("ProfileSheet.qml", "profile", profile(g()))
    row, status = rig.find("googleRow"), rig.find("googleStatus")
    assert row.property("visible") is True
    assert status.property("text") == "No Google MCP apps connected · authorize per-app in Apps"
    assert rig.find("googleManageApps").property("visible") is True
    assert rig.find("googleManageApps").property("primary") is False
    assert rig.find("googleCancel").property("visible") is False
    assert rig.find("googleDisconnect").property("visible") is False

    rig.set("profile", profile(g(busy=True)))
    assert status.property("text") == "Finish authorizing the app in the browser"
    assert rig.find("googleManageApps").property("visible") is False
    assert rig.find("googleCancel").property("visible") is True

    rig.set("profile", profile(g(
        connected=True, email="asha@example.com",
        services={"gmail": {"granted": True, "enabled": True}},
    )))
    assert status.property("text") == "Google MCP apps (1 active) · asha@example.com"
    assert rig.find("googleDisconnect").property("visible") is True
    rig.set("profile", profile(g(connected=True)))
    assert status.property("text") == "Signed in (Google) · no apps enabled"

    rig.set("profile", profile(g(error="Google sign-in timed out.")))
    assert rig.find("googleError").property("text") == "Google sign-in timed out."
    assert rig.find("googleManageApps").property("text") == "Manage Apps"


def test_google_row_action_payloads_and_inline_confirm():
    rig = Rig("ProfileSheet.qml", "profile", profile(g()))
    rig.click("googleManageApps")
    rig.set("profile", profile(g(busy=True)))
    rig.click("googleCancel")
    rig.set("profile", profile(g(connected=True, email="a@example.com")))
    rig.click("googleDisconnect")
    assert not [a for a in rig.actions if a[0] == "driver_google_disconnect"]      # asks first
    assert rig.find("googleDisconnectConfirm").property("visible") is True
    rig.click("googleDisconnectKeep")
    assert rig.find("googleDisconnectConfirm").property("visible") is False
    rig.click("googleDisconnect")
    rig.click("googleDisconnectConfirm")
    assert rig.actions == [("driver_tab", {"tab": "apps"}), ("driver_google_cancel", {}),
                           ("driver_google_disconnect", {"id": "asha"})]


def test_google_row_hidden_without_service_and_no_phone_scan_button():
    rig = Rig("ProfileSheet.qml", "profile", profile({"available": False}))
    assert rig.find("googleRow").property("visible") is False
    rig2 = Rig("ProfileSheet.qml", "profile", profile(g()))
    assert "Scan with phone" not in rig2.text()


def test_google_text_is_plain_and_buttons_touch_sized():
    rig = Rig("ProfileSheet.qml", "profile", profile(g(
        connected=True, email="<b>x</b>@example.com",
        services={"gmail": {"granted": True, "enabled": True}},
    )))
    for name in ("googleStatus", "googleError"):
        assert rig.plain(name)
    assert "Google MCP apps (1 active) · <b>x</b>@example.com" in rig.text()
    assert rig.find("googleDisconnect").property("height") >= 60


# ── C3 brief sheet ──
def test_brief_buttons_default_and_send_actions():
    rig = Rig("BriefSheet.qml", "brief", BRIEF)
    assert "Save to Drive" in rig.text() and "Email me this" in rig.text() and "soon" not in rig.text()
    drive, mail = rig.find("driveBtn"), rig.find("emailBtn")
    assert drive.property("primary") is False and mail.property("primary") is False
    assert drive.property("enabled") is True and drive.property("height") >= 60
    rig.click("driveBtn")
    rig.click("emailBtn")
    assert rig.taps == ["brief_save_drive", "brief_email_me"]


def ws(drive=None, email=None):
    return {**BRIEF, "workspace": {"drive": {"state": "idle", "url": "", "error": "", **(drive or {})},
                                   "email": {"state": "idle", "error": "", **(email or {})}}}


def test_brief_save_flow_states():
    rig = Rig("BriefSheet.qml", "brief", ws({"state": "saving"}))
    assert rig.find("driveBtn").property("text") == "Saving…" and rig.find("driveBtn").property("enabled") is False
    rig.set("brief", ws({"state": "saved", "url": "https://docs.google.com/d/1"}))
    assert rig.find("driveBtn").property("text") == "Open in Drive"
    assert rig.find("workspaceStatus").property("text") == "Saved to Drive"
    rig.click("driveBtn")
    assert rig.taps == ["brief_open_drive"]
    rig.set("brief", ws({"state": "failed", "error": "Connect Google in your profile first."}))
    assert rig.find("driveBtn").property("text") == "Save to Drive"
    assert rig.find("workspaceStatus").property("text") == "Connect Google in your profile first."
    assert rig.plain("workspaceStatus")
    rig.set("brief", ws(email={"state": "saved"}))
    assert rig.find("emailBtn").property("enabled") is False
    assert rig.find("workspaceStatus").property("text") == "Email draft created"
