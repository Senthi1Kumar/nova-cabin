"""Face-ID-gated profile changes, with fake verifier and code service on temporary vault, key and data dirs."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from cabin import vault
from cabin.config import Settings
from cabin.driver import phone_change
from cabin.driver.phone_change import PhoneChange
from cabin.driver.profiles import Profiles, normalise_phone
from cabin.driver.sheet import DriverSheet
from cabin.flows import adapters

NEW = "+91 98765 43210"
NEW_E164 = "+919876543210"
OLD = "+14155550100"


def _sub(path, name):
    sub = path / name
    sub.mkdir()
    return sub


def run(coro):
    return asyncio.run(coro)


class FakeVerifier:
    """Stands in for the DriveOS face verifier: ``outcome`` picks what the camera saw."""

    def __init__(self, outcome="ok", user="face_dad", boom=False, slow=False):
        self.outcome, self.user, self.boom, self.slow = outcome, user, boom, slow
        self.rung = SimpleNamespace(last=None, _expected=lambda: "other")
        self.expected_seen = None
        self.calls = 0

    async def verify(self, timeout):
        self.calls += 1
        self.expected_seen = self.rung._expected()
        if self.boom:
            raise RuntimeError("camera exploded")
        if self.slow:
            await asyncio.sleep(10)
        if self.outcome == "ok":
            self.rung.last = SimpleNamespace(matched=True, user_id=self.user, spoof_detected=False)
            return SimpleNamespace(success=True, detail="")
        if self.outcome == "spoof":
            self.rung.last = SimpleNamespace(matched=False, user_id=None, spoof_detected=True)
            return SimpleNamespace(success=False, detail="spoof")
        self.rung.last = SimpleNamespace(matched=False, user_id=None, spoof_detected=False)
        return SimpleNamespace(success=False, detail="Face didn't match")


class FakeBridge:
    def __init__(self, verifier=None, simulated=False):
        self.verifier, self.simulated = verifier, simulated
        self.hosts = []

    def verifier_for(self, method, host):
        assert method == "face"
        self.hosts.append(host)
        return self.verifier


class FakeOtp:
    def __init__(self, good="123456"):
        self.good, self.sent, self.checked = good, [], []

    async def issue(self, phone, purpose):
        self.sent.append(phone)
        return SimpleNamespace(challenge_id="c1", attempts_left=3)

    async def verify(self, challenge_id, code):
        self.checked.append(code)
        return SimpleNamespace(success=code == self.good, detail="")


class Rig:
    def __init__(self, tmp_path, monkeypatch, *, verifier="default", simulated=False, explicit_sim=False,
                 confirm_sms=True, otp="default", faces=None):
        key = tmp_path / "keys" / "vault.key"
        monkeypatch.setenv(vault.KEY_ENV, str(key))
        root = tmp_path / "root"
        root.mkdir()
        data = tmp_path / "data"
        data.mkdir()
        self.vault, self.key = vault.vault_path(root), key
        vault.write({"OPENROUTER_API_KEY": "sk-test"}, self.vault, key)
        self.cfg = Settings({"PHONE_CONFIRM_SMS": "true" if confirm_sms else "false"})
        self.events = []
        self.engine = SimpleNamespace(
            cfg=self.cfg, explicit_sim=explicit_sim, action_handlers={}, emit=lambda k, v: self.events.append((k, v)),
            payment=SimpleNamespace(phone=OLD, bridge=FakeBridge(
                FakeVerifier() if verifier == "default" else verifier, simulated)))
        self.verifier = self.engine.payment.bridge.verifier
        self.profiles = Profiles(data, vault_root=root, cfg=self.cfg, key=key, engine=self.engine)
        self.profiles.upsert("dad", "Dad", "driver")
        self.profiles.upsert("kid", "Kid", "passenger")
        self.profiles.set_phone("dad", OLD)
        self.faces = {"dad": "face_dad", "kid": "face_kid"} if faces is None else faces
        self.otp = FakeOtp() if otp == "default" else otp
        self.notices = []
        self.change = PhoneChange(self.engine, self.profiles, face_user=self.faces.get,
                                  otp_factory=lambda: self.otp, on_notice=self.notices.append, timeout_s=0.5)

    def secrets(self):
        return vault.read(self.vault, self.key)

    def go(self, coro):
        async def both():
            await coro
            await self.change.wait()
        run(both())


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


def old_number_intact(r):
    s = r.secrets()
    assert s["PHONE_dad"] == s["DRIVER_PHONE"] == OLD
    assert r.engine.payment.phone == OLD


def test_change_requires_verified_face(rig):
    rig.go(rig.change.submit_phone("dad", NEW))
    assert rig.verifier.calls == 1
    assert rig.verifier.expected_seen == "face_dad"            # the check is for this profile's own face
    assert rig.change.stage == "code"
    old_number_intact(rig)                                      # not written before the code passes
    assert rig.otp.sent == [NEW_E164]
    run(rig.change.submit_code("123456"))
    assert rig.change.stage == "done"
    assert rig.secrets()["PHONE_dad"] == NEW_E164


def test_spoof_or_no_match_refuses_and_vault_unchanged(rig):
    for outcome in ("spoof", "nomatch"):
        rig.verifier.outcome = outcome
        rig.go(rig.change.submit_phone("dad", NEW))
        assert rig.change.stage == "review" and rig.change.message
        old_number_intact(rig)
    assert rig.otp.sent == []
    rig.verifier.boom = True
    rig.go(rig.change.submit_phone("dad", NEW))
    assert rig.change.stage == "cancelled"                      # third failure
    old_number_intact(rig)


def test_face_of_a_different_enrolled_user_is_refused(rig):
    rig.verifier.user = "face_kid"                              # a real, enrolled face, but not Dad's
    rig.go(rig.change.submit_phone("dad", NEW))
    assert rig.change.stage == "review" and "doesn't belong" in rig.change.message
    assert rig.otp.sent == []
    old_number_intact(rig)


def test_no_camera_refuses(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, verifier=None)
    r.go(r.change.submit_phone("dad", NEW))
    assert r.change.stage == "review" and "camera" in r.change.message
    assert r.change.failures == 0                               # not a failed attempt
    old_number_intact(r)


def test_no_linked_face_refuses_with_link_hint(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, faces={})
    r.go(r.change.submit_phone("dad", NEW))
    assert r.change.stage == "review" and r.change.message == "Enroll your face in the Face tab first."
    assert r.verifier.calls == 0
    old_number_intact(r)


def test_simulated_bridge_refused_unless_started_with_sim(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, verifier=FakeVerifier(), simulated=True, explicit_sim=False)
    r.go(r.change.submit_phone("dad", NEW))
    assert r.change.stage == "review" and r.verifier.calls == 0
    old_number_intact(r)
    s = Rig(_sub(tmp_path, "b"), monkeypatch, verifier=FakeVerifier(), simulated=True, explicit_sim=True, faces={})
    s.go(s.change.submit_phone("dad", NEW))
    assert s.change.stage == "code" and s.change.caption == phone_change.SIM_LABEL


def test_sms_code_wrong_keeps_old_number(rig):
    rig.go(rig.change.submit_phone("dad", NEW))
    run(rig.change.submit_code("000000"))
    assert rig.change.stage == "review" and rig.change.failures == 1
    old_number_intact(rig)
    assert rig.profiles.all()[0]["phone_last4"] == OLD[-4:]


def test_success_updates_vault_and_payment_phone(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, confirm_sms=False)
    r.go(r.change.submit_phone("dad", NEW))
    assert r.change.stage == "done" and r.change.message == "Phone updated (•••• 3210)"
    s = r.secrets()
    assert s["PHONE_dad"] == s["DRIVER_PHONE"] == NEW_E164
    assert r.engine.payment.phone == NEW_E164
    assert r.cfg.get("DRIVER_PHONE") == NEW_E164
    assert NEW_E164 not in json.dumps(r.change.state())


def test_three_failures_cancel(rig):
    rig.verifier.outcome = "nomatch"
    for _ in range(3):
        rig.go(rig.change.submit_phone("dad", NEW))
    assert rig.change.stage == "cancelled" and rig.change.failures == 3
    old_number_intact(rig)


def test_cancel_at_any_stage(rig):
    rig.go(rig.change.submit_phone("dad", NEW))
    assert rig.change.stage == "code"
    run(rig.change.cancel())
    assert rig.change.stage == "idle"
    with pytest.raises(ValueError):
        run(rig.change.submit_code("123456"))
    old_number_intact(rig)

    async def mid_scan():
        rig.verifier.slow = True
        await rig.change.submit_phone("dad", NEW)
        await asyncio.sleep(0.05)
        assert rig.change.stage == "face"
        await rig.change.cancel()
        await rig.change.wait()
    run(mid_scan())
    assert rig.change.stage == "idle"
    old_number_intact(rig)


def test_make_driver_needs_the_incoming_drivers_face(rig):
    rig.profiles.set_phone("kid", "+14155550111")
    rig.verifier.user = "face_dad"                              # the current driver's face is not enough
    rig.go(rig.change.make_driver("kid"))
    assert rig.change.stage == "review"
    assert {p["id"]: p["role"] for p in rig.profiles.all()} == {"dad": "driver", "kid": "passenger"}
    assert rig.secrets()["DRIVER_PHONE"] == OLD
    rig.verifier.user = "face_kid"
    rig.go(rig.change.make_driver("kid"))
    assert rig.verifier.expected_seen == "face_kid"
    assert rig.change.stage == "done"
    assert {p["id"]: p["role"] for p in rig.profiles.all()} == {"dad": "passenger", "kid": "driver"}
    assert rig.secrets()["DRIVER_PHONE"] == "+14155550111"


def test_remove_with_number_is_gated(rig):
    rig.profiles.set_phone("kid", "+14155550111")
    rig.verifier.outcome = "nomatch"
    rig.go(rig.change.remove("kid"))
    assert rig.change.stage == "review"
    assert "PHONE_kid" in rig.secrets() and len(rig.profiles.all()) == 2
    rig.verifier.outcome, rig.verifier.user = "ok", "face_kid"
    rig.go(rig.change.remove("kid"))
    assert rig.change.stage == "done"
    assert "PHONE_kid" not in rig.secrets() and [p["id"] for p in rig.profiles.all()] == ["dad"]


def test_remove_without_number_needs_no_face(rig):
    rig.profiles.upsert("pal", "Pal", "passenger")
    run(rig.change.remove("pal"))
    assert rig.verifier.calls == 0 and [p["id"] for p in rig.profiles.all()] == ["dad", "kid"]


def test_first_number_set_rebuilds_the_otp_adapter(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, confirm_sms=False)
    r.profiles.remove("dad")                                    # a driver with no number yet
    r.profiles.upsert("dad", "Dad", "driver")
    r.cfg.set("DRIVER_PHONE", None)
    for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_VERIFY_SERVICE_SID"):
        r.cfg.set(k, "x")
    monkeypatch.setattr(adapters, "TwilioVerifyService", lambda *a, **k: SimpleNamespace(tag="verify"))
    used = []
    r.engine.flows = SimpleNamespace(verify=None)
    r.engine.payment.use_otp = used.append
    assert adapters.build_verify(r.cfg) is None                 # no number yet, so none at startup
    r.go(r.change.submit_phone("dad", NEW))
    assert r.change.stage == "done"
    assert r.engine.flows.verify is not None and len(used) == 1
    assert r.engine.payment.sms_code is True and r.engine.payment.phone == NEW_E164


def test_sheet_actions_and_snapshot_hide_the_number(rig, tmp_path):
    sheet = DriverSheet(rig.engine, wallet=SimpleNamespace(public=lambda: []), home=tmp_path / "bio",
                        voice=SimpleNamespace(state=lambda: {}, refresh=_noop),
                        face=SimpleNamespace(state=lambda: {}, refresh=_noop),
                        memory=SimpleNamespace(snapshot=lambda: {}, refresh=_noop),
                        profiles=rig.profiles, face_user=rig.faces.get, otp_factory=lambda: rig.otp)
    h = rig.engine.action_handlers
    run(h["driver_tab"]({"tab": "profile"}))
    assert sheet.tab == "profile"
    run(h["driver_profile_save"]({"id": "dad", "name": "Daddy", "role": "passenger"}))
    assert "driver" in sheet.notice
    run(h["driver_profile_save"]({"id": "dad", "name": "Daddy", "role": "driver"}))
    assert sheet.snapshot()["state"]["profile"]["items"][0]["name"] == "Daddy"

    async def flow():
        await h["driver_phone_submit"]({"id": "dad", "phone": NEW})
        await sheet.change.wait()
        assert sheet.snapshot()["state"]["profile"]["change"]["stage"] == "code"
        await h["driver_phone_code"]({"code": "123456"})
    run(flow())
    snap = sheet.snapshot()["state"]["profile"]
    assert snap["change"]["stage"] == "done" and "3210" in sheet.notice
    assert snap["items"][0] == {"id": "dad", "name": "Daddy", "role": "driver", "phone_last4": "3210",
                                "phone_masked": "•••• 3210", "face_linked": True, "face_id": "", "face_name": "", "face_missing": False,
                                "google": {"available": False, "connected": False, "email": "", "busy": False, "error": ""}}
    assert NEW_E164 not in json.dumps(sheet.snapshot()) and "98765" not in json.dumps(sheet.snapshot())
    run(h["driver_phone_cancel"]({}))
    assert sheet.snapshot()["state"]["profile"]["change"]["stage"] == "idle"


async def _noop():
    return None


def _linkable(tmp_path, monkeypatch, **kw):
    """A rig where face profiles F1/F2/F3 map to camera users, and persons resolve through their linked face."""
    r = Rig(tmp_path, monkeypatch, **kw)
    users = {"F1": "face_dad", "F2": "face_kid", "F3": "face_x"}
    r.users = users
    r.deleted = []

    async def delete_face(fid):
        r.deleted.append(fid)
        users.pop(fid, None)
    r.change = PhoneChange(r.engine, r.profiles, face_user=lambda pid: users.get(_face_of(r, pid)),
                           face_lookup=users.get, face_delete=delete_face, otp_factory=lambda: r.otp, on_notice=r.notices.append,
                           timeout_s=0.5)
    return r


def _face_of(r, pid):
    return next(p["face_id"] for p in r.profiles.all() if p["id"] == pid)


def test_link_face_requires_that_face(tmp_path, monkeypatch):
    r = _linkable(tmp_path, monkeypatch)
    r.verifier.user = "face_kid"                                # not the face being linked
    r.go(r.change.link_face("dad", "F1"))
    assert r.change.stage == "review" and "doesn't belong" in r.change.message
    assert _face_of(r, "dad") == ""
    r.verifier.user = "face_dad"
    r.go(r.change.link_face("dad", "F1"))
    assert r.verifier.expected_seen == "face_dad"
    assert r.change.stage == "done" and r.change.message == "Face linked"
    assert _face_of(r, "dad") == "F1"


def test_relink_requires_current_face(tmp_path, monkeypatch):
    r = _linkable(tmp_path, monkeypatch)
    r.profiles.link_face("dad", "F1")
    r.verifier.user = "face_kid"                                # someone else, even an enrolled one
    r.go(r.change.link_face("dad", "F1"))
    assert r.change.stage == "review" and _face_of(r, "dad") == "F1"
    assert r.verifier.expected_seen == "face_dad"               # the current owner is the one checked
    with pytest.raises(ValueError, match="re-link"):            # a different face cannot replace the link
        run(r.change.link_face("dad", "F3"))
    assert _face_of(r, "dad") == "F1" and r.verifier.calls == 1


def test_face_linked_to_one_profile_only(tmp_path, monkeypatch):
    r = _linkable(tmp_path, monkeypatch)
    r.profiles.link_face("dad", "F1")
    with pytest.raises(ValueError, match="already linked"):
        run(r.change.link_face("kid", "F1"))
    with pytest.raises(ValueError, match="already linked"):
        r.profiles.link_face("kid", "F1")
    assert _face_of(r, "kid") == "" and r.verifier.calls == 0


def test_gate_uses_linked_face_id_not_profile_id(tmp_path, monkeypatch):
    r = _linkable(tmp_path, monkeypatch)
    r.profiles.link_face("dad", "F1")
    r.users["dad"] = "face_wrong"                               # an id that coincides with the profile id is ignored
    r.go(r.change.submit_phone("dad", NEW))
    assert r.verifier.expected_seen == "face_dad" and r.change.stage == "code"
    r2 = _linkable(_sub(tmp_path, "b"), monkeypatch)            # no face linked: refused though "dad" has a user
    r2.users["dad"] = "face_dad"
    r2.go(r2.change.submit_phone("dad", NEW))
    assert r2.change.message == "Enroll your face in the Face tab first." and r2.verifier.calls == 0


def test_sheet_face_user_default_follows_face_id(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    sheet = DriverSheet(r.engine, wallet=SimpleNamespace(public=lambda: []), home=tmp_path / "bio",
                        voice=SimpleNamespace(state=lambda: {}, refresh=_noop),
                        face=SimpleNamespace(state=lambda: {"profiles": [{"id": "driver1", "name": "Asha", "linked": True}]},
                                             refresh=_noop),
                        memory=SimpleNamespace(snapshot=lambda: {}, refresh=_noop), profiles=r.profiles,
                        face_lookup={"driver1": "u7"}.get, otp_factory=lambda: r.otp)
    assert sheet._face_user("dad") is None
    r.profiles.link_face("dad", "driver1")
    assert sheet._face_user("dad") == "u7"
    snap = sheet.snapshot()["state"]["profile"]
    assert snap["faces"] == [{"id": "driver1", "name": "Asha"}]
    assert snap["items"][0]["face_name"] == "Asha" and snap["items"][0]["face_id"] == "driver1"
    assert snap["items"][1]["face_name"] == ""


def test_old_profiles_json_without_face_id_loads(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    path = r.profiles.path
    rows = [{"id": "dad", "name": "Dad", "role": "driver", "phone_last4": "0100"}]
    path.write_text(json.dumps(rows))
    again = Profiles(path.parent, vault_root=tmp_path / "root", cfg=r.cfg, key=r.key)
    assert again.all()[0]["face_id"] == "" and again.all()[0]["name"] == "Dad"
    again.link_face("dad", "driver1")
    assert Profiles(path.parent, vault_root=tmp_path / "root", cfg=r.cfg, key=r.key).all()[0]["face_id"] == "driver1"
    again.upsert("dad", "Daddy", "driver")                      # a name edit keeps the link
    assert again.all()[0]["face_id"] == "driver1"


def test_delete_linked_face_needs_that_face(tmp_path, monkeypatch):
    r = _linkable(tmp_path, monkeypatch)
    r.profiles.link_face("dad", "F1")
    r.verifier.user = "face_kid"                                # someone else at the camera
    r.go(r.change.delete_face("dad", "F1"))
    assert r.change.stage == "review" and r.deleted == [] and _face_of(r, "dad") == "F1"
    assert r.verifier.expected_seen == "face_dad"
    r.verifier.user = "face_dad"
    r.go(r.change.delete_face("dad", "F1"))
    assert r.change.stage == "done" and r.deleted == ["F1"] and _face_of(r, "dad") == ""


def test_delete_unlinked_face_keeps_tap_confirm(tmp_path, monkeypatch):
    r = _linkable(tmp_path, monkeypatch)
    r.profiles.link_face("dad", "F1")
    face = SimpleNamespace(state=lambda: {"profiles": [{"id": "F3", "name": "Guest"}, {"id": "F1", "name": "Dad"}]},
                           delete=r.change._face_delete)
    sheet = DriverSheet(r.engine, wallet=None, voice=SimpleNamespace(state=lambda: {}), face=face,
                        memory=SimpleNamespace(snapshot=lambda: {}), home=tmp_path / "bio", profiles=r.profiles,
                        face_user=lambda pid: r.users.get(_face_of(r, pid)), face_lookup=r.users.get)
    run(sheet._face_delete({"profile_id": "F3"}))
    assert sheet.pending and sheet.pending["kind"] == "face_delete" and sheet.change.stage == "idle"
    run(sheet._confirm({}))
    assert r.deleted == ["F3"]
    r.verifier.slow = True
    run(sheet._face_delete({"profile_id": "F1"}))              # linked: no tap confirm, the gate starts
    assert sheet.pending is None and sheet.change.stage == "face" and sheet.change.op == "face_delete"
    run(sheet.change.cancel())
    assert _face_of(r, "dad") == "F1"


def test_unlink_needs_current_face(tmp_path, monkeypatch):
    r = _linkable(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="No face is linked"):
        run(r.change.unlink_face("dad"))
    r.profiles.link_face("dad", "F1")
    r.verifier.user = "face_kid"
    r.go(r.change.unlink_face("dad"))
    assert r.change.stage == "review" and _face_of(r, "dad") == "F1"
    r.verifier.user = "face_dad"
    r.go(r.change.unlink_face("dad"))
    assert r.change.stage == "done" and _face_of(r, "dad") == "" and r.deleted == []


def test_stale_link_cannot_be_relinked(tmp_path, monkeypatch):
    r = _linkable(tmp_path, monkeypatch)
    r.profiles.link_face("dad", "F1")
    r.users.pop("F1")                                           # the face vanished outside the app
    with pytest.raises(ValueError, match="Linked face is missing"):
        run(r.change.link_face("dad", "F3"))
    with pytest.raises(ValueError, match="Linked face is missing"):
        run(r.change.unlink_face("dad"))
    assert _face_of(r, "dad") == "F1" and r.verifier.calls == 0
    sheet = DriverSheet(r.engine, wallet=None, voice=SimpleNamespace(state=lambda: {}),
                        face=SimpleNamespace(state=lambda: {"profiles": []}),
                        memory=SimpleNamespace(snapshot=lambda: {}), home=tmp_path / "bio", profiles=r.profiles,
                        face_user=lambda pid: r.users.get(_face_of(r, pid)), face_lookup=r.users.get)
    item = next(i for i in sheet.snapshot()["state"]["profile"]["items"] if i["id"] == "dad")
    assert item["face_missing"] is True


class F455LikeVerifier:
    """Mimics DriveOS's F455 rung order: the camera answers (match + liveness), then the rung compares the
    matched user with ``expected_user``, read only after the camera answered."""

    def __init__(self, user="face_dad", spoof=False):
        self.calls = 0
        outer = self

        class Client:
            def authenticate(self, t):
                outer.calls += 1
                ok = not spoof
                return SimpleNamespace(matched=ok, user_id=user if ok else None, spoof_detected=spoof)
        self.rung = SimpleNamespace(client=Client(), _expected=lambda: "other", last=None)

    async def verify(self, timeout):
        r = self.rung.client.authenticate(timeout)
        want = self.rung._expected()
        if r.matched and r.user_id != want:
            r.matched = False
        self.rung.last = r
        return SimpleNamespace(success=bool(r.matched), detail="" if r.matched else "Face didn't match")


def _identify_rig(tmp_path, monkeypatch, face_ids, users, verifier):
    r = _linkable(tmp_path, monkeypatch)
    r.users.clear()
    r.users.update(users)
    r.change._face_ids = lambda: list(face_ids)
    r.engine.payment.bridge.verifier = verifier
    r.verifier = verifier
    return r


def test_live_face_is_recognised_and_linked_without_choosing(tmp_path, monkeypatch):
    v = F455LikeVerifier(user="face_dad")
    r = _identify_rig(tmp_path, monkeypatch, ["F1", "F2"], {"F1": "face_dad", "F2": "face_x"}, v)
    r.go(r.change.submit_phone("dad", NEW))
    assert r.change.stage == "code"
    r.go(r.change.submit_code("123456"))
    assert r.change.stage == "done" and _face_of(r, "dad") == "F1"
    assert r.secrets()["DRIVER_PHONE"] == normalise_phone(NEW)
    assert not hasattr(v.rung.client, "__dict__") or "authenticate" not in vars(v.rung.client)   # undone


def test_recognised_face_owned_by_another_profile_is_refused(tmp_path, monkeypatch):
    v = F455LikeVerifier(user="face_kid")
    r = _identify_rig(tmp_path, monkeypatch, ["F1", "F2"], {"F1": "face_dad", "F2": "face_kid"}, v)
    r.profiles.link_face("kid", "F2")
    r.go(r.change.submit_phone("dad", NEW))
    assert r.change.stage == "review" and "doesn't belong" in r.change.message
    assert _face_of(r, "dad") == ""
    old_number_intact(r)


def test_unenrolled_or_spoofed_face_links_nothing(tmp_path, monkeypatch):
    for v in (F455LikeVerifier(user="stranger"), F455LikeVerifier(spoof=True)):
        sub = _sub(tmp_path, f"t{id(v)}")
        r = _identify_rig(sub, monkeypatch, ["F1"], {"F1": "face_dad"}, v)
        r.go(r.change.submit_phone("dad", NEW))
        assert r.change.stage == "review" and _face_of(r, "dad") == ""
        old_number_intact(r)


def test_no_free_face_asks_to_enroll(tmp_path, monkeypatch):
    v = F455LikeVerifier(user="face_kid")
    r = _identify_rig(tmp_path, monkeypatch, ["F2"], {"F2": "face_kid"}, v)
    r.profiles.link_face("kid", "F2")
    r.go(r.change.submit_phone("dad", NEW))
    assert r.change.message == "Enroll your face in the Face tab first." and v.calls == 0
    old_number_intact(r)


def test_linked_profile_still_requires_its_own_face(tmp_path, monkeypatch):
    v = F455LikeVerifier(user="face_x")
    r = _identify_rig(tmp_path, monkeypatch, ["F1", "F3"], {"F1": "face_dad", "F3": "face_x"}, v)
    r.profiles.link_face("dad", "F1")
    r.go(r.change.submit_phone("dad", NEW))
    assert r.change.stage == "review" and _face_of(r, "dad") == "F1"
    old_number_intact(r)


def test_twilio_trial_refusal_is_explained_and_not_counted(tmp_path, monkeypatch):
    from cabin.flows.adapters import VerifyOtpService

    class TrialVerify:
        last_error = None

        async def start(self, phone):
            self.last_error = 21608
            return False

        async def check(self, phone, code):
            return "denied"
    r = Rig(tmp_path, monkeypatch, otp=VerifyOtpService(TrialVerify()))
    r.go(r.change.submit_phone("dad", NEW))
    assert r.change.stage == "review" and "verified in the Twilio console" in r.change.message
    assert r.change.failures == 0
    old_number_intact(r)
