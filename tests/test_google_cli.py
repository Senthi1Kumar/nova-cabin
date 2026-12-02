"""``python -m cabin.google import-legacy``: prints one word or one sentence, never token content."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from cabin.google.__main__ import USAGE, main
from cabin.google.tokens import TokenStore

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def store(tmp_path):
    return TokenStore(tmp_path / "google", tmp_path / "vault.key")


def legacy(tmp_path, body=None):
    f = tmp_path / "tokens.json"
    f.write_text(json.dumps(body or {"refresh_token": "LEGACY-REFRESH", "access_token": "LEGACY-ACCESS",
                                      "scopes": ["openid"]}))
    return f


def test_import_prints_only_imported(store, tmp_path, capsys):
    assert main(["import-legacy", "asha", str(legacy(tmp_path))], store) == 0
    out = capsys.readouterr()
    assert out.out.strip() == "imported" and out.err == ""
    assert store.load("asha").refresh_token == "LEGACY-REFRESH"


@pytest.mark.parametrize("content", ["not json", '{"access_token": "A-SECRET"}'])
def test_bad_file_prints_one_sentence_without_content(store, tmp_path, capsys, content):
    f = tmp_path / "tokens.json"
    f.write_text(content)
    assert main(["import-legacy", "asha", str(f)], store) == 1
    out = capsys.readouterr().out
    assert out.strip() == "That file is not a usable Google token file."
    assert "SECRET" not in out and store.load("asha") is None


def test_missing_file_and_bad_profile_id(store, tmp_path, capsys):
    assert main(["import-legacy", "asha", str(tmp_path / "nope.json")], store) == 1
    assert "usable Google token file" in capsys.readouterr().out
    assert main(["import-legacy", "../x", str(legacy(tmp_path))], store) == 1
    assert capsys.readouterr().out.strip() == "That is not a valid profile id."


def test_usage(store, capsys):
    assert main([], store) == 2
    assert main(["import-legacy", "a"], store) == 2
    assert main(["bogus", "a", "b"], store) == 2
    assert capsys.readouterr().out.count(USAGE) == 3


def test_module_entry_point_runs(tmp_path):
    env = {"PATH": "/usr/bin", "NOVA_GOOGLE_HOME": str(tmp_path / "g"), "NOVA_VAULT_KEY": str(tmp_path / "vault.key")}
    r = subprocess.run([sys.executable, "-m", "cabin.google", "import-legacy", "asha", str(tmp_path / "none.json")],
                       check=False, cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 1 and "usable Google token file" in r.stdout
