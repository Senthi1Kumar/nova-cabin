"""Parent-side wrapper for Qwen3-VL / Qwen2-VL scene questions running in a spawned child."""
from __future__ import annotations

import asyncio
import logging
import multiprocessing as mp
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

import numpy as np

from ..guard.pii import Redactor
from . import hailo_models

log = logging.getLogger("vision.vlm")

QUESTIONS: dict[str, str] = {
    "rear_occupied": "Is anyone sitting in the back seat? Answer yes or no.",
    "seat_items": "List objects left on the seats, at most 5 words.",
    "driver_holding": "What is the driver holding? At most 4 words.",
}
MAX_ANSWER_CHARS = 80
PARKED_MAX_KMH = 2.0
DEFAULT_IDLE_S = 300.0
DEFAULT_MAX_TOKENS = 48
STARTUP_TIMEOUT_S = 180.0
SYSTEM_PROMPT = "You are a concise, accurate cabin assistant. Answer plainly in a few words."


def resolve_vlm_hef(model: str | None = None) -> Path:
    """Resolve the requested Hailo VLM HEF, falling back from qwen3-vl to qwen2-vl when absent."""
    choice = (model or os.environ.get("HAILO_VLM", "qwen3-vl") or "qwen3-vl").strip().lower()
    if choice == "qwen2-vl":
        return hailo_models.hef("Qwen2-VL-2B-Instruct.hef")
    try:
        return hailo_models.hef("Qwen3-VL-2B-Instruct.hef")
    except FileNotFoundError:
        return hailo_models.hef("Qwen2-VL-2B-Instruct.hef")


def fit_frame(img: np.ndarray, shape: tuple[int, ...], dtype=np.uint8) -> np.ndarray:
    """Letterbox ``img`` (HxWx3 RGB) into the VLM input ``shape`` (h, w[, 3])."""
    import cv2

    h, w = int(shape[0]), int(shape[1])
    ih, iw = img.shape[:2]
    s = min(w / max(iw, 1), h / max(ih, 1))
    nw, nh = max(1, round(iw * s)), max(1, round(ih * s))
    resized = cv2.resize(np.ascontiguousarray(img), (nw, nh), interpolation=cv2.INTER_LINEAR)
    canvas = np.zeros((h, w, 3), dtype=np.uint8)
    y0, x0 = (h - nh) // 2, (w - nw) // 2
    canvas[y0:y0 + nh, x0:x0 + nw] = resized
    return np.array(canvas, dtype=dtype, order="C")


def build_prompt(question: str, with_image: bool = True) -> list[dict]:
    parts: list[dict] = []
    if with_image:
        parts.append({"type": "image"})
    parts.append({"type": "text", "text": question})
    return [
        {"role": "system", "content": [{"type": "text", "text": SYSTEM_PROMPT}]},
        {"role": "user", "content": parts},
    ]


def resolve_prompt(question_id: str, *, free_text: str | None = None,
                   speed_kmh: float = 0.0) -> tuple[str, str]:
    """Validate and resolve a canned ``question_id`` or parked-only ``free`` question."""
    qid = (question_id or "").strip()
    if qid in QUESTIONS:
        return qid, QUESTIONS[qid]
    if qid == "free" and free_text and free_text.strip():
        if speed_kmh >= PARKED_MAX_KMH:
            raise ValueError("free-text scene questions are only allowed when parked")
        return "free", free_text.strip()
    raise ValueError(f"unknown scene question: {question_id!r}")


def sanitize_answer(raw: str, redactor: Redactor | None = None) -> str:
    """Strip special tokens, normalize whitespace, redact PII, and cap at ``MAX_ANSWER_CHARS``."""
    text = (raw or "").replace("<|im_end|>", " ")
    text = " ".join(text.split())
    clean = (redactor or Redactor()).redact(text)
    if len(clean) > MAX_ANSWER_CHARS:
        clean = clean[:MAX_ANSWER_CHARS].rstrip()
    return clean


class _ProcessWorker:
    """Manages a spawned ``vlm_worker`` child process over a Pipe."""

    def __init__(self, hef_path: Path) -> None:
        from .vlm_worker import worker_main

        ctx = mp.get_context("spawn")
        parent, child = ctx.Pipe()
        proc = ctx.Process(target=worker_main, args=(child, str(hef_path)), daemon=True, name="vlm-worker")
        proc.start()
        child.close()
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        while not parent.poll(0.2):
            if not proc.is_alive() or time.monotonic() > deadline:
                proc.kill()
                proc.join(5)
                parent.close()
                raise RuntimeError("VLM worker did not start")
        msg = parent.recv()
        if msg[0] != "ready":
            proc.kill()
            proc.join(5)
            parent.close()
            raise RuntimeError(msg[1])
        self._proc = proc
        self._conn = parent
        self.shape = tuple(msg[1])
        self.dtype = str(msg[2])

    def generate(self, prompt: list[dict], frames: list[np.ndarray], max_tokens: int,
                 timeout_s: float = 30.0) -> str:
        self._conn.send(("gen", prompt, frames, max_tokens))
        parts: list[str] = []
        deadline = time.monotonic() + timeout_s
        while True:
            if time.monotonic() > deadline:
                try:
                    self._conn.send(("stop",))
                except (OSError, BrokenPipeError):
                    pass
                raise TimeoutError("VLM generation timed out")
            if not self._conn.poll(0.05):
                if not self._proc.is_alive():
                    raise RuntimeError("VLM worker process died")
                continue
            msg = self._conn.recv()
            if msg[0] == "tok":
                parts.append(msg[1])
            elif msg[0] == "done":
                return "".join(parts)
            elif msg[0] == "error":
                raise RuntimeError(msg[1])

    def close(self) -> None:
        try:
            self._conn.send(("quit",))
        except (OSError, BrokenPipeError):
            pass
        self._proc.join(10)
        if self._proc.is_alive():
            self._proc.kill()
            self._proc.join(5)
        try:
            self._conn.close()
        except OSError:
            pass


class HailoVlm:
    """Lazy-loading, idle-unloading parent handle for scene questions."""

    def __init__(self, *, hef: str | Path | None = None, model: str | None = None, bus=None,
                 speed_kmh: Callable[[], float] | None = None, idle_s: float = DEFAULT_IDLE_S,
                 redactor: Redactor | None = None, worker_factory: Callable[[Path], object] | None = None,
                 max_tokens: int = DEFAULT_MAX_TOKENS, gen_timeout_s: float = 30.0) -> None:
        self._hef = Path(hef) if hef is not None else None
        self._model = model
        self._bus = bus
        self._speed_kmh = speed_kmh or (lambda: 0.0)
        self._idle_s = max(float(idle_s), 0.0)
        self._redactor = redactor or Redactor()
        self._worker_factory = worker_factory
        self._max_tokens = int(max_tokens)
        self._gen_timeout_s = float(gen_timeout_s)
        self._worker = None
        self._lock: asyncio.Lock | None = None
        self._idle_handle: asyncio.TimerHandle | None = None
        self._unload_task: asyncio.Task | None = None
        self._closed = False

    @property
    def loaded(self) -> bool:
        return self._worker is not None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _cancel_idle(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    def _arm_idle(self) -> None:
        self._cancel_idle()
        if self._idle_s <= 0 or self._closed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._idle_handle = loop.call_later(self._idle_s, self._on_idle_timeout)

    def _on_idle_timeout(self) -> None:
        self._idle_handle = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._unload_task is None or self._unload_task.done():
            self._unload_task = loop.create_task(self.unload())

    def _spawn_process(self, hef_path: Path):
        return _ProcessWorker(hef_path)

    def _ensure_worker(self):
        if self._worker is not None:
            return self._worker
        hef_path = self._hef if self._hef is not None else resolve_vlm_hef(self._model)
        factory = self._worker_factory or self._spawn_process
        self._worker = factory(hef_path)
        return self._worker

    async def unload(self) -> None:
        self._cancel_idle()
        async with self._get_lock():
            worker, self._worker = self._worker, None
            if worker is not None:
                try:
                    await asyncio.to_thread(worker.close)
                except Exception:
                    log.debug("vlm worker close failed", exc_info=True)

    async def close(self) -> None:
        self._closed = True
        self._cancel_idle()
        task = self._unload_task
        if task is not None and not task.done():
            task.cancel()
        await self.unload()

    async def ask(self, frame: np.ndarray, question_id: str, *, free_text: str | None = None) -> str:
        """Answer a scene question for ``frame`` and publish ``vlm.answer``."""
        qid, question = resolve_prompt(question_id, free_text=free_text, speed_kmh=float(self._speed_kmh()))
        async with self._get_lock():
            if self._closed:
                raise RuntimeError("VLM is closed")
            self._cancel_idle()
            worker = await asyncio.to_thread(self._ensure_worker)
            shape = getattr(worker, "shape", (336, 336, 3))
            dtype_str = str(getattr(worker, "dtype", "uint8")).lower()
            dtype = np.float32 if "float" in dtype_str else np.uint8
            fitted = fit_frame(frame, shape, dtype=dtype)
            prompt = build_prompt(question, with_image=True)
            stop = threading.Event()
            try:
                _ = stop
                raw = await asyncio.to_thread(worker.generate, prompt, [fitted],
                                              self._max_tokens, self._gen_timeout_s)
            finally:
                self._arm_idle()
        clean = sanitize_answer(raw, self._redactor)
        if self._bus is not None:
            self._bus.publish("vlm.answer", {"question_id": qid, "label": clean})
        return clean
