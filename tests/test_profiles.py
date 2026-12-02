"""Profiles store and the vault writer, on temporary vault, key and data directories."""
from __future__ import annotations

import json
import os
import stat
from types import SimpleNamespace

import pytest

from cabin import vault
from cabin.config import Settings
from cabin.driver.profiles import Profiles, normalise_phone


@pytest.fixture
def env(tmp_path, monkeypatch):
    key = tmp_path / "keys" / "vault.key"
    monkeypatch.setenv(vault.KEY_ENV, str(key))
    root = tmp_path / "root"
    root.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    vault.write({"OPENROUTER_API_KEY": "sk-test", "TWILIO_ACCOUNT_SID": "ACtest"}, vault.vault_path(root), key)
    return SimpleNamespace(root=root, data=data, key=key, vault=vault.vault_path(root))


def make(env, engine=None):
    cfg = Settings({"OPENROUTER_API_KEY": "sk-test"})
    return Profiles(env.data, vault_root=env.root, cfg=cfg, key=env.key, engine=engine), cfg


def test_normalise_phone_accepts_e164_and_rejects_bad():
    assert normalise_phone("+91 98765-43210") == "+919876543210"
    assert normalise_phone(" +1 (415) 555-0100 ") == "+14155550100"
    for bad in ("", "919876543210", "+0123456789", "+1234567", "+1234567890123456", "+12ab5678", "++123456789"):
        with pytest.raises(ValueError):
            normalise_phone(bad)


def test_set_phone_writes_vault_and_cfg_in_memory(env):
    engine = SimpleNamespace(payment=SimpleNamespace(phone="+10000000000"))
    pr, cfg = make(env, engine)
    pr.upsert("dad", "Dad", "driver")
    pr.set_phone("dad", "+91 98765 43210")
    secrets = vault.read(env.vault, env.key)
    assert secrets["PHONE_dad"] == secrets["DRIVER_PHONE"] == "+919876543210"
    assert secrets["OPENROUTER_API_KEY"] == "sk-test"
    assert cfg.get("DRIVER_PHONE") == "+919876543210"
    assert engine.payment.phone == "+919876543210"
    assert pr.all()[0]["phone_last4"] == "3210"


def test_only_one_driver(env):
    pr, cfg = make(env)
    pr.upsert("a", "Ann", "driver")
    pr.upsert("b", "Bob", "passenger")
    with pytest.raises(ValueError, match="Face ID"):
        pr.upsert("c", "Cy", "driver")
    with pytest.raises(ValueError, match="Face ID"):
        pr.upsert("b", "Bob", "driver")
    with pytest.raises(ValueError, match="Face ID"):
        pr.upsert("a", "Ann", "passenger")
    pr.set_phone("a", "+14155550100")
    pr.set_phone("b", "+14155550199")
    assert vault.read(env.vault, env.key)["DRIVER_PHONE"] == "+14155550100"
    pr.make_driver("b")
    roles = {p["id"]: p["role"] for p in pr.all()}
    assert roles == {"a": "passenger", "b": "driver"}
    assert vault.read(env.vault, env.key)["DRIVER_PHONE"] == "+14155550199"
    assert cfg.get("DRIVER_PHONE") == "+14155550199"
    pr.remove("b")
    assert "DRIVER_PHONE" not in vault.read(env.vault, env.key)
    assert [p["id"] for p in pr.all()] == ["a"]


def test_public_view_hides_number(env, caplog):
    pr, _ = make(env)
    pr.upsert("a", "Ann", "passenger")
    with caplog.at_level("INFO", logger="profiles"):
        pr.set_phone("a", "+919876543210")
    assert "+919876543210" not in caplog.text and "3210" in caplog.text
    assert "919876543210" not in json.dumps(pr.all())
    raw = (env.data / "profiles.json").read_text()
    assert "919876543210" not in raw and "3210" in raw
    assert stat.S_IMODE(os.stat(env.data / "profiles.json").st_mode) == 0o600


def test_vault_update_preserves_other_secrets(env):
    out = vault.update({"NEW": "1", "TWILIO_ACCOUNT_SID": None}, env.vault, env.key)
    assert out == {"OPENROUTER_API_KEY": "sk-test", "NEW": "1"}
    assert vault.read(env.vault, env.key) == out
    # a vault that cannot be opened is never overwritten
    env.key.write_bytes(__import__("cryptography.fernet", fromlist=["Fernet"]).Fernet.generate_key())
    env.key.chmod(0o600)
    before = env.vault.read_bytes()
    with pytest.raises(vault.VaultError):
        vault.update({"X": "y"}, env.vault, env.key)
    assert env.vault.read_bytes() == before


def test_vault_update_is_atomic_on_crash(env, monkeypatch):
    before = env.vault.read_bytes()

    def boom(*a, **k):
        raise OSError("disk gone")

    monkeypatch.setattr(vault.os, "replace", boom)
    with pytest.raises(OSError):
        vault.update({"NEW": "1"}, env.vault, env.key)
    monkeypatch.undo()
    assert env.vault.read_bytes() == before
    assert vault.read(env.vault, env.key)["OPENROUTER_API_KEY"] == "sk-test"
    assert sorted(p.name for p in env.root.iterdir()) == [".env.vault", ".env.vault.lock"]   # no temp files left
