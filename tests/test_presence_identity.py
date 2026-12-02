from types import SimpleNamespace

from aio_helper import aio

from cabin.presence.identity import F455Identity
from cabin.presence.plugin import profiles_by_face


class Hub:
    def __init__(self):
        self.resets = 0

    def reset(self):
        self.resets += 1


class Client:
    def __init__(self, **kw):
        self.kw = kw
        self.calls = 0
        self.hub = Hub()

    def authenticate(self, timeout_s):
        self.calls += 1
        base = {"matched": True, "user_id": "u1", "spoof_detected": False, "available": True,
                "status": "Success"}
        return SimpleNamespace(**{**base, **self.kw})


def engine(client, co=None, stage="idle", face_busy=False):
    bridge = SimpleNamespace(face_client=lambda: client)
    sheet = SimpleNamespace(change=SimpleNamespace(stage=stage),
                            face=SimpleNamespace(state=lambda: {"busy": face_busy}))
    return SimpleNamespace(payment=SimpleNamespace(co=co, bridge=bridge), driver_sheet=sheet)


@aio
async def test_identity_matches():
    c = Client()
    r = await F455Identity(engine(c)).check()
    assert (r.matched, r.user_id, r.spoof, r.available) == (True, "u1", False, True)


@aio
async def test_identity_skips_during_checkout():
    c = Client()
    r = await F455Identity(engine(c, co=object())).check()
    assert r.available is False and c.calls == 0


@aio
async def test_identity_skips_during_phone_gate_and_face_enroll():
    for kw in ({"stage": "face"}, {"stage": "code"}, {"face_busy": True}):
        c = Client()
        r = await F455Identity(engine(c, **kw)).check()
        assert r.available is False and c.calls == 0


@aio
async def test_identity_without_client():
    r = await F455Identity(engine(None)).check()
    assert r.available is False


@aio
async def test_identity_spoof_and_busy():
    r = await F455Identity(engine(Client(matched=False, user_id=None, spoof_detected=True))).check()
    assert r.spoof and not r.matched and r.available
    r = await F455Identity(engine(Client(matched=False, user_id=None, available=False))).check()
    assert r.available is False


def test_profiles_by_face_maps_camera_user_to_profile():
    items = [{"id": "alex", "name": "Alex", "role": "driver", "face_id": "f1"},
             {"id": "x", "name": "X", "role": "passenger", "face_id": ""}]
    eng = SimpleNamespace(driver_sheet=SimpleNamespace(
        profiles=SimpleNamespace(all=lambda: items), _face_lookup=lambda fid: {"f1": "u-alex"}.get(fid)))
    assert list(profiles_by_face(eng)()) == ["u-alex"]
    assert profiles_by_face(SimpleNamespace())() == {}


@aio
async def test_identity_resets_the_preview_hub_and_reports_status():
    c = Client(matched=False, user_id=None, status="Timeout")
    r = await F455Identity(engine(c)).check()
    assert r.status == "Timeout" and not r.matched and r.available
    assert c.hub.resets == 1


@aio
async def test_identity_leaves_the_preview_alone_when_busy():
    c = Client(matched=False, user_id=None, available=False, status="Busy")
    await F455Identity(engine(c)).check()
    assert c.hub.resets == 0


def test_verifier_bridge_recovers_face_rung_after_transient_usb_drop(tmp_path):
    from cabin.services.driveauth_bridge import VerifierBridge

    class FakeClient:
        def __init__(self):
            self._present = (0.0, False)
            self.device_ok = True

        def device_present(self):
            return self.device_ok

    class FakeRung:
        def __init__(self):
            self.client = FakeClient()

    class FakeFace:
        def __init__(self, avail):
            self._avail = avail
            self.rung = FakeRung()
            self.bound = None

        @property
        def available(self):
            return self._avail or self.rung.client._present is None

        def bind(self, host):
            self.bound = host

    bridge = VerifierBridge(tmp_path, simulated=False)
    bridge._built = True
    bridge._face = FakeFace(False)
    got = bridge.verifier_for("face", "HOST")
    assert got is not None and got.bound == "HOST"
    assert got.rung.client._present is None
