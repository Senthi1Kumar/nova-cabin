"""Payment fails closed: a missing or broken verifier never turns into a simulated approval."""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_payment import FakeEngine, arun, cart, home, seed_known, wait_task  # noqa: F401,E402

from cabin.config import Settings  # noqa: E402
from cabin.payment import Payment  # noqa: E402
from cabin.services.driveauth_bridge import VerifierBridge  # noqa: E402

REFUSAL = "I can't verify you right now"


class Engine(FakeEngine):
    def __init__(self, explicit_sim: bool = False, **raw):
        super().__init__(sim=True, **raw)
        self.explicit_sim = explicit_sim


def patch_factory(monkeypatch, voice=(None, "no enrollment"), face=None, voice_raises=None):
    from driveos.biometrics import factory

    def build_voice(cfg, **kw):
        if voice_raises is not None:
            raise voice_raises
        return voice

    monkeypatch.setattr(factory, "build_voice_first", build_voice)
    monkeypatch.setattr(factory, "build_face_first", lambda cfg, **kw: face)


def make_pay(explicit_sim=False):
    eng = Engine(explicit_sim=explicit_sim)
    pay = Payment(eng)
    pay.install()
    return eng, pay


class FakeFace:
    verified = 0

    def bind(self, host):
        pass

    async def verify(self, timeout):
        from driveos.wallet.auth import AuthResult, AuthTier
        self.verified += 1
        return AuthResult(AuthTier.T2_STRONG, "face", True, detail="face ok")


async def refused_checkout(pay):
    seed_known(pay)
    await pay.begin(cart(4.0))
    await pay.intercept("approve")
    await wait_task(pay)


@arun
async def test_no_camera_outside_sim_refuses_checkout(home, monkeypatch):      # noqa: F811
    patch_factory(monkeypatch)
    eng, pay = make_pay()
    assert pay.bridge.simulated is False
    await refused_checkout(pay)
    assert pay.co is not None and pay.co.stage == "review"
    assert pay.co.attempts == 0
    assert not any(e.kind == "captured" for e in pay.ledger.entries())
    assert any(REFUSAL in s and "won't take the payment" in s for s in eng.spoken)
    assert not any("Simulated" in str(r.get("value")) for r in pay.build_card()["rows"])


@arun
async def test_build_error_outside_sim_refuses_and_logs_warning(home, monkeypatch, caplog):   # noqa: F811
    patch_factory(monkeypatch, voice_raises=RuntimeError("camera exploded"))
    eng, pay = make_pay()
    with caplog.at_level(logging.WARNING, logger="payment.bridge"):
        await refused_checkout(pay)
        await pay.intercept("approve")
        await wait_task(pay)
    warns = [r for r in caplog.records if r.levelno == logging.WARNING and "camera exploded" in r.getMessage()]
    assert len(warns) == 1                                       # logged once, not per checkout
    assert pay.bridge.simulated is False and pay.bridge._sim is None
    assert any(REFUSAL in s for s in eng.spoken)
    assert not any(e.kind == "captured" for e in pay.ledger.entries())


@arun
async def test_retry_build_on_next_checkout_after_replug(home, monkeypatch):    # noqa: F811
    patch_factory(monkeypatch)
    _eng, pay = make_pay()
    await refused_checkout(pay)
    assert pay.co.stage == "review" and pay.bridge.unavailable_reason
    face = FakeFace()
    patch_factory(monkeypatch, face=face)
    pay.bridge._build()                                   # inside the retry window: no rebuild yet
    assert pay.bridge.unavailable_reason and face.verified == 0
    pay.bridge._retry_at = 0.0                            # the window passed
    await pay.intercept("approve with face id")
    await wait_task(pay)
    assert face.verified == 1 and pay.bridge.unavailable_reason == ""
    assert pay.co is None and pay.ledger.entries()[-1].kind == "captured"


@arun
async def test_sim_flag_uses_simulated_verifier(home, monkeypatch):            # noqa: F811
    patch_factory(monkeypatch)
    _eng, pay = make_pay(explicit_sim=True)
    assert pay.bridge.simulated is True
    seed_known(pay)
    await pay.begin(cart(4.0))
    assert any("Simulated" in str(r.get("value")) for r in pay.build_card()["rows"])
    await pay.intercept("approve")
    await wait_task(pay)
    assert pay.ledger.entries()[-1].kind == "captured"


def args(**kw):
    return SimpleNamespace(**{"sim": False, "demo": False, **kw})


def test_simulation_env_flag_does_not_enable_sim_verifier(home):               # noqa: F811
    import main
    cfg = Settings(raw={"SIMULATION": "true", "OPENROUTER_API_KEY": "k"})
    assert main.sim_flags(args(), cfg)[1] is False
    assert main.sim_flags(args(demo=True), cfg)[1] is False
    simulate, explicit = main.sim_flags(args(sim=True), cfg)
    assert simulate and explicit
    eng = Engine(explicit_sim=main.sim_flags(args(), cfg)[1])
    assert Payment(eng).bridge.simulated is False


def test_missing_llm_key_keeps_payments_real(home, monkeypatch):                # noqa: F811
    import main
    cfg = Settings(raw={})
    monkeypatch.setattr(Settings, "llm", lambda self: None)
    simulate, explicit = main.sim_flags(args(), cfg)
    assert simulate is True and explicit is False                 # offline brain, real peripherals
    eng = Engine(explicit_sim=explicit)
    assert Payment(eng).bridge.simulated is False
    assert eng.sim is True and eng.explicit_sim is False
