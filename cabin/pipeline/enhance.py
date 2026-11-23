"""Quail Voice Focus enhancement for the VAD decision.

The enhanced copy only decides speech or no speech; the recogniser keeps the raw microphone audio.
The ai-coustics processor works on fixed blocks and delays its output, so ``BlockStream`` turns it
into a stream that accepts any buffer size and returns the same number of samples.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

import numpy as np

log = logging.getLogger("pipeline.enhance")

QUAIL_MODEL_ID = "quail-vf-2.3-s-16khz"


class BlockStream:
    """Feeds ``process_block`` fixed-size blocks from arbitrary-size input.

    The output is the block output delayed by ``block_size - 1`` samples, which is the least delay
    that always has enough processed samples ready: ``process(x)`` returns ``len(x)`` samples.
    """

    def __init__(self, block_size: int, process_block: Callable[[np.ndarray], np.ndarray]) -> None:
        if block_size < 1:
            raise ValueError("block_size must be positive")
        self.block_size = block_size
        self._fn = process_block
        self.reset()

    def reset(self) -> None:
        self._pending = np.zeros(0, np.float32)
        self._ready = np.zeros(self.block_size - 1, np.float32)

    def process(self, samples: np.ndarray) -> np.ndarray:
        n, size = len(samples), self.block_size
        buf = np.concatenate([self._pending, np.asarray(samples, np.float32)])
        whole = len(buf) // size
        blocks = [np.asarray(self._fn(buf[i * size:(i + 1) * size]), np.float32) for i in range(whole)]
        self._pending = buf[whole * size:]
        ready = np.concatenate([self._ready, *blocks])
        self._ready = ready[n:]
        return ready[:n]


def pcm_to_float(pcm: bytes) -> np.ndarray:
    return np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0


def float_to_pcm(x: np.ndarray) -> bytes:
    return (np.clip(x, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()


class QuailEnhancer:
    """One Voice Focus processor per audio stream; the model is loaded once and shared.

    ``configure`` starts a stream at a sample rate, ``reset`` clears the processor's state (stream
    interrupted or restarted), ``process`` takes int16 PCM and returns int16 PCM of the same length.
    ai-coustics telemetry is switched off per processor.
    """

    def __init__(self, license_key: str, model_dir: Path | str, model_id: str = QUAIL_MODEL_ID) -> None:
        if not license_key:
            raise ValueError("AIC_SDK_LICENSE is not set")
        self._license = license_key
        self._model_dir = Path(model_dir).expanduser()
        self._model_id = model_id
        self._model = None
        self._processor = None
        self._stream: BlockStream | None = None

    def _load(self):
        if self._model is None:
            from aic_sdk import Model
            self._model_dir.mkdir(parents=True, exist_ok=True)
            self._model = Model.from_file(Model.download(self._model_id, str(self._model_dir)))
        return self._model

    def configure(self, sample_rate: int) -> None:
        from aic_sdk import OtelConfig, Processor, ProcessorConfig
        model = self._load()
        block = model.get_optimal_block_size(sample_rate)
        config = ProcessorConfig(sample_rate=sample_rate, block_size=block)
        self._processor = Processor(model, self._license, config, OtelConfig(enable=False))
        self._stream = BlockStream(block, self._processor.process)
        log.info("quail enhancer ready: %s, %d Hz, block %d", self._model_id, sample_rate, block)

    def process(self, pcm: bytes) -> bytes:
        if self._stream is None:
            raise RuntimeError("configure() has not been called")
        return float_to_pcm(self._stream.process(pcm_to_float(pcm)))

    def reset(self) -> None:
        if self._processor is not None:
            self._processor.get_context().reset()
        if self._stream is not None:
            self._stream.reset()
