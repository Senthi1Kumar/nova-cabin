import json
import os
import stat

import pytest

from cabin import vault
from cabin.google.tokens import (
    HOME_ENV,
    StoredAccount,
    TokenStore,
    TokenStoreError,
    default_home,
)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv(vault.KEY_ENV, str(tmp_path / "keys" / "vault.key"))
    return TokenStore(tmp_path / "google")


def acct(rt="REFRESH-SECRET-1"):
    return StoredAccount(rt, "driver@elevatics.ai", ("openid", "x"), "2026-01-01T00:00:00+00:00")


def test_save_then_load_round_trips(store):
    store.save("p1", acct())
    got = store.load("p1")
    assert got == acct()
    assert got.disabled == ()


def test_disabled_services_round_trip(store):
    saved = StoredAccount("REFRESH-SECRET-1", "driver@elevatics.ai", ("openid", "x"),
                          "2026-01-01T00:00:00+00:00", ("gmail", "chat"))
    store.save("p1", saved)
    assert store.load("p1") == saved


def test_old_token_file_loads_with_no_disabled(store):
    payload = json.dumps({
        "refresh_token": "OLD-REFRESH", "email": "driver@elevatics.ai",
        "scopes": ["openid"], "connected_at": "2026-01-01T00:00:00+00:00"}).encode()
    p = store.path("p1")
    p.parent.mkdir(parents=True, exist_ok=True)
    vault._write_private(p, vault.load_key(store._key, create=True).encrypt(payload))
    got = store.load("p1")
    assert got.disabled == () and got.refresh_token == "OLD-REFRESH"
    assert b"OLD-REFRESH" not in p.read_bytes()


def test_file_is_mode_600_and_directory_700(store):
    store.save("p1", acct())
    assert stat.S_IMODE(os.stat(store.path("p1")).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(store.home).st_mode) == 0o700
    assert [p.name for p in store.home.iterdir()] == ["p1.tok"]       # no temp file left behind


def test_file_bytes_do_not_contain_the_token_or_email(store):
    store.save("p1", acct())
    raw = store.path("p1").read_bytes()
    assert b"REFRESH-SECRET-1" not in raw and b"elevatics" not in raw


def test_load_missing_is_none(store):
    assert store.load("nobody") is None


def test_token_file_unreadable_without_the_key(store, tmp_path, monkeypatch):
    store.save("p1", acct())
    other = tmp_path / "other.key"
    vault.load_key(other, create=True)
    with pytest.raises(TokenStoreError) as ei:
        TokenStore(store.home, key=other).load("p1")
    assert "REFRESH-SECRET-1" not in str(ei.value)
    monkeypatch.setenv(vault.KEY_ENV, str(tmp_path / "gone.key"))
    with pytest.raises(TokenStoreError):
        TokenStore(store.home).load("p1")


def test_corrupt_file_raises_store_error(store):
    store.home.mkdir(parents=True)
    store.path("p1").write_bytes(b"not a fernet token")
    with pytest.raises(TokenStoreError):
        store.load("p1")


@pytest.mark.parametrize("bad", ["../x", "", ".hidden", "a" * 65, "a/b", "a b"])
def test_bad_profile_ids_are_rejected(store, bad):
    with pytest.raises(ValueError):
        store.path(bad)
    with pytest.raises(ValueError):
        store.save(bad, acct())


def test_delete_is_idempotent(store):
    store.save("p1", acct())
    assert store.delete("p1") is True
    assert store.delete("p1") is False
    assert store.load("p1") is None


def test_profiles_are_independent(store):
    store.save("a", acct("RT-A"))
    store.save("b", acct("RT-B"))
    store.delete("a")
    assert store.load("b").refresh_token == "RT-B"


def test_env_vault_is_never_touched(store, tmp_path):
    v = tmp_path / ".env.vault"
    v.write_bytes(b"untouched")
    before = (v.read_bytes(), v.stat().st_mtime_ns)
    store.save("p1", acct())
    store.delete("p1")
    assert (v.read_bytes(), v.stat().st_mtime_ns) == before


def test_repr_hides_refresh_token():
    a = acct()
    assert "REFRESH-SECRET-1" not in repr(a) + str(a)


def test_default_home_follows_env_and_key_location(tmp_path, monkeypatch):
    monkeypatch.setenv(HOME_ENV, str(tmp_path / "h"))
    assert default_home() == tmp_path / "h"
    monkeypatch.delenv(HOME_ENV)
    monkeypatch.setenv(vault.KEY_ENV, str(tmp_path / "k" / "vault.key"))
    assert default_home() == tmp_path / "k" / "google"


def test_import_plain_moves_a_legacy_file_into_the_encrypted_store(store, tmp_path, capsys, caplog):
    legacy = tmp_path / "tokens.json"
    legacy.write_text(json.dumps({
        "access_token": "LEGACY-ACCESS", "refresh_token": "LEGACY-REFRESH", "expires_at": 1.0,
        "scopes": ["openid", "https://www.googleapis.com/auth/drive.file"], "token_type": "Bearer",
        "project_id": "proj", "updated_at": "2026-05-01T10:00:00+00:00"}))
    got = store.import_plain("p1", legacy)
    loaded = store.load("p1")
    assert loaded.refresh_token == "LEGACY-REFRESH" and loaded.scopes == got.scopes
    assert loaded.connected_at == "2026-05-01T10:00:00+00:00"
    raw = store.path("p1").read_bytes()
    assert b"LEGACY" not in raw and stat.S_IMODE(os.stat(store.path("p1")).st_mode) == 0o600
    out = capsys.readouterr()
    assert "LEGACY" not in out.out + out.err + caplog.text
    assert legacy.exists()


@pytest.mark.parametrize("content", ["not json", "[]", '{"access_token": "A-SECRET"}', '{"refresh_token": ""}'])
def test_import_plain_rejects_bad_files_without_leaking(store, tmp_path, content):
    f = tmp_path / "tokens.json"
    f.write_text(content)
    with pytest.raises(TokenStoreError) as ei:
        store.import_plain("p1", f)
    assert "A-SECRET" not in str(ei.value)
    assert store.load("p1") is None
    with pytest.raises(TokenStoreError):
        store.import_plain("p1", tmp_path / "missing.json")
