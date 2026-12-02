from pathlib import Path

from cabin.config import models_dir
from cabin.providers.turn import _paths


def test_models_dir_follows_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert models_dir() == tmp_path / "nova-cabin" / "models"


def test_models_dir_defaults_under_home(monkeypatch):
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert models_dir() == Path.home() / ".local" / "share" / "nova-cabin" / "models"


def test_vad_paths_prefer_env_then_nova_folder_then_driveos(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.delenv("SILERO_MODEL", raising=False)
    monkeypatch.delenv("SMART_TURN_MODEL", raising=False)
    from driveos.voice.silero_vad import DEFAULT_ONNX as silero
    from driveos.voice.smart_turn import DEFAULT_ONNX as smart
    s_got, t_got = _paths()
    assert s_got.name == "silero_vad.onnx" and t_got.name == "smart-turn-v3.2-cpu.onnx"
    assert s_got == Path(silero) or "pipecat" in s_got.parts
    assert t_got == Path(smart) or "pipecat" in t_got.parts
    nova = tmp_path / "nova-cabin" / "models"
    nova.mkdir(parents=True)
    (nova / "silero_vad.onnx").write_bytes(b"x")
    (nova / "smart-turn-v3.2-cpu.onnx").write_bytes(b"x")
    assert _paths() == (nova / "silero_vad.onnx", nova / "smart-turn-v3.2-cpu.onnx")
    monkeypatch.setenv("SILERO_MODEL", "~/x.onnx")
    monkeypatch.setenv("SMART_TURN_MODEL", "~/y.onnx")
    assert _paths() == (Path.home() / "x.onnx", Path.home() / "y.onnx")
