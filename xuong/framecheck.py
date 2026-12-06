"""Segment sanity checks with OpenCV: mean luma + frontal face detection."""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

_cascade = None


def _face_cascade():
    global _cascade
    if _cascade is None:
        _cascade = cv2.CascadeClassifier(
            cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        )
    return _cascade


def mean_luma(frame: np.ndarray) -> float:
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    return float(gray.mean())


def has_face(frame: np.ndarray) -> bool:
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    min_side = max(8, int(frame.shape[0] * 0.08))
    faces = _face_cascade().detectMultiScale(
        gray, scaleFactor=1.1, minNeighbors=6, minSize=(min_side, min_side)
    )
    return len(faces) > 0


def sample_video_frames(path: Path, start: float, seg_len: float) -> list[np.ndarray]:
    cap = cv2.VideoCapture(str(path))
    frames = []
    try:
        for frac in (0.1, 0.5, 0.9):
            cap.set(cv2.CAP_PROP_POS_MSEC, (start + seg_len * frac) * 1000.0)
            ok, frame = cap.read()
            if ok and frame is not None:
                frames.append(frame)
    finally:
        cap.release()
    return frames


def check_video_segment(path: Path, start: float, seg_len: float,
                        min_luma: float, face_check: bool) -> str | None:
    """Return a rejection reason, or None if the segment is usable."""
    frames = sample_video_frames(path, start, seg_len)
    if not frames:
        return "không đọc được frame"
    for fr in frames:
        if mean_luma(fr) < min_luma:
            return f"quá tối (luma {mean_luma(fr):.1f})"
        if face_check and has_face(fr):
            return "có mặt người"
    return None


def check_image(path: Path, min_luma: float, face_check: bool,
                min_side: int = 0, min_aspect: float = 0.0,
                max_aspect: float = 99.0) -> str | None:
    frame = cv2.imread(str(path))
    if frame is None:
        return "không đọc được ảnh"
    h, w = frame.shape[:2]
    if min(w, h) < min_side:
        return f"ảnh nhỏ ({w}x{h}, cần cạnh >= {min_side}px)"
    aspect = w / h
    if not (min_aspect <= aspect <= max_aspect):
        return f"tỉ lệ khung {aspect:.2f} ngoài [{min_aspect}, {max_aspect}]"
    if mean_luma(frame) < min_luma:
        return f"quá tối (luma {mean_luma(frame):.1f})"
    if face_check and has_face(frame):
        return "có mặt người"
    return None
