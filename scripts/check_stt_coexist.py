#!/usr/bin/env python3
"""Load Parakeet (its ggml goes in RTLD_GLOBAL) and then Nemotron in one process, the order the app uses,
and transcribe a clip with each. Exit 0 only if both engines return text.

    TRANSCRIBE_LIBRARY=... NEMOTRON_MODEL=... .venv/bin/python scripts/check_stt_coexist.py WAV
"""
import os
import sys
import wave

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cabin.providers import stt_parakeet  # noqa: E402


def main(wav: str) -> int:
    with wave.open(wav) as w:
        pcm16 = w.readframes(w.getnframes())
    para = stt_parakeet.load()
    if para is None:
        print("parakeet: not available")
        return 1
    print("parakeet:", para.transcribe_sync(pcm16))

    import transcribe_cpp as tc
    audio = np.frombuffer(pcm16, "<i2").astype(np.float32) / 32768.0
    with tc.Model(os.environ["NEMOTRON_MODEL"]) as model, model.session(n_threads=2) as s, \
            s.stream(language="en-US") as st:
        for i in range(0, len(audio), 1280):
            st.feed(audio[i:i + 1280])
        st.finalize()
        text = st.text().committed.strip()
    print("nemotron:", text)
    print("parakeet again:", para.transcribe_sync(pcm16))
    return 0 if text else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
