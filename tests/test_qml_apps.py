"""Apps page, Models page, and the driver-sheet side menu."""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Property, QObject, QUrl, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine
from PySide6.QtQuick import QQuickItem, QQuickWindow

from cabin.driver.sheet import TABS
from cabin.icons import IconProvider

ROOT = Path(__file__).resolve().parents[1]
SHOT = ROOT / ".docs" / "sdd" / "monday" / "shots" / "B2.png"

ORDER = ("face", "voice", "models", "cards", "memory", "profile", "apps")


class Assistant(QObject):
    actionTriggered = Signal(str, "QVariantMap")
    providersChanged = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._providers: dict = {}

    def _providers_get(self):
        return self._providers

    def set_providers(self, value) -> None:
        self._providers = dict(value)
        self.providersChanged.emit()

    providers = Property("QVariantMap", _providers_get, notify=providersChanged)


class Rig:
    def __init__(self, name: str) -> None:
        self.app = QGuiApplication.instance() or QGuiApplication([])
        self.engine = QQmlEngine()
        self.engine.addImportPath(str(ROOT / "qml"))
        self.engine.addImageProvider("icons", IconProvider())
        self.assistant = Assistant()
        self.actions: list[tuple[str, dict]] = []
        self.assistant.actionTriggered.connect(lambda k, p: self.actions.append((k, dict(p))))
        self.engine.rootContext().setContextProperty("assistant", self.assistant)
        self.comp = QQmlComponent(self.engine, QUrl.fromLocalFile(str(ROOT / "qml" / "components" / name)))
        assert self.comp.status() == QQmlComponent.Ready, self.comp.errorString()
        self.obj = self.comp.create()
        assert self.obj is not None, self.comp.errorString()
        self.obj.setProperty("width", 1600)
        self.obj.setProperty("height", 900)
        self.window = QQuickWindow()
        self.window.setColor("#050913")
        self.obj.setParentItem(self.window.contentItem())
        self.window.resize(1600, 900)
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

    def call(self, fn: str, *args):
        from PySide6.QtCore import Q_ARG, QMetaObject
        QMetaObject.invokeMethod(self.obj, fn, *[Q_ARG("QVariant", a) for a in args])
        self.app.processEvents()

    def set(self, prop: str, value) -> None:
        self.obj.setProperty(prop, value)
        self.app.processEvents()


def test_menu_has_all_tabs_in_order():
    assert TABS == ORDER
    rig = Rig("DriverSheet.qml")
    assert rig.find("biometricsHeader") is not None
    assert rig.find("biometricsHeader").property("y") < rig.find("tab_face").property("y")
    ys = []
    for tab in ORDER:
        item = rig.find(f"tab_{tab}")
        assert item is not None, tab
        assert item.property("height") >= 60
        ys.append(item.property("y"))
    assert ys == sorted(ys)
    assert rig.find("tab_face").property("y") < rig.find("tab_voice").property("y") < rig.find("tab_models").property("y")
    rig.call("showTab", "apps")
    assert rig.actions[-1] == ("driver_tab", {"tab": "apps"})


def _services():
    return {
        "gmail": {"granted": False, "enabled": False, "needs_permission": False},
        "drive": {"granted": True, "enabled": False, "needs_permission": False},
        "calendar": {"granted": True, "enabled": True, "needs_permission": False},
        "contacts": {"granted": False, "enabled": False, "needs_permission": True},
        "tasks": {"granted": False, "enabled": False, "needs_permission": False},
        "slides": {"granted": False, "enabled": False, "needs_permission": False},
        "chat": {"granted": False, "enabled": False, "needs_permission": False},
        "docs": {"granted": False, "enabled": False, "needs_permission": False},
        "sheets": {"granted": False, "enabled": False, "needs_permission": False},
    }


def test_apps_row_states_signin_turnon_connected():
    rig = Rig("AppsSheet.qml")
    rig.set("profileId", "asha")
    rig.set("email", "a…@elevatics.ai")
    rig.set("services", _services())
    assert rig.find("app_gmail_action").property("text") == "Connect"
    assert rig.find("app_drive_action").property("text") == "Turn on"
    assert rig.find("app_calendar_status") is None
    assert rig.find("app_calendar_connected").property("text") == "Connected"
    assert rig.find("app_gmail_connected").property("text") == ""
    assert rig.find("signedInAs").property("text") == "Signed in as a…@elevatics.ai"
    assert rig.find("app_calendar_action").property("text") == "Turn off"
    assert rig.find("app_contacts") is not None
    assert rig.find("app_contacts_action").property("text") == "Reconnect"
    heights = []
    for name in ("gmail", "drive", "calendar", "tasks", "contacts", "slides", "chat", "docs", "sheets"):
        row = rig.find(f"app_{name}")
        assert row is not None and row.property("height") >= 60
        heights.append(row.property("height"))
    assert len(set(heights)) == 1
    rig.set("busy", True)
    assert rig.find("googleWait").property("text") == "Waiting for Google…"
    assert rig.find("googleWaitCancel") is not None


def test_apps_connect_payload_has_service():
    rig = Rig("AppsSheet.qml")
    rig.set("profileId", "asha")
    rig.set("email", "a…@elevatics.ai")
    rig.set("services", _services())
    rig.call("tap", "gmail")
    rig.call("tap", "contacts")
    rig.call("tap", "drive")
    rig.call("tap", "calendar")
    assert ("driver_google_disable", {"id": "asha", "service": "calendar"}) not in rig.actions
    rig.call("confirmOff", "calendar")
    assert rig.actions == [
        ("driver_google_connect", {"id": "asha", "service": "gmail"}),
        ("driver_google_connect", {"id": "asha", "service": "contacts"}),
        ("driver_google_enable", {"id": "asha", "service": "drive"}),
        ("driver_google_disable", {"id": "asha", "service": "calendar"}),
    ]
    for _key, payload in rig.actions:
        assert "face" not in payload and "phone" not in payload and "code" not in payload


def test_models_select_payload():
    rig = Rig("ModelsSheet.qml")
    rig.assistant.set_providers({
        "llm": "OpenRouter · alpha", "stt": "Nemotron (streaming)", "tts": "Kokoro"})
    rig.set("models", {
        "choices": ["alpha", "beta"], "current": "alpha",
        "stt_provider": "nemotron", "wake": ""})
    assert rig.find("prov_llm").property("text") == "OpenRouter · alpha"
    assert rig.find("prov_stt").property("text") == "Nemotron (streaming)"
    assert rig.find("prov_tts").property("text") == "Kokoro"
    assert rig.find("asrValue").property("text") == "nemotron"
    assert rig.find("wakeValue").property("text") == "Off"
    assert rig.find("modelBtn_1").property("text") == "beta"
    src = (ROOT / "qml" / "components" / "ModelsSheet.qml").read_text()
    assert src.count("textFormat: Text.PlainText") >= 5
    rig.call("choose", "beta")
    assert rig.actions == [("driver_model_select", {"model": "beta"})]


def test_manage_lists_only_granted_services():
    rig = Rig("AppsSheet.qml")
    rig.set("profileId", "asha")
    rig.set("email", "a…@elevatics.ai")
    rig.set("services", _services())
    assert rig.find("connectedSummary").property("text") == "1 connected ›"
    assert rig.find("manage_calendar") is None
    rig.call("openManage")
    assert rig.find("manageTitle").property("text") == "Manage apps"
    assert rig.find("manageCrumb").property("text") == "Apps"
    assert rig.find("manage_calendar") is not None
    assert rig.find("manage_drive") is not None
    assert rig.find("manage_gmail") is None
    assert rig.find("manage_contacts") is None
    assert rig.find("manage_calendar_status").property("text") == "Connected"
    assert rig.find("manage_drive_status").property("text") == "Turned off"
    rig.call("closeManage")
    assert rig.find("manageTitle").property("visible") is False
    assert rig.find("manage_calendar") is None


def test_apps_page_screenshot():
    rig = Rig("DriverSheet.qml")
    rig.assistant.set_providers({"llm": "OpenRouter · alpha", "stt": "Nemotron (streaming)", "tts": "Kokoro"})
    rig.set("driver", {
        "open": True, "tab": "apps",
        "state": {
            "profile": {"items": [{
                "id": "asha", "name": "Asha", "role": "driver",
                "google": {"email": "asha@elevatics.ai", "busy": False, "error": "",
                           "services": _services()}}]},
            "notice": "", "pending": None,
            "models": {"choices": ["alpha", "beta"], "current": "alpha",
                       "stt_provider": "nemotron", "wake": ""},
        },
    })
    assert rig.find("app_gmail") is not None
    SHOT.parent.mkdir(parents=True, exist_ok=True)
    image = rig.window.grabWindow()
    assert not image.isNull()
    assert image.save(str(SHOT))
    rig.window.close()
