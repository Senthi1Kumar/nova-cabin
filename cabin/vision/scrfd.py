"""SCRFD face detection on a shared HailoRT VDevice.

Decoding is adapted from Hailo's scrfd.cpp (MIT License, Copyright (c) 2024 Hailo).
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import hailo_models

INFER_TIMEOUT_MS = 5000
DEFAULT_MIN_SCORE = 0.6
MIN_FACE_FRAC = 0.04
MAX_FACE_FRAC = 0.85
MIN_ASPECT, MAX_ASPECT = 0.45, 1.9


def min_score() -> float:
    try:
        return float(os.environ.get("FACE_MIN_SCORE", DEFAULT_MIN_SCORE))
    except ValueError:
        return DEFAULT_MIN_SCORE


@dataclass(frozen=True)
class Face:
    box: tuple[float, float, float, float]
    score: float
    kps: list[tuple[float, float]]


def widen_box(box: tuple[float, float, float, float], kps: list[tuple[float, float]],
              img_w: int, img_h: int) -> tuple[float, float, float, float]:
    """Keep the box when all five landmarks lie inside it, else rebuild it around the landmarks."""
    if len(kps) < 5:
        return box
    pts = np.asarray(kps, dtype=np.float32)
    x1, y1, x2, y2 = box
    if bool(np.all((pts[:, 0] >= x1) & (pts[:, 0] <= x2) & (pts[:, 1] >= y1) & (pts[:, 1] <= y2))):
        return box
    margin = max(8.0, float(np.linalg.norm(pts[0] - pts[1])) * 0.75)
    return (float(np.clip(pts[:, 0].min() - margin, 0, img_w - 1)),
            float(np.clip(pts[:, 1].min() - margin, 0, img_h - 1)),
            float(np.clip(pts[:, 0].max() + margin, 0, img_w - 1)),
            float(np.clip(pts[:, 1].max() + margin, 0, img_h - 1)))


def plausible_face(face: Face, img_w: int, img_h: int, score: float | None = None) -> bool:
    x1, y1, x2, y2 = face.box
    w, h = x2 - x1, y2 - y1
    if face.score < (min_score() if score is None else score) or w <= 0 or h <= 0:
        return False
    if not MIN_FACE_FRAC <= w / img_w <= MAX_FACE_FRAC:
        return False
    return MIN_ASPECT <= w / h <= MAX_ASPECT


def _letterbox(img: np.ndarray, size: tuple[int, int]) -> tuple[np.ndarray, float, int, int]:
    import cv2

    th, tw = size
    h, w = img.shape[:2]
    s = min(tw / w, th / h)
    nw, nh = max(1, round(w * s)), max(1, round(h * s))
    canvas = np.full((th, tw, 3), 114, dtype=np.uint8)
    px, py = (tw - nw) // 2, (th - nh) // 2
    canvas[py:py + nh, px:px + nw] = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    return canvas, s, px, py


def _nms(boxes: np.ndarray, scores: np.ndarray, threshold: float = 0.4) -> list[int]:
    order = np.argsort(scores)[::-1]
    keep: list[int] = []
    area = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
    while order.size:
        best = int(order[0])
        keep.append(best)
        rest = order[1:]
        if rest.size == 0:
            break
        x1 = np.maximum(boxes[best, 0], boxes[rest, 0])
        y1 = np.maximum(boxes[best, 1], boxes[rest, 1])
        x2 = np.minimum(boxes[best, 2], boxes[rest, 2])
        y2 = np.minimum(boxes[best, 3], boxes[rest, 3])
        inter = np.maximum(0, x2 - x1) * np.maximum(0, y2 - y1)
        union = area[best] + area[rest] - inter
        order = rest[inter / np.maximum(union, 1e-9) < threshold]
    return keep


def decode_faces(raw: dict[str, np.ndarray], in_hw: tuple[int, int], scale: float, px: int, py: int,
                 img_w: int, img_h: int, conf: float = 0.4) -> list[Face]:
    tensors = [v[0] if v.ndim == 4 and v.shape[0] == 1 else v for v in raw.values()]
    all_boxes, all_scores, all_kps = [], [], []
    for grid_h in sorted({v.shape[0] for v in tensors}, reverse=True):
        group = [v for v in tensors if v.shape[0] == grid_h]
        boxes = next(v for v in group if v.shape[-1] == 8).reshape(-1, 4)
        scores = next(v for v in group if v.shape[-1] == 2).reshape(-1)
        kps = next(v for v in group if v.shape[-1] == 20).reshape(-1, 10)
        stride = in_hw[0] // grid_h
        grid_w = in_hw[1] // stride
        gx, gy = np.meshgrid(np.arange(grid_w), np.arange(grid_h))
        centers = np.repeat(np.stack((gx.ravel() * stride / in_hw[1],
                                      gy.ravel() * stride / in_hw[0]), axis=1), 2, axis=0)
        scales = np.full((len(centers), 2), [stride / in_hw[1], stride / in_hw[0]])
        decoded = np.empty_like(boxes)
        decoded[:, 0] = centers[:, 0] - boxes[:, 0] * scales[:, 0]
        decoded[:, 1] = centers[:, 1] - boxes[:, 1] * scales[:, 1]
        decoded[:, 2] = centers[:, 0] + boxes[:, 2] * scales[:, 0]
        decoded[:, 3] = centers[:, 1] + boxes[:, 3] * scales[:, 1]
        decoded_kps = np.repeat(centers, 5, axis=1) + kps * np.repeat(scales, 5, axis=1)
        sel = scores >= conf
        all_boxes.append(decoded[sel])
        all_scores.append(scores[sel])
        all_kps.append(decoded_kps[sel])
    boxes = np.concatenate(all_boxes)
    scores = np.concatenate(all_scores)
    kps = np.concatenate(all_kps)

    def to_image(xs: np.ndarray, ys: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        return (np.clip((xs * in_hw[1] - px) / scale, 0, img_w - 1),
                np.clip((ys * in_hw[0] - py) / scale, 0, img_h - 1))

    faces: list[Face] = []
    for i in _nms(boxes, scores):
        xs, ys = to_image(boxes[i, [0, 2]], boxes[i, [1, 3]])
        pts = kps[i].reshape(5, 2)
        kx, ky = to_image(pts[:, 0], pts[:, 1])
        pts_out = [(float(x), float(y)) for x, y in zip(kx, ky)]
        box = widen_box((float(xs[0]), float(ys[0]), float(xs[1]), float(ys[1])), pts_out, img_w, img_h)
        face = Face(box, float(scores[i]), pts_out)
        if plausible_face(face, img_w, img_h):
            faces.append(face)
    faces.sort(key=lambda f: -f.score)
    return faces


class Scrfd:
    """Blocking detector; call it from one thread only."""

    def __init__(self, hef: str | Path | None = None, conf: float = 0.4) -> None:
        from hailo_platform import FormatType, VDevice

        path = str(hef or hailo_models.hef("scrfd_10g.hef"))
        params = VDevice.create_params()
        params.group_id = "SHARED"
        self._conf = conf
        self._vdevice = VDevice(params)
        self._model = self._vdevice.create_infer_model(path)
        self._model.input().set_format_type(FormatType.UINT8)
        for out in self._model.outputs:
            out.set_format_type(FormatType.FLOAT32)
        self._ctx = self._model.configure()
        self._configured = self._ctx.__enter__()
        self._in_hw = tuple(self._model.input().shape)[:2]
        self._names = [o.name for o in self._model.outputs]
        self._closed = threading.Event()

    def detect(self, rgb: np.ndarray) -> list[Face]:
        h, w = rgb.shape[:2]
        canvas, scale, px, py = _letterbox(rgb, self._in_hw)
        bindings = self._configured.create_bindings()
        bindings.input().set_buffer(np.ascontiguousarray(canvas, dtype=np.uint8))
        for out in self._model.outputs:
            bindings.output(out.name).set_buffer(np.empty(out.shape, dtype=np.float32))
        self._configured.wait_for_async_ready(timeout_ms=INFER_TIMEOUT_MS)
        self._configured.run_async([bindings]).wait(INFER_TIMEOUT_MS)
        raw = {n: bindings.output(n).get_buffer() for n in self._names}
        return decode_faces(raw, self._in_hw, scale, px, py, w, h, self._conf)

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        try:
            self._ctx.__exit__(None, None, None)
        finally:
            self._configured = None
            self._vdevice = None
