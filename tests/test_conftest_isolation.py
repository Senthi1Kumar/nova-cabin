import os
import tempfile
from pathlib import Path


def test_tests_are_muted_even_if_the_shell_unmutes():
    assert os.environ["NOVA_AUDIO_MUTE"] == "1"


def test_data_dir_is_a_fresh_temp_dir_not_the_real_one():
    data = Path(os.environ["NOVA_CABIN_DATA"]).resolve()
    assert data.is_relative_to(Path(tempfile.gettempdir()).resolve())
    assert data.name.startswith("nova-cabin-tests-")
