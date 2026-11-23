import os
import tempfile

os.environ.setdefault("NOVA_AUDIO_MUTE", "1")
# Tests never touch the real wallet, ledger, memory or last-fix files.
os.environ.setdefault("NOVA_CABIN_DATA", tempfile.mkdtemp(prefix="nova-cabin-tests-"))

import pytest  # noqa: E402

_HOOKS = ("vocabulary_provider", "on_asr_retry", "on_asr_ok", "gate_bypass", "wake_required", "wake_transcriber")


class _SilentMic:
    """The engine's microphone in tests: present, but it never captures, so a real mic on the test host
    (the Pi's XVF3800) cannot start turns. Tests of ``cabin.audio.Microphone`` itself are unaffected."""

    available = True

    def __init__(self, on_frame=None, device=None, channel=None) -> None:
        self.on_frame = on_frame

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _no_real_microphone(monkeypatch):
    monkeypatch.setattr("cabin.engine.Microphone", _SilentMic)


@pytest.fixture(autouse=True)
def _restore_frontend_hooks():
    """The frontend plugin swaps module-level hooks; put the defaults back after every test."""
    from cabin import frontend
    saved = {name: getattr(frontend, name) for name in _HOOKS}
    yield
    for name, fn in saved.items():
        setattr(frontend, name, fn)


def pytest_configure(config):
    config.addinivalue_line("markers", "needs_increment(n): needs a behaviour of the Pipecat LLM pipeline that "
                                       "increment n of the plan adds; runs on the engine loop only until then")


@pytest.fixture(params=["engine", "pipecat"])
def brain(request):
    """Turn-loop rig factory for the characterization tests: the engine loop and ``LLM_PIPELINE=pipecat``."""
    from respond_rig import PIPECAT_INCREMENT, make_rig
    marker = request.node.get_closest_marker("needs_increment")
    if request.param == "pipecat" and marker is not None and marker.args[0] > PIPECAT_INCREMENT:
        pytest.skip(f"needs increment {marker.args[0]} of the Pipecat LLM pipeline")
    return lambda **kw: make_rig(request.param, **kw)
