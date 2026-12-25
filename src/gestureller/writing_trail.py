# MODULE: Preview-side stroke rendering; separate from desktop Windows Ink text.
from __future__ import annotations

from typing import Any


class WritingTrail:
    """A bounded, in-memory ink layer showing the executed cursor path."""

    def __init__(self) -> None:
        self._ink: Any = None
        self._previous: tuple[int, int] | None = None

    def clear(self) -> None:
        self._ink = None
        self._previous = None

    def lift_pen(self) -> None:
        # Break the line so the next stroke does not connect across a pen-up gap.
        self._previous = None

    def render(
        self, frame: Any, cursor: tuple[float, float] | None, pen_down: bool
    ) -> Any:
        # Draw onto an image using normalized cursor coordinates; this helper
        # does not perform text recognition or send input to a target window.
        import cv2
        import numpy as np

        if self._ink is None or self._ink.shape != frame.shape:
            self._ink = np.zeros_like(frame)
            self._previous = None
        height, width = frame.shape[:2]
        if pen_down and cursor is not None:
            # The input is the already mirrored, smoothed screen position,
            # normalized to [0, 1]. Do not mirror the ink a second time.
            point = (
                round(max(0.0, min(1.0, cursor[0])) * (width - 1)),
                round(max(0.0, min(1.0, cursor[1])) * (height - 1)),
            )
            color = (80, 255, 80)
            if self._previous is not None:
                cv2.line(self._ink, self._previous, point, color, 3, cv2.LINE_AA)
            else:
                cv2.circle(self._ink, point, 2, color, -1, cv2.LINE_AA)
            self._previous = point
        else:
            self.lift_pen()
        mask = np.any(self._ink != 0, axis=2)
        frame[mask] = self._ink[mask]
        return frame
