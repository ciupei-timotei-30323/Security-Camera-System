from __future__ import annotations

import builtins

import cv2
import numpy as np
import pytest

from security_camera_pi.camera import Camera, CameraError
from security_camera_pi.config import Config, ConfigError


class _FakeVideoCapture:
    def __init__(self, device_index: int, frame: np.ndarray) -> None:
        self.device_index = device_index
        self.frame = frame
        self.properties: dict[int, float] = {}
        self.released = False

    def isOpened(self) -> bool:
        return not self.released

    def set(self, property_id: int, value: float) -> bool:
        self.properties[property_id] = value
        return True

    def read(self) -> tuple[bool, np.ndarray]:
        return True, self.frame.copy()

    def release(self) -> None:
        self.released = True


def _set_required_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> Config:
    monkeypatch.setenv("BACKEND_URL", "http://backend:8080")
    monkeypatch.setenv("API_KEY", "camera-key")
    monkeypatch.setenv("SYSTEM_ID", "sys-001")
    monkeypatch.delenv("CAMERA_BACKEND", raising=False)
    monkeypatch.delenv("CAMERA_DEVICE_INDEX", raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return Config.from_env(env_file=None)


def test_camera_backend_config_defaults_and_opencv_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    defaults = _set_required_env(monkeypatch)
    assert defaults.camera_backend == "auto"
    assert defaults.camera_device_index == 0

    configured = _set_required_env(
        monkeypatch,
        CAMERA_BACKEND="opencv",
        CAMERA_DEVICE_INDEX="2",
    )
    assert configured.camera_backend == "opencv"
    assert configured.camera_device_index == 2


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("CAMERA_BACKEND", "unknown", "CAMERA_BACKEND must be one of"),
        ("CAMERA_DEVICE_INDEX", "-1", "CAMERA_DEVICE_INDEX must be >= 0"),
    ],
)
def test_camera_backend_config_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
    message: str,
) -> None:
    with pytest.raises(ConfigError, match=message):
        _set_required_env(monkeypatch, **{name: value})


@pytest.mark.parametrize("backend", ["auto", "opencv"])
def test_opencv_backend_captures_frames_and_auto_falls_back(
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    source = np.zeros((6, 8, 3), dtype=np.uint8)
    source[:, :, 2] = 220
    captures: list[_FakeVideoCapture] = []

    def fake_video_capture(device_index: int) -> _FakeVideoCapture:
        capture = _FakeVideoCapture(device_index, source)
        captures.append(capture)
        return capture

    original_import = builtins.__import__
    picamera_imports = 0

    def import_without_picamera(name: str, *args, **kwargs):
        nonlocal picamera_imports
        if name == "picamera2":
            picamera_imports += 1
            raise ModuleNotFoundError("No module named 'picamera2'", name="picamera2")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_picamera)
    monkeypatch.setattr(cv2, "VideoCapture", fake_video_capture)

    camera = Camera(
        backend=backend,
        device_index=3,
        full_size=(4, 2),
        preview_size=(2, 1),
    )
    assert camera.backend == "opencv"
    assert captures[0].device_index == 3
    assert captures[0].properties[cv2.CAP_PROP_FRAME_WIDTH] == 4
    assert captures[0].properties[cv2.CAP_PROP_FRAME_HEIGHT] == 2
    assert picamera_imports == (1 if backend == "auto" else 0)

    camera.start()
    assert camera.capture_still_jpeg()
    assert camera.capture_preview_jpeg()
    assert camera.capture_motion_gray().shape == (1, 2)
    assert camera.capture_stream_frame((2, 1)).shape == (1, 2, 3)
    camera.close()
    assert captures[0].released


def test_opencv_capture_failure_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    class FailedCapture(_FakeVideoCapture):
        def read(self) -> tuple[bool, np.ndarray]:
            return False, self.frame

    monkeypatch.setattr(
        cv2,
        "VideoCapture",
        lambda device_index: FailedCapture(
            device_index,
            np.zeros((2, 4, 3), dtype=np.uint8),
        ),
    )
    camera = Camera(backend="opencv", full_size=(4, 2), preview_size=(2, 1))
    with pytest.raises(CameraError, match="OpenCV failed to capture a frame"):
        camera.capture_still_jpeg()
    camera.close()
