"""Webcam capture on a daemon thread; the latest RGB frame is always available."""
from __future__ import annotations

import glob
import logging
import os
import threading
import time
from pathlib import Path

import numpy as np

log = logging.getLogger("vision.camera")

STALL_S = 3.0                      # no good frame for this long and the camera is reported down
BY_ID = Path("/dev/v4l/by-id")


def find_device(match: str, by_id_dir: Path = BY_ID) -> str | None:
    hits = sorted(glob.glob(str(Path(by_id_dir) / f"*{match}*video-index0")))
    return hits[0] if hits else None


class Camera:
    def __init__(self, match: str = "Logi_Webcam", size: tuple[int, int] = (640, 480),
                 fps: float = 2, by_id_dir: Path = BY_ID) -> None:
        self.match, self.size, self.fps, self._by_id = match, size, fps, by_id_dir
        self.ok = False
        self._frame: np.ndarray | None = None
        self._stamp = 0.0
        self.stall_s = STALL_S
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _source(self) -> str | int | None:
        dev = find_device(self.match, self._by_id)
        if dev:
            return dev
        raw = os.environ.get("CAMERA_INDEX", "").strip()
        return int(raw) if raw.isdigit() else None

    def start(self) -> None:
        if self._thread is not None:
            return
        source = self._source()
        if source is None:
            log.info("no camera matching %r", self.match)
            return
        try:
            import cv2

            cap = cv2.VideoCapture(source, cv2.CAP_V4L2)
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.size[0])
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.size[1])
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            log.exception("camera open failed")
            return
        if not cap.isOpened():
            cap.release()
            log.info("camera %s did not open", source)
            return
        self.ok = True
        self._frame = None
        stop = self._stop = threading.Event()        # one per thread: a wedged old thread never sees a cleared flag
        self._thread = threading.Thread(target=self._run, args=(cap, stop), name="camera", daemon=True)
        self._thread.start()

    def _run(self, cap, stop: threading.Event | None = None) -> None:
        import cv2

        stop = stop if stop is not None else self._stop
        period = 1.0 / max(self.fps, 0.1)
        last_good = time.monotonic()
        last = 0.0
        try:
            while not stop.is_set():
                now = time.monotonic()
                grabbed = cap.grab()
                if stop.is_set():                    # superseded while blocked in the driver: touch nothing
                    break
                if not grabbed:
                    if now - last_good >= self.stall_s:
                        self.ok = False
                        break
                    stop.wait(0.05)
                    continue
                if now - last < period:
                    continue
                got, bgr = cap.retrieve()
                if got and bgr is not None:
                    last = last_good = now
                    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                    with self._lock:
                        self._frame, self._stamp = rgb, time.monotonic()
                else:
                    if now - last_good >= self.stall_s:
                        self.ok = False
                        break
                    stop.wait(0.05)
        finally:
            cap.release()

    def latest(self, max_age_s: float | None = 2.0) -> np.ndarray | None:
        """The newest frame, or None when the camera is down or the frame is older than ``max_age_s``."""
        if not self.ok:
            return None
        with self._lock:
            frame, stamp = self._frame, self._stamp
        if frame is None or (max_age_s is not None and time.monotonic() - stamp > max_age_s):
            return None
        return frame

    def frame_age_s(self) -> float | None:
        with self._lock:
            return None if self._frame is None else time.monotonic() - self._stamp

    def stop(self) -> None:
        self._stop.set()
        t, self._thread = self._thread, None
        if t is not None:
            t.join(timeout=2.0)
        self.ok = False
