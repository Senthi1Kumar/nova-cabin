"""Face consent notice and the presence re-check interval."""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QUrl, Q_ARG, QMetaObject, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine
from PySide6.QtQuick import QQuickItem, QQuickWindow

from cabin.driver.consent import VERSION, ConsentStore
from cabin.icons import IconProvider

ROOT = Path(__file__).resolve().parents[1]


class Assistant(QObject):
    actionTriggered = Signal(str, "QVariantMap")

    def __init__(self) -> None:
        super().__init__()
        self.actions: list[tuple[str, dict]] = []
        self.actionTriggered.connect(lambda k, p: self.actions.append((k, dict(p))))


class Rig:
    def __init__(self) -> None:
        self.app = QGuiApplication.instance() or QGuiApplication([])
        self.engine = QQmlEngine()
        self.engine.addImportPath(str(ROOT / "qml"))
        self.engine.addImageProvider("icons", IconProvider())
        self.assistant = Assistant()
        self.engine.rootContext().setContextProperty("assistant", self.assistant)
        self.comp = QQmlComponent(self.engine, QUrl.fromLocalFile(str(ROOT / "qml" / "components" / "EnrollFace.qml")))
        assert self.comp.status() == QQmlComponent.Ready, self.comp.errorString()
        self.obj = self.comp.create()
        assert self.obj is not None, self.comp.errorString()
        self.obj.setProperty("width", 900)
        self.obj.setProperty("height", 800)
        self.window = QQuickWindow()
        self.window.setColor("#050913")
        self.obj.setParentItem(self.window.contentItem())
        self.window.resize(900, 800)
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
        QMetaObject.invokeMethod(self.obj, fn, *[Q_ARG("QVariant", a) for a in args])
        self.app.processEvents()

    def set(self, prop: str, value) -> None:
        self.obj.setProperty(prop, value)
        self.app.processEvents()


def test_consent_required_before_enroll(tmp_path):
    rig = Rig()
    rig.set("consent", False)
    rig.set("face", {"stage": "", "profiles": [], "degraded": False, "full": False, "busy": False})
    assert rig.find("consentAgree").property("height") >= 60
    for name in ("consentStored", "consentPurpose", "consentRetention", "consentDelete"):
        text = rig.find(name).property("text")
        assert isinstance(text, str) and text
    rig.call("enroll", "Asha")
    assert rig.assistant.actions == []
    rig.call("agree")
    assert rig.assistant.actions == [("driver_consent", {"kind": "face", "value": True})]
    store = ConsentStore(tmp_path)
    store.set("face", True)
    assert store.get("face") is True and store.version() == VERSION
    assert store.all() == {"voice": False, "face": True}
    rig.set("consent", True)
    rig.call("enroll", "Asha")
    assert rig.assistant.actions[-1] == ("driver_face_start", {"name": "Asha"})


def test_interval_selector_payload():
    rig = Rig()
    rig.set("consent", True)
    for minutes in (5, 10, 15):
        button = rig.find(f"intervalBtn_{minutes}")
        assert button is not None and button.property("height") >= 60
    rig.call("pickInterval", 15)
    rig.call("pickInterval", 5)
    assert rig.assistant.actions == [
        ("presence_interval", {"minutes": 15}),
        ("presence_interval", {"minutes": 5}),
    ]
