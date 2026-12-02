"""scripts/serial_access.py: group hint for serial devices."""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "serial_access.py"
_spec = importlib.util.spec_from_file_location("serial_access", SCRIPT)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
hint = _mod.hint


def _cli(devices):
    r = subprocess.run([sys.executable, str(SCRIPT)], check=False, capture_output=True, text=True,
                       env={**os.environ, "SERIAL_DEVICES": devices})
    assert r.returncode == 0
    return r.stdout


def test_hint_names_the_group_and_user():
    assert hint("uucp", {"users", "wheel"}, "alex") == "sudo usermod -aG uucp alex   (then log out and back in)"
    assert hint("dialout", {"dialout"}, "piuser") is None


def test_cli_silent_without_devices():
    assert _cli("") == ""
    assert _cli("/nonexistent/ttyUSB9") == ""


def test_cli_silent_when_group_is_the_users(tmp_path):
    dev = tmp_path / "ttyUSB0"
    dev.write_text("")
    assert _cli(str(dev)) == ""


def test_cli_prints_each_hint_once(tmp_path, monkeypatch):
    monkeypatch.setattr(_mod, "_user_groups", lambda user: set())
    monkeypatch.setenv("SERIAL_DEVICES", " ".join(str(tmp_path / n) for n in ("a", "b")))
    for n in ("a", "b"):
        (tmp_path / n).write_text("")
        os.chmod(tmp_path / n, 0o660)
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert _mod.main() == 0
    lines = buf.getvalue().splitlines()
    assert len(lines) == 1 and lines[0].startswith("sudo usermod -aG ")


def test_needs_group_rules():
    assert _mod._needs_group(986, 0o660) is True
    assert _mod._needs_group(0, 0o660) is False       # root-owned group
    assert _mod._needs_group(986, 0o640) is False     # group cannot write
    assert _mod._needs_group(986, 0o666) is False     # everyone already has rw


def test_cli_no_hint_for_world_rw_device():
    assert _cli("/dev/null") == ""


def test_no_hint_for_group_without_rw(tmp_path, monkeypatch):
    dev = tmp_path / "ttyUSB0"
    dev.write_text("")
    os.chmod(dev, 0o640)
    monkeypatch.setattr(_mod, "_user_groups", lambda user: set())
    monkeypatch.setenv("SERIAL_DEVICES", str(dev))
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _mod.main()
    assert buf.getvalue() == ""


def test_primary_group_counts_without_getgroups(monkeypatch):
    monkeypatch.setattr(_mod.os, "getgroups", lambda: [])
    primary = grp_name = _mod.grp.getgrgid(_mod.pwd.getpwuid(_mod.os.getuid()).pw_gid).gr_name
    assert grp_name in _mod._user_groups(_mod.pwd.getpwuid(_mod.os.getuid()).pw_name)
    assert hint(primary, _mod._user_groups("x"), "x") is None
