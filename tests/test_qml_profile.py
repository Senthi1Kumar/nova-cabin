"""Offscreen load of the profile tab: keypad rules, gating of the primary, action payloads, masking."""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QtMsgType, QUrl, Signal, qInstallMessageHandler
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine

from cabin.driver.sheet import TABS
from cabin.icons import IconProvider

ROOT = Path(__file__).resolve().parents[1]

IDLE = {"stage": "idle", "op": "", "id": "", "message": "", "caption": "", "failures": 0,
        "max_failures": 3, "phone_masked": "", "sim": False}
PROFILE = {
    "items": [
        {"id": "asha", "name": "Asha", "role": "driver", "phone_last4": "3210",
         "phone_masked": "•••• 3210", "face_linked": True},
        {"id": "ravi", "name": "Ravi", "role": "passenger", "phone_last4": "",
         "phone_masked": "", "face_linked": False},
    ],
    "faces": [{"id": "driver1", "name": "Asha face"}, {"id": "driver2", "name": "Ravi face"}],
    "confirm_sms": True,
    "change": IDLE,
}


class Assistant(QObject):
    actionTriggered = Signal(str, "QVariantMap")


class Rig:
    def __init__(self, name: str, prop: str, value: dict) -> None:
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
        self.obj.setProperty("height", 800)
        self.obj.setProperty(prop, value)
        self.app.processEvents()

    def find(self, name: str):
        return self.obj.findChild(QObject, name)

    def _call(self, fn: str):
        from PySide6.QtCore import Q_RETURN_ARG, QMetaObject
        return QMetaObject.invokeMethod(self.obj, fn, Q_RETURN_ARG("QVariant"))

    def call(self, target, fn: str, *args):
        from PySide6.QtCore import Q_ARG, QMetaObject
        QMetaObject.invokeMethod(target, fn, *[Q_ARG("QVariant", a) for a in args])
        self.app.processEvents()

    def set_profile(self, profile: dict) -> None:
        self.obj.setProperty("profile", profile)
        self.app.processEvents()


def _quiet(fn):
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


def _type(rig: Rig, text: str) -> None:
    pad = rig.find("phonePad")
    for ch in text:
        rig.call(pad, "press", ch)


def _text(rig: Rig) -> str:
    return str(rig._call("plainTexts"))


def test_keypad_plus_only_first():
    rig = Rig("PhoneKeypad.qml", "maxLength", 16)
    pad = rig.obj
    rig.call(pad, "press", "5")
    rig.call(pad, "press", "+")
    assert pad.property("value") == "5"
    rig.call(pad, "clear")
    rig.call(pad, "press", "+")
    rig.call(pad, "press", "+")
    rig.call(pad, "press", "9")
    assert pad.property("value") == "+9"
    rig.call(pad, "backspace")
    rig.call(pad, "backspace")
    assert pad.property("value") == ""
    for _ in range(20):
        rig.call(pad, "press", "1")
    assert pad.property("value") == "1" * 16
    rig.call(pad, "clear")
    pad.setProperty("allowPlus", False)
    rig.call(pad, "press", "+")
    assert pad.property("value") == ""


def test_primary_disabled_until_valid():
    rig = Rig("ProfileSheet.qml", "profile", PROFILE)
    btn = rig.find("verifyBtn")
    assert btn is not None and btn.property("primary") is True
    assert btn.property("enabled") is False
    _type(rig, "+9198765")
    assert btn.property("enabled") is False          # 7 digits
    _type(rig, "43210")
    assert rig.obj.property("phoneValid") is True
    assert btn.property("enabled") is True
    rig.call(rig.find("phonePad"), "clear")
    _type(rig, "+0123456789")                        # first digit 0
    assert btn.property("enabled") is False
    rig.call(rig.find("phonePad"), "clear")
    _type(rig, "919876543210")                       # no leading +
    assert btn.property("enabled") is False
    rig.call(rig.find("phonePad"), "clear")
    _type(rig, "+919876543210123")                   # 15 digits is the maximum
    assert btn.property("enabled") is True
    rig.call(rig.find("phonePad"), "press", "9")     # a 16th digit is not accepted
    assert rig.find("phonePad").property("value") == "+919876543210123"


def test_phone_submit_action_payload():
    rig = Rig("ProfileSheet.qml", "profile", PROFILE)
    _type(rig, "+919876543210")
    assert "+91 98765 43210" in _text(rig)
    rig.call(rig.obj, "submitPhone")
    assert rig.actions == [("driver_phone_submit", {"id": "asha", "phone": "+919876543210"})]
    assert rig.find("phonePad").property("value") == "+919876543210"   # kept until the change is done
    done = dict(PROFILE, change=dict(IDLE, stage="done", op="phone", id="asha", message="Phone updated (•••• 3210)"))
    rig.set_profile(done)
    assert rig.find("phonePad").property("value") == ""
    assert "98765" not in _text(rig)


def test_number_never_rendered_in_full_after_save():
    rig = Rig("ProfileSheet.qml", "profile", PROFILE)
    shown = _text(rig)
    assert "•••• 3210" in shown
    assert "No number" in shown
    assert "9876543210" not in shown and "+91" not in shown
    _type(rig, "+919876543210")
    rig.call(rig.obj, "submitPhone")
    done = dict(PROFILE, change=dict(IDLE, stage="done", op="phone", id="asha", message="Phone updated (•••• 3210)"))
    rig.set_profile(done)
    shown = _text(rig)
    assert "Phone updated (•••• 3210)" in shown
    assert "9876543210" not in shown and "98765" not in shown


def test_profile_page_remains_in_the_side_menu():
    assert TABS == ("face", "voice", "models", "cards", "memory", "profile", "apps")
    src = (ROOT / "qml" / "components" / "DriverSheet.qml").read_text()
    assert '"id": "profile"' in src and '"id": "apps"' in src
    assert 'root.driver.tab === "profile"' in src
    assert "ProfileSheet" in src


def test_code_stage_shows_code_entry():
    rig = Rig("ProfileSheet.qml", "profile", dict(
        PROFILE, change=dict(IDLE, stage="code", op="phone", id="asha", message="Enter the code sent to •••• 3210",
                             phone_masked="•••• 3210")))
    assert rig.find("codePad").property("visible") is True
    assert rig.find("phonePad").property("visible") is False
    assert rig.find("verifyBtn").property("visible") is False
    assert "Enter the code sent to •••• 3210" in _text(rig)
    pad = rig.find("codePad")
    for ch in "+12345678":
        rig.call(pad, "press", ch)
    assert pad.property("value") == "123456"                 # no "+", max 6
    rig.call(rig.obj, "submitCode")
    assert rig.actions == [("driver_phone_code", {"code": "123456"})]
    assert pad.property("value") == ""


def test_review_failures_and_cancel_and_sim_label():
    rig = Rig("ProfileSheet.qml", "profile", dict(
        PROFILE, change=dict(IDLE, stage="review", op="phone", id="asha", message="No face match",
                             failures=2, max_failures=3, sim=True)))
    shown = _text(rig)
    assert "No face match" in shown and "Failed attempts 2 of 3" in shown
    assert "Simulated check — not a real Face ID" in shown
    rig.call(rig.obj, "cancelChange")
    assert rig.actions[-1] == ("driver_phone_cancel", {})


def test_role_and_remove_actions():
    rig = Rig("ProfileSheet.qml", "profile", PROFILE)
    rig.call(rig.obj, "select", "ravi")
    rig.call(rig.obj, "chooseRole", "driver")
    assert rig.actions[-1] == ("driver_profile_make_driver", {"id": "ravi"})
    rig.call(rig.obj, "saveName")
    assert rig.actions[-1] == ("driver_profile_save", {"id": "ravi", "name": "Ravi", "role": "passenger"})
    assert rig.obj.property("confirmRemove") is False


def test_loads_without_qml_warnings():
    def run():
        rig = Rig("ProfileSheet.qml", "profile", PROFILE)
        rig.call(rig.obj, "beginAdd")
    assert not _quiet(run)


def test_face_chooser_sends_link_action():
    rig = Rig("ProfileSheet.qml", "profile", PROFILE)
    rig.call(rig.obj, "select", "ravi")
    assert "No face linked" in str(rig.find("faceRowText").property("text"))
    assert rig.obj.property("chipHeight") >= 60
    assert "Asha face" in _text(rig) and "Ravi face" in _text(rig)
    rig.call(rig.obj, "linkFace", "driver2")
    assert rig.actions == [("driver_profile_link_face", {"id": "ravi", "face_id": "driver2"})]
    linked = dict(PROFILE, items=[dict(PROFILE["items"][0]),
                                  dict(PROFILE["items"][1], face_id="driver2", face_name="Ravi face", face_linked=True)])
    rig.set_profile(linked)
    assert "Ravi face" in str(rig.find("faceRowText").property("text"))
    rig.call(rig.obj, "select", "asha")
    rig.actions.clear()
    rig.call(rig.obj, "linkFace", "driver2")                 # already on another profile
    assert rig.actions == []
    rig.set_profile(dict(linked, faces=[]))
    assert "Enroll a face in the Face tab first" in _text(rig)


def test_unlink_button_sends_action():
    rig = Rig("ProfileSheet.qml", "profile", PROFILE)
    rig.call(rig.obj, "select", "ravi")
    assert rig.find("unlinkBtn").property("visible") is False
    linked = dict(PROFILE, items=[dict(PROFILE["items"][0]),
                                  dict(PROFILE["items"][1], face_id="driver2", face_name="Ravi face", face_linked=True)])
    rig.set_profile(linked)
    btn = rig.find("unlinkBtn")
    assert btn.property("visible") is True and btn.property("height") >= 60
    rig.call(rig.obj, "unlinkFace")
    assert rig.actions == [("driver_profile_unlink_face", {"id": "ravi"})]
    rig.actions.clear()
    missing = dict(PROFILE, items=[dict(PROFILE["items"][0]),
                                   dict(PROFILE["items"][1], face_id="gone", face_linked=False, face_missing=True)])
    rig.set_profile(missing)
    assert "Linked face is missing" in str(rig.find("faceMissingText").property("text"))
    assert rig.find("faceMissingText").property("visible") is True
    rig.call(rig.obj, "unlinkFace")
    assert rig.actions == []


def test_typed_number_kept_after_refusal():
    rig = Rig("ProfileSheet.qml", "profile", PROFILE)
    _type(rig, "+919876543210")
    rig.call(rig.obj, "submitPhone")
    for stage in ("face", "review"):
        rig.set_profile(dict(PROFILE, change=dict(IDLE, stage=stage, op="phone", id="asha", message="No face match")))
    assert rig.find("phonePad").property("value") == "+919876543210"
    assert rig.find("verifyBtn").property("enabled") is True


def test_done_returns_to_idle_after_a_moment():
    rig = Rig("ProfileSheet.qml", "profile", PROFILE)
    timer = rig.find("doneTimer")
    assert timer.property("running") is False and timer.property("interval") == 3000
    rig.set_profile(dict(PROFILE, change=dict(IDLE, stage="done", op="link", id="asha", message="Face linked")))
    assert timer.property("running") is True
    from PySide6.QtCore import QMetaObject
    QMetaObject.invokeMethod(timer, "triggered")
    assert rig.actions[-1] == ("driver_phone_cancel", {})
