"""MS2130 UVC Capture Card Grabber (background 60fps ring slot + black-bar crop)."""
from __future__ import annotations

from pathlib import Path
import threading
import time

import cv2
import numpy as np
from PIL import Image

from toco.core.types import DeviceError
from .calibration import CalibrationProfile


def probe_uvc_device_index(
    preferred_width: int = 1920,
    preferred_height: int = 1080,
    max_index: int = 4,
) -> int:
    """Locate the first AVFoundation capture index delivering a valid frame (Hagibis MS2130 is index 0)."""
    for idx in range(max_index):
        cap = cv2.VideoCapture(idx, cv2.CAP_AVFOUNDATION)
        if not cap.isOpened():
            cap.release()
            continue
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, float(preferred_width))
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, float(preferred_height))
        ok, frame = cap.read()
        cap.release()
        if ok and frame is not None and frame.shape[1] >= preferred_width and frame.shape[0] >= preferred_height:
            return idx
    return 0


class UvcFrameGrabber:
    """Background 60fps UVC capture thread providing <20ms fresh cropped RGB screenshots."""

    def __init__(
        self,
        *,
        device_index: int | None = None,
        profile: CalibrationProfile | None = None,
    ) -> None:
        self.device_index = device_index
        self.profile = profile or CalibrationProfile.for_pixel8a_external()

        self._cap: cv2.VideoCapture | None = None
        self._active_index: int | None = None
        self._lock = threading.Lock()
        self._latest_bgr: np.ndarray | None = None
        self._latest_ts: float = 0.0
        self._fps_frames = 0
        self._fps_t0 = 0.0
        self.measured_fps: float = 0.0

        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._rec_lock = threading.Lock()
        self._rec_writer: cv2.VideoWriter | None = None
        self._rec_path: Path | None = None
        self._rec_frames = 0
        self._rec_started_t = 0.0

    def _open_capture(self, idx: int) -> cv2.VideoCapture | None:
        cap = cv2.VideoCapture(idx, cv2.CAP_AVFOUNDATION)
        if not cap.isOpened():
            cap.release()
            return None
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, float(self.profile.hdmi_width))
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, float(self.profile.hdmi_height))
        return cap

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        idx = (
            self.device_index
            if self.device_index is not None
            else probe_uvc_device_index(self.profile.hdmi_width, self.profile.hdmi_height)
        )
        cap = self._open_capture(idx)
        if cap is None:
            raise DeviceError(f"Failed to open UVC capture card index={idx}")
        self._active_index = idx
        self._cap = cap
        self._stop_evt.clear()
        self._fps_t0 = time.monotonic()
        self._fps_frames = 0
        self._thread = threading.Thread(target=self._capture_loop, name="uvc-grabber", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        self.stop_recording()
        if self._cap is not None:
            try:
                self._cap.release()
            finally:
                self._cap = None

    def __enter__(self) -> "UvcFrameGrabber":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    def _reconnect_capture(self) -> cv2.VideoCapture | None:
        if self._cap is not None:
            try:
                self._cap.release()
            finally:
                self._cap = None
        idx = (
            self.device_index
            if self.device_index is not None
            else (
                self._active_index
                if self._active_index is not None
                else probe_uvc_device_index(self.profile.hdmi_width, self.profile.hdmi_height)
            )
        )
        cap = self._open_capture(idx)
        if cap is not None:
            self._active_index = idx
            self._cap = cap
        return cap

    def _capture_loop(self) -> None:
        consecutive_failures = 0
        reconnect_threshold = 40  # ~200ms of failed reads triggers AVFoundation reopen
        while not self._stop_evt.is_set():
            cap = self._cap
            if cap is None:
                cap = self._reconnect_capture()
                if cap is None:
                    self._stop_evt.wait(0.5)
                    continue
            ok, frame = cap.read()
            if not ok or frame is None:
                consecutive_failures += 1
                if consecutive_failures >= reconnect_threshold:
                    consecutive_failures = 0
                    self._reconnect_capture()
                    self._stop_evt.wait(0.25)
                else:
                    time.sleep(0.005)
                continue
            consecutive_failures = 0
            now = time.monotonic()
            with self._lock:
                self._latest_bgr = frame
                self._latest_ts = now
            with self._rec_lock:
                if self._rec_writer is not None:
                    cropped = self._crop_bgr(frame)
                    self._rec_writer.write(cropped)
                    self._rec_frames += 1
            self._fps_frames += 1
            dt = now - self._fps_t0
            if dt >= 1.0:
                self.measured_fps = self._fps_frames / dt
                self._fps_frames = 0
                self._fps_t0 = now

    def grab_raw_bgr(self, *, wait_fresh: bool = False, timeout_s: float = 2.0) -> np.ndarray:
        t0 = time.monotonic()
        req_ts = t0 if wait_fresh else 0.0
        while time.monotonic() - t0 < timeout_s:
            with self._lock:
                if self._latest_bgr is not None and self._latest_ts >= req_ts:
                    return self._latest_bgr.copy()
            time.sleep(0.005)
        raise DeviceError("Timed out waiting for UVC frame from capture card")

    def _crop_bgr(self, bgr: np.ndarray) -> np.ndarray:
        p = self.profile
        h, w = bgr.shape[:2]
        x0 = max(0, min(w - 1, p.crop_x0))
        x1 = max(x0 + 1, min(w, p.crop_x1))
        y0 = max(0, min(h - 1, p.crop_y0))
        y1 = max(y0 + 1, min(h, p.crop_y1))
        return bgr[y0:y1, x0:x1]

    def grab_image(self, *, crop_content: bool = True, wait_fresh: bool = True) -> Image.Image:
        bgr = self.grab_raw_bgr(wait_fresh=wait_fresh)
        if crop_content:
            bgr = self._crop_bgr(bgr)
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        return Image.fromarray(rgb)

    def start_recording(self, output_path: Path, *, fps: float = 30.0) -> dict[str, object]:
        frame = self._crop_bgr(self.grab_raw_bgr(wait_fresh=True))
        h, w = frame.shape[:2]
        output_path.parent.mkdir(parents=True, exist_ok=True)
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        writer = cv2.VideoWriter(str(output_path), fourcc, float(fps), (w, h))
        if not writer.isOpened():
            raise DeviceError(f"Failed to open VideoWriter at {output_path}")
        with self._rec_lock:
            if self._rec_writer is not None:
                self._rec_writer.release()
            self._rec_writer = writer
            self._rec_path = output_path
            self._rec_frames = 0
            self._rec_started_t = time.monotonic()
        return {"ok": True, "path": str(output_path), "width": w, "height": h, "fps": fps}

    def stop_recording(self) -> dict[str, object]:
        with self._rec_lock:
            writer = self._rec_writer
            path = self._rec_path
            frames = self._rec_frames
            elapsed_s = round(time.monotonic() - self._rec_started_t, 3) if self._rec_started_t else 0.0
            self._rec_writer = None
            self._rec_path = None
        if writer is not None:
            writer.release()
        return {
            "ok": path is not None,
            "path": str(path) if path else None,
            "frames": frames,
            "elapsed_s": elapsed_s,
        }

    def save_snapshot(self, out_path: Path, *, crop_content: bool = True) -> dict[str, int | float | str]:
        t0 = time.monotonic()
        img = self.grab_image(crop_content=crop_content, wait_fresh=True)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(out_path)
        return {
            "path": str(out_path),
            "width": img.width,
            "height": img.height,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
        }
