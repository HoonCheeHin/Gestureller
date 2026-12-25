# MODULE: Dependency/system reports and optional camera-free model verification.
from __future__ import annotations

import importlib.util
from importlib.metadata import version, PackageNotFoundError
import platform
import sys
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    ok: bool

    detail: str


def run_checks() -> list[Check]:
    # Report package presence; verify_vision separately checks actual model loading.
    checks = [
        Check("Python", sys.version_info >= (3, 10), platform.python_version()),
        Check("Windows", platform.system() == "Windows", platform.platform()),
    ]
    for module, label in (
        ("cv2", "OpenCV"),
        ("mediapipe", "MediaPipe"),
        ("numpy", "NumPy"),
        ("customtkinter", "CustomTkinter"),
        ("PIL", "Pillow"),
        ("win32gui", "pywin32"),
        ("psutil", "psutil"),
        ("winrt", "Windows Ink bindings"),
        ("pystray", "System tray"),
    ):
        present = importlib.util.find_spec(module) is not None
        checks.append(Check(label, present, "installed" if present else "missing"))
    return checks


def system_information() -> str:
    # Collect platform/package versions for the Settings information dialog.
    lines = [f"OS: {platform.platform()}", f"Python: {platform.python_version()} ({platform.architecture()[0]})"]
    for package in ("customtkinter", "mediapipe", "opencv-contrib-python", "numpy", "psutil", "pystray", "winrt-runtime"):
        try:
            detail = version(package)
        except PackageNotFoundError:
            detail = "not installed"
        lines.append(f"{package}: {detail}")
    return "\n".join(lines)


def verify_vision() -> Check:
    # Diagnose import/model compatibility using generated pixels, not the camera.
    """Load the actual native model and infer on a blank frame, without a camera."""
    detector = None
    try:
        import numpy as np
        from .config import TrackingSettings
        from .vision import GestureDetector
        detector = GestureDetector(TrackingSettings())
        frame = detector.detect_landmarks(np.zeros((240, 320, 3), dtype=np.uint8))
        return Check("MediaPipe inference", frame.landmarks is None, "hand model loaded; blank-frame inference complete")
    except Exception as exc:
        return Check("MediaPipe inference", False, str(exc))
    finally:
        if detector:
            detector.close()


def format_checks(checks: list[Check]) -> str:
    return "\n".join(f"[{'OK' if item.ok else '!!'}] {item.name}: {item.detail}" for item in checks)
