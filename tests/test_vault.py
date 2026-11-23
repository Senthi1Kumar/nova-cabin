import os

import pytest

from cabin import vault
from cabin.config import Settings, load_dotenv


@pytest.fixture
def paths(tmp_path, monkeypatch):
    key = tmp_path / "keys" / "vault.key"
    monkeypatch.setenv(vault.KEY_ENV, str(key))
    env = tmp_path / "app" / ".env"
    env.parent.mkdir()
    env.write_text("# comment\nOPENROUTER_API_KEY=sk-or-abc\nTWILIO_AUTH_TOKEN='tok123'\n"
                   "DRIVER_PHONE=+15550001111\nLOG_LEVEL=INFO\nFLOWS_ENABLED=true  # on\nMAPBOX_ACCESS_TOKEN=\n")
    return env, key


@pytest.mark.parametrize("name,secret", [
    ("OPENROUTER_API_KEY", True), ("TWILIO_AUTH_TOKEN", True), ("STRIPE_SECRET_KEY", True),
    ("SESSION_TOKEN_SECRET", True), ("TWILIO_ACCOUNT_SID", True), ("AIC_SDK_LICENSE", True),
    ("LIVEKIT_API_SECRET", True), ("DRIVER_PHONE", True), ("MAPBOX_ACCESS_TOKEN", True),
    ("LOG_LEVEL", False), ("SESSION_TLS_KEY", False), ("OPENROUTER_MODEL", False), ("TTS_PREROLL_MS", False)])
def test_is_secret(name, secret):
    assert vault.is_secret(name) is secret


def test_seal_moves_secrets_and_keeps_config(paths):
    env, key = paths
    moved = vault.seal(env)
    assert moved == ["DRIVER_PHONE", "OPENROUTER_API_KEY", "TWILIO_AUTH_TOKEN"]
    text = env.read_text()
    assert "sk-or-abc" not in text and "tok123" not in text and "5550001111" not in text
    assert "# comment" in text and "LOG_LEVEL=INFO" in text and "FLOWS_ENABLED=true  # on" in text
    assert load_dotenv(env)["OPENROUTER_API_KEY"] == ""
    vf = vault.vault_path(env.parent)
    assert b"sk-or-abc" not in vf.read_bytes()
    assert os.stat(vf).st_mode & 0o777 == 0o600
    assert os.stat(key).st_mode & 0o777 == 0o600
    assert os.stat(key.parent).st_mode & 0o777 == 0o700
    assert os.stat(env).st_mode & 0o777 == 0o600


def test_settings_reads_vault_in_memory(paths, monkeypatch):
    env, _ = paths
    vault.seal(env)
    for k in ("OPENROUTER_API_KEY", "TWILIO_AUTH_TOKEN", "DRIVER_PHONE"):
        monkeypatch.delenv(k, raising=False)
    s = Settings.load(env)
    assert s.get("OPENROUTER_API_KEY") == "sk-or-abc"
    assert s.get("TWILIO_AUTH_TOKEN") == "tok123"
    assert s.get("LOG_LEVEL") == "INFO"
    assert "sk-or-abc" not in env.read_text()


def test_process_env_still_wins(paths, monkeypatch):
    env, _ = paths
    vault.seal(env)
    monkeypatch.setenv("OPENROUTER_API_KEY", "from-env")
    assert Settings.load(env).get("OPENROUTER_API_KEY") == "from-env"


def test_wrong_key_logs_and_runs_without_secrets(paths, monkeypatch, tmp_path, caplog):
    env, _ = paths
    vault.seal(env)
    other = tmp_path / "other.key"
    monkeypatch.setenv(vault.KEY_ENV, str(other))
    vault.load_key(other, create=True)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with caplog.at_level("ERROR"):
        s = Settings.load(env)
    assert s.get("OPENROUTER_API_KEY") == ""
    assert s.get("LOG_LEVEL") == "INFO"
    assert "cannot be opened" in caplog.text
    assert "sk-or-abc" not in caplog.text


def test_missing_key_is_an_error_not_a_new_key(paths, monkeypatch, tmp_path):
    env, _ = paths
    vault.seal(env)
    monkeypatch.setenv(vault.KEY_ENV, str(tmp_path / "nope.key"))
    with pytest.raises(vault.VaultError, match="not found"):
        vault.read(vault.vault_path(env.parent))
    assert not (tmp_path / "nope.key").exists()


def test_world_readable_key_refused(paths):
    env, key = paths
    vault.seal(env)
    os.chmod(key, 0o644)
    with pytest.raises(vault.VaultError, match="chmod 600"):
        vault.read(vault.vault_path(env.parent))


def test_tampered_vault_refused(paths):
    env, _ = paths
    vault.seal(env)
    vf = vault.vault_path(env.parent)
    data = bytearray(vf.read_bytes())
    data[40] ^= 1
    vf.write_bytes(bytes(data))
    with pytest.raises(vault.VaultError):
        vault.read(vf)


def test_seal_twice_merges(paths):
    env, _ = paths
    vault.seal(env)
    with env.open("a") as f:
        f.write("STRIPE_SECRET_KEY=sk_test_x\n")
    assert vault.seal(env) == ["STRIPE_SECRET_KEY"]
    data = vault.read(vault.vault_path(env.parent))
    assert data["OPENROUTER_API_KEY"] == "sk-or-abc" and data["STRIPE_SECRET_KEY"] == "sk_test_x"


def test_rotate_changes_key_keeps_data(paths):
    env, key = paths
    vault.seal(env)
    before = key.read_bytes()
    vault.rotate(vault.vault_path(env.parent))
    assert key.read_bytes() != before
    assert vault.read(vault.vault_path(env.parent))["TWILIO_AUTH_TOKEN"] == "tok123"
    assert not key.with_name(key.name + ".old").exists()


def test_cli_set_list_unset_never_prints_values(paths, monkeypatch, capsys):
    env, _ = paths
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO("ow-secret-1\n"))
    assert vault.main(["--env", str(env), "set", "OPENWEATHER_API_KEY"]) == 0
    assert vault.main(["--env", str(env), "list"]) == 0
    assert vault.main(["--env", str(env), "check"]) == 0
    assert vault.main(["--env", str(env), "unset", "OPENWEATHER_API_KEY"]) == 0
    out = capsys.readouterr()
    assert "OPENWEATHER_API_KEY" in out.out
    assert "ow-secret-1" not in out.out + out.err


def test_no_vault_means_plain_env(tmp_path, monkeypatch):
    monkeypatch.setenv(vault.KEY_ENV, str(tmp_path / "absent.key"))
    env = tmp_path / ".env"
    env.write_text("OPENROUTER_MODEL=x\n")
    assert Settings.load(env).get("OPENROUTER_MODEL") == "x"
