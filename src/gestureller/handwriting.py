# MODULE: Vector ink storage and local Windows Ink text recognition.
# Recognition produces candidates; ui.py separately validates the typing target.
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from dataclasses import dataclass


@dataclass(frozen=True)
class InkSnapshot:
    # Copy of strokes plus revision/time; revisions reject stale worker results.
    strokes: list[list[tuple[float, float]]]
    revision: int
    updated_at: float
    pen_down: bool


class HandwritingBuffer:
    """Thread-safe vector ink shared by capture and recognition workers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._strokes: list[list[tuple[float, float]]] = []
        self._revision = 0
        self._updated_at = 0.0
        self._pen_down = False
        self._point_count = 0

    def update(self, point: tuple[float, float] | None, pen_down: bool) -> None:
        # Start/extend a stroke while pen-down and close it when the pen lifts.
        with self._lock:
            if pen_down and point is not None and self._point_count < 20000:
                if not self._pen_down:
                    self._strokes.append([])
                stroke = self._strokes[-1]
                if not stroke or sum((a - b) ** 2 for a, b in zip(stroke[-1], point)) >= 1.0:
                    stroke.append(point)
                    self._point_count += 1
                    self._revision += 1
                    self._updated_at = time.monotonic()
            if self._pen_down and not pen_down:
                self._updated_at = time.monotonic()
            self._pen_down = pen_down and self._point_count < 20000

    def clear(self) -> int:
        with self._lock:
            self._strokes = []
            self._point_count = 0
            self._pen_down = False
            self._revision += 1
            self._updated_at = time.monotonic()
            return self._revision

    def snapshot(self) -> InkSnapshot:
        with self._lock:
            return InkSnapshot([list(stroke) for stroke in self._strokes], self._revision,
                               self._updated_at, self._pen_down)

    def undo_stroke(self) -> bool:
        # Remove one ink stroke; do not send Backspace to an application.
        with self._lock:
            if not self._strokes:
                return False
            self._point_count -= len(self._strokes.pop())
            self._pen_down = False
            self._revision += 1
            self._updated_at = time.monotonic()
            return True

    def restore(self, strokes: list[list[tuple[float, float]]]) -> None:
        with self._lock:
            self._strokes = [list(stroke) for stroke in strokes]
            self._point_count = sum(map(len, self._strokes))
            self._pen_down = False
            self._revision += 1
            self._updated_at = time.monotonic()


def recognize_handwriting(strokes: list[list[tuple[float, float]]]) -> list[str]:
    # EXTEND: A different handwriting backend belongs behind this candidate-list
    # interface. Retain process isolation, timeouts and the UI revision checks.
    """Run WinRT on a process main thread, keeping the GUI responsive."""
    if getattr(sys, "frozen", False):
        helper = Path(sys.executable).with_name("GesturellerInk.exe")
        if not helper.is_file():
            raise RuntimeError("GesturellerInk.exe is missing. Keep the complete application folder together.")
        command = [str(helper)]
    else:
        command = [sys.executable, "-m", "gestureller.handwriting"]
    result = subprocess.run(
        command,
        input=json.dumps(strokes), text=True, encoding="utf-8",
        capture_output=True, timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Windows handwriting recognition failed")
    return json.loads(result.stdout)


def _recognize_local(strokes: list[list[tuple[float, float]]]) -> list[str]:
    """Recognize vector ink using installed Windows handwriting packs."""
    from winrt.runtime import ApartmentType, init_apartment, uninit_apartment

    init_apartment(ApartmentType.MULTI_THREADED)
    try:
        return asyncio.run(_recognize(strokes))
    finally:
        uninit_apartment()


async def _recognize(strokes: list[list[tuple[float, float]]]) -> list[str]:
    # Rebuild vector strokes for the installed Windows recognizer/language pack.
    from winrt.windows.foundation import Point
    from winrt.windows.ui.input.inking import (
        InkRecognitionTarget, InkRecognizerContainer, InkStrokeBuilder, InkStrokeContainer,
    )

    recognizer = InkRecognizerContainer()
    available = recognizer.get_recognizers()
    if not available:
        raise RuntimeError("Install a Handwriting language pack in Windows Settings > Time & language.")
    # Prefer English on this MVP; Windows supplies the actual recognition model.
    preferred = next((item for item in available if "English (US)" in item.name), available[0])
    recognizer.set_default_recognizer(preferred)
    container = InkStrokeContainer()
    builder = InkStrokeBuilder()
    for stroke in strokes:
        if not stroke:
            continue
        points = [Point(x, y) for x, y in stroke]
        if len(points) == 1:
            points.append(Point(points[0].x + 0.1, points[0].y))
        container.add_stroke(builder.create_stroke(points))
    if not container.get_strokes():
        return []
    results = await asyncio.wait_for(
        recognizer.recognize_async(container, InkRecognitionTarget.ALL), timeout=15.0
    )
    # Windows returns word-level alternatives; keep a small set of full-text
    # choices, preserving the recognizer's reading order.
    choices = [""]
    for result in results:
        words = list(result.get_text_candidates())[:3]
        if words:
            choices = [f"{prefix} {word}".strip() for prefix in choices for word in words][:9]
    return list(dict.fromkeys(choice for choice in choices if choice))


def worker_main() -> int:
    # Helper process protocol: receive JSON strokes, return JSON text candidates.
    try:
        print(json.dumps(_recognize_local(json.load(sys.stdin))))
        return 0
    except Exception as error:
        print(str(error) or type(error).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(worker_main())
