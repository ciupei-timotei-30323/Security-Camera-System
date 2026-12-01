"""Camera wrapper with Picamera2 and OpenCV capture backends."""

from __future__ import annotations

import logging
import threading

import cv2
import numpy as np

from .frames import frame_to_bgr, frame_to_jpeg, i420_y_plane

FULL_WIDTH = 1920
FULL_HEIGHT = 1080
PREVIEW_WIDTH = 640
PREVIEW_HEIGHT = 360
STILL_JPEG_QUALITY = 90
PREVIEW_JPEG_QUALITY = 60

logger = logging.getLogger(__name__)


class CameraError(RuntimeError):
    """Raised when the camera cannot produce a frame."""


class Camera:
    """Owns one camera backend and serializes access to it.

    Picamera2 formats:
    - ``main``: 1920x1080 RGB888. Picamera2 stores RGB888 in BGR byte order,
      which is exactly what OpenCV expects for JPEG encoding. Used for stills
      and, downscaled, for the live preview.
    - ``lores``: 640x360 YUV420. Used only for motion detection, where the
      first ``height`` rows are the Y/luma plane.

    OpenCV cameras produce BGR frames. They are resized to the same main and
    preview dimensions before being used by the existing still, preview,
    motion, and stream paths. Every capture is protected by one lock.
    """

    def __init__(
        self,
        *,
        full_size: tuple[int, int] = (FULL_WIDTH, FULL_HEIGHT),
        preview_size: tuple[int, int] = (PREVIEW_WIDTH, PREVIEW_HEIGHT),
        backend: str = "auto",
        device_index: int = 0,
    ) -> None:
        if backend not in ("auto", "picamera2", "opencv"):
            raise CameraError(f"unsupported camera backend {backend!r}")
        if device_index < 0:
            raise CameraError("camera device index must be >= 0")

        self._full_size = full_size
        self._preview_size = preview_size
        self._lock = threading.Lock()
        self._started = False
        self._picam2 = None
        self._opencv = None
        self.backend = backend

        if backend == "opencv":
            self._open_opencv(device_index)
            return

        try:
            from picamera2 import Picamera2
        except (ImportError, OSError) as exc:
            if backend == "picamera2":
                raise CameraError(
                    "Picamera2 is unavailable; install it or set CAMERA_BACKEND=opencv"
                ) from exc
            logger.info(
                "picamera2_unavailable_falling_back",
                extra={
                    "event": "picamera2_unavailable_falling_back",
                    "camera_backend": "opencv",
                    "error_type": type(exc).__name__,
                },
            )
            self._open_opencv(device_index)
            return

        self.backend = "picamera2"
        self._picam2 = Picamera2()
        config = self._picam2.create_video_configuration(
            main={"size": self._full_size, "format": "RGB888"},
            lores={"size": self._preview_size, "format": "YUV420"},
            buffer_count=4,
        )
        self._picam2.configure(config)

    def _open_opencv(self, device_index: int) -> None:
        capture = cv2.VideoCapture(device_index)
        if not capture.isOpened():
            capture.release()
            raise CameraError(f"could not open OpenCV camera device index {device_index}")

        capture.set(cv2.CAP_PROP_FRAME_WIDTH, self._full_size[0])
        capture.set(cv2.CAP_PROP_FRAME_HEIGHT, self._full_size[1])
        self._opencv = capture
        self.backend = "opencv"

    def start(self) -> None:
        if self._started:
            return
        if self._picam2 is not None:
            self._picam2.start()
        elif self._opencv is None or not self._opencv.isOpened():
            raise CameraError("OpenCV camera is not open")
        self._started = True

    def close(self) -> None:
        if self._picam2 is not None:
            if not self._started:
                return
            self._started = False
            try:
                self._picam2.stop()
            finally:
                self._picam2.close()
            return

        self._started = False
        if self._opencv is not None:
            self._opencv.release()
            self._opencv = None

    def capture_motion_gray(self) -> np.ndarray:
        if getattr(self, "_opencv", None) is not None:
            frame = self._capture_main_frame()
            width, height = self._preview_size
            preview = cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)
            return cv2.cvtColor(preview, cv2.COLOR_BGR2GRAY)

        with self._lock:
            frame = self._picam2.capture_array("lores")
        return i420_y_plane(frame, self._preview_size)

    def capture_preview_jpeg(self, quality: int = PREVIEW_JPEG_QUALITY) -> bytes:
        frame = self._capture_main_frame()
        # Validate before resize so a wrong/misordered buffer raises a clear
        # FrameFormatError rather than being resized into another bad frame.
        frame_to_bgr(frame, "BGR", expected_size=self._full_size)
        width, height = self._preview_size
        preview = cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)
        return frame_to_jpeg(
            preview,
            "BGR",
            quality,
            expected_size=self._preview_size,
        )

    def capture_stream_frame(self, size: tuple[int, int]) -> np.ndarray:
        """Returns a BGR frame resized to ``size`` for the RTSP/H.264 publisher.

        Uses the same backend and capture lock as the still path, so the streamer never races the
        motion or preview loops for the camera.
        """

        width, height = size
        if width <= 0 or height <= 0:
            raise CameraError(f"invalid stream size {size}")

        frame = self._capture_main_frame()
        frame_to_bgr(frame, "BGR", expected_size=self._full_size)
        if (width, height) == self._full_size:
            return frame
        return cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)

    def capture_still_jpeg(self, quality: int = STILL_JPEG_QUALITY) -> bytes:
        frame = self._capture_main_frame()
        return frame_to_jpeg(
            frame,
            "BGR",
            quality,
            expected_size=self._full_size,
        )

    def _capture_main_frame(self) -> np.ndarray:
        with self._lock:
            capture = getattr(self, "_opencv", None)
            if capture is None:
                return self._picam2.capture_array("main")

            ok, frame = capture.read()
            if not ok or frame is None:
                raise CameraError("OpenCV failed to capture a frame")
            if frame.dtype != np.uint8 or frame.ndim != 3 or frame.shape[2] != 3:
                raise CameraError(
                    f"OpenCV returned an invalid BGR frame with shape {frame.shape}"
                )

            width, height = self._full_size
            if frame.shape[:2] != (height, width):
                interpolation = (
                    cv2.INTER_AREA
                    if frame.shape[1] > width or frame.shape[0] > height
                    else cv2.INTER_LINEAR
                )
                frame = cv2.resize(frame, (width, height), interpolation=interpolation)
            return frame
