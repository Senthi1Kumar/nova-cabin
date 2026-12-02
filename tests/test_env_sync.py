"""scripts/env_sync.py: append missing .env.example settings, never touch existing lines."""
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "env_sync.py"


def run_sync(ex, env):
    r = subprocess.run([sys.executable, str(SCRIPT), "--example", str(ex), "--env", str(env)],
                       check=True, capture_output=True, text=True)
    return r.stdout


def test_adds_missing_names_only(tmp_path):
    ex = tmp_path / ".env.example"
    env = tmp_path / ".env"
    ex.write_text("A=1   # a\nB=2\nNEMOTRON_MODEL=   # path\n")
    env.write_text("A=keep\n# NEMOTRON_MODEL=/old\n")
    env.chmod(0o600)
    out = run_sync(ex, env)
    text = env.read_text()
    assert "A=keep" in text and "A=1" not in text
    assert "B=2" in text and "NEMOTRON_MODEL=   # path" in text
    assert text.startswith("A=keep\n# NEMOTRON_MODEL=/old\n")
    assert out.split() == ["B", "NEMOTRON_MODEL"] and oct(env.stat().st_mode & 0o777) == "0o600"


def test_second_run_adds_nothing(tmp_path):
    ex = tmp_path / ".env.example"
    env = tmp_path / ".env"
    ex.write_text("A=1\nB=2\n")
    env.write_text("A=keep")
    run_sync(ex, env)
    before = env.read_bytes()
    assert run_sync(ex, env) == ""
    assert env.read_bytes() == before


def test_blank_sealed_secret_counts_as_present_and_values_not_printed(tmp_path):
    ex = tmp_path / ".env.example"
    env = tmp_path / ".env"
    ex.write_text("KEY=   # secret\nNEW=topsecret\n")
    env.write_text("KEY=   # in vault\n")
    out = run_sync(ex, env)
    assert out.split() == ["NEW"] and "topsecret" not in out
    assert env.read_text().count("KEY=") == 1


def test_indented_name_counts_as_present(tmp_path):
    ex = tmp_path / ".env.example"
    env = tmp_path / ".env"
    ex.write_text("NEMOTRON_MODEL=\nNEW=1\n")
    env.write_text("  NEMOTRON_MODEL=/x\n")
    assert run_sync(ex, env).split() == ["NEW"]
    assert env.read_text().count("NEMOTRON_MODEL=") == 1
