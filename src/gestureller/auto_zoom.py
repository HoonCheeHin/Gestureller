"""Adapt desktop reach and the displayed preview without altering recognition input."""
from __future__ import annotations

import math
from typing import Any, Callable, Sequence

from .gestures import Point3D


class AutoZoom:
    """One controller per tracking session. All sizes are fractions of frame height."""

    def __init__(self) -> None:
        self._notify_after = 0.0
        self.reset()

    def reset(self) -> None:
        self._last_time: float | None = None
        self._near_since: float | None = None
        self._near_wrist: Point3D | None = None
        self._warning_since: float | None = None
        self._warned = False
        self._palm = 0.0
        self._reach = 0.0
        self._vertical_offset = 0.0
        self._crop = 1.0
        self._center = (0.5, 0.5)
        self.hint = ""

    def update(self, points: Sequence[Point3D], preview: Any, now: float, *,
               mirror: bool, locked: bool, single_hand: bool, idle: bool,
               zoom_out: Callable[[], bool], notify: Callable[[str], None]) -> Any:
        """Return a preview view. Never feed cropped pixels back into MediaPipe."""
        if preview is None:
            self.reset()
            return preview
        height, width = preview.shape[:2]
        aspect = width / height
        wrist, middle = points[0], points[9]
        # A pinch changes fingertip spacing. Estimate distance from the palm
        # bones instead, compensating for the frame's actual aspect ratio.
        size = max(math.hypot((a.x-b.x) * aspect, a.y-b.y)
                   for a, b in ((wrist, middle), (points[5], points[17])))
        dt = 0.0 if self._last_time is None else min(0.1, max(0.0, now - self._last_time))
        alpha = 1.0 - math.exp(-dt / 0.20)
        self._palm = size if self._last_time is None else self._palm + alpha * (size - self._palm)
        self._last_time = now

        # A large upright hand needs room below the fingertip for the wrist.
        # Keep the mapping fixed during pinch formation and through the drop.
        if not locked:
            near = min(1.0, max(0.0, (self._palm - 0.20) / 0.13))
            self._reach += alpha * (near - self._reach)
            offset = near * min(0.13, max(-0.13, (wrist.y - middle.y) * 0.4))
            self._vertical_offset += alpha * (offset - self._vertical_offset)

        left, right = min(p.x for p in points), max(p.x for p in points)
        top, bottom = min(p.y for p in points), max(p.y for p in points)
        edge = min(left, top, 1.0 - right, 1.0 - bottom)
        self._check_distance(now, wrist, edge, single_hand and idle and not locked, zoom_out, notify)
        if not single_hand or edge <= 0.02 or self._palm >= 0.20:
            self._crop = 1.0
            self._center = (0.5, 0.5)
            return preview

        # Zoom in only for a distant hand. Keep all landmarks plus padding,
        # using the already mirrored display frame. Slicing avoids a resize.
        target = max(0.60, min(1.0, self._palm / 0.14))
        self._crop += alpha * (target - self._crop)
        if self._crop >= 0.995:
            return preview
        if mirror:
            left, right = 1.0 - right, 1.0 - left
        span = min(1.0, max(self._crop, right-left+0.16, bottom-top+0.16))
        cx, cy = self._center
        cx += alpha * ((left + right) / 2 - cx)
        cy += alpha * ((top + bottom) / 2 - cy)
        self._center = cx, cy

        def origin(center: float, low: float, high: float) -> float:
            start = max(high + 0.08 - span, min(low - 0.08, center - span / 2))
            return max(0.0, min(1.0 - span, start))

        x = round(width * origin(cx, left, right))
        y = round(height * origin(cy, top, bottom))
        return preview[y:y+round(height * span), x:x+round(width * span)]

    def _check_distance(self, now: float, wrist: Point3D, edge: float, idle: bool,
                        zoom_out: Callable[[], bool], notify: Callable[[str], None]) -> None:
        # A brief forward tap must not change camera settings. Only step out
        # during sustained neutral pointing, and give the driver time to settle.
        if not idle or self._palm < 0.27:
            self._near_since = None
        elif (self._near_since is None or self._near_wrist is None
              or math.hypot(wrist.x-self._near_wrist.x, wrist.y-self._near_wrist.y) > 0.045):
            self._near_wrist = wrist
            self._near_since = now
        elif now - self._near_since >= 0.65:
            self._near_since = now
            if zoom_out():
                self._warning_since = None

        self.hint = ""
        if not idle or (self._palm < 0.36 and edge > 0.035):
            self._warning_since = None
            self._warned = False
        elif self._warning_since is None:
            self._warning_since = now
        elif now - self._warning_since >= 0.8:
            self.hint = ("Hand too close. Move back slightly." if self._palm >= 0.24
                         else "Hand near camera edge. Move toward the centre.")
            if not self._warned and now >= self._notify_after:
                notify(self.hint)
                self._warned = True
                self._notify_after = now + 8.0

    def pointer(self, y: float, sensitivity: float) -> tuple[float, float]:
        """Adjust the desktop mapping only. The saved sensitivity stays unchanged."""
        return y + self._vertical_offset, sensitivity * (1.0 + 0.60 * self._reach)
