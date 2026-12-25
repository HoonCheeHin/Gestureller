# MODULE: Measure each physical hand and validate gestures inside a virtual canvas.
# Calibration changes thresholds, not MediaPipe model weights.
"""Camera-only calibration and virtual practice. No OS input is used here."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from statistics import median
from typing import Sequence

from .gestures import PinchCursorAnchor, Point3D, distance
from .vision import DetectedHand


@dataclass(frozen=True)
class CalibrationStep:
    kind: str
    hand: str
    instruction: str


@dataclass(frozen=True)
class CalibrationFeedback:
    instruction: str
    detected: str
    status: str
    success: bool
    cursor: tuple[float, float] | None = None


def preview_side(hand: DetectedHand, mirror: bool) -> str:
    x = 1 - hand.wrist.x if mirror else hand.wrist.x
    return "left" if x < 0.5 else "right"


def physical_hand_side(hand: DetectedHand) -> str | None:
    if hand.handedness == "Right":
        return "left"
    if hand.handedness == "Left":
        return "right"
    return None


def hand_distances(hand: DetectedHand) -> tuple[float, float]:
    # Use the same wrist-to-middle-MCP scale as normal gesture recognition.
    points = hand.landmarks
    if len(points) != 21:
        raise ValueError("Show the whole hand, including the wrist")
    scale = distance(points[0], points[9])
    if scale < 0.025:
        raise ValueError("Show the whole hand, including the wrist")
    return distance(points[4], points[8]) / scale, distance(points[4], points[12]) / scale


class CalibrationSession:
    # EXTEND: NEW PRACTICE STEP - register instructions in __init__, score it in
    # _practice, and match ui._draw_calibration_targets to the same coordinates.
    # Add saved threshold fields to config validation/schema only if needed.

    def __init__(self, *, rhythm_mode: bool, mirror: bool, double_click_seconds: float = 0.5):
        self.rhythm_mode = rhythm_mode
        self.mirror = mirror
        self.double_click_seconds = double_click_seconds
        self.steps: list[CalibrationStep] = []
        for hand in ("left", "right"):
            self.steps.extend(CalibrationStep(pose, hand, f"{hand.title()} Hand: {message}")
                              for pose, message in (
                                  ("open", "open your hand and separate the fingers"),
                                  ("index", "touch thumb and index fingertips; keep middle apart"),
                                  ("middle", "touch thumb and middle; keep index apart")))
        if rhythm_mode:
            practice = (("rhythm_taps", "tap the target with three quick index pinches"),
                        ("rhythm_hold", "pinch and hold for a long note, then release"))
        else:
            practice = (("click", "aim at the target, pinch index briefly and release"),
                        ("double", "aim at the target, pinch index twice quickly"),
                        ("right_click", "aim at the target, pinch middle briefly and release"),
                        ("left_drag", "pinch index, hold, move from pickup to drop target, then release"),
                        ("right_drag", "pinch middle, hold, move from pickup to drop target, then release"))
        # Each hand is a complete, independent section: poses followed by practice.
        left_captures, right_captures = self.steps[:3], self.steps[3:]
        self.steps = (left_captures + [CalibrationStep(kind, "left", f"Left Hand: {message}")
                                       for kind, message in practice] + right_captures +
                      [CalibrationStep(kind, "right", f"Right Hand: {message}")
                       for kind, message in practice])
        self.position = 0
        self._tracked_wrist: Point3D | None = None
        self._tracked_label: str | None = None
        self.samples: dict[str, dict[str, tuple[float, float]]] = {"left": {}, "right": {}}
        self._measurements: deque[tuple[float, float]] = deque(maxlen=12)
        self._distances: dict[str, deque[tuple[float, float]]] = {side: deque(maxlen=3) for side in self.samples}
        self._pressed = False
        self._cursor_anchor = PinchCursorAnchor()
        self._armed = False
        self._down_at: float | None = None
        self._down_cursor: tuple[float, float] | None = None
        self._moved = False
        self._tap_times: list[float] = []
        self._short_durations: dict[str, list[float]] = {"left": [], "right": []}
        self._step_duration_start = 0
        self._success = False
        self._detected = "No hand"
        self._message = "Show the requested hand"

    @property
    def step(self) -> CalibrationStep | None:
        return self.steps[self.position] if self.position < len(self.steps) else None

    @property
    def complete(self) -> bool:
        return self.step is None

    @property
    def success(self) -> bool:
        return self._success

    @property
    def current_hand(self) -> str:
        return self.step.hand if self.step else "right"

    def section_progress(self, hand: str) -> tuple[int, int, str]:
        positions = [index for index, step in enumerate(self.steps) if step.hand == hand]
        completed = sum(index < self.position for index in positions)
        if self.step and self.step.hand == hand and self._success:
            completed += 1
        status = ("complete" if completed == len(positions) else
                  "active" if self.step and self.step.hand == hand else "waiting")
        return completed, len(positions), status

    def _reset_step(self) -> None:
        self._cursor_anchor.reset()
        self._measurements.clear()
        for history in self._distances.values():
            history.clear()
        self._pressed = False
        self._armed = False
        self._down_at = None
        self._down_cursor = None
        self._moved = False
        self._tap_times.clear()
        self._success = False
        self._detected = "No hand"
        self._message = "Show the requested hand"

    def next_step(self) -> bool:
        # Advance only after success; hand changes reset hand-selection identity.
        if not self._success or self.step is None:
            return False
        previous_hand = self.step.hand
        self.position += 1
        self._reset_step()
        if self.step is None or self.step.hand != previous_hand:
            self._tracked_wrist = None
            self._tracked_label = None
        if self.step is not None:
            self._step_duration_start = len(self._short_durations[self.step.hand])
        return True

    def retry_step(self) -> None:
        # Discard this step's measurements without erasing the other hand's work.
        step = self.step
        if step is None:
            return
        if step.kind in ("open", "index", "middle"):
            self.samples[step.hand].pop(step.kind, None)
        del self._short_durations[step.hand][self._step_duration_start:]
        self._reset_step()
        self._tracked_wrist = None
        self._tracked_label = None
        self._message = "Retry: show the requested hand and repeat this test"

    def retry_hand(self) -> None:
        # Restart only the current physical hand's complete calibration section.
        hand = self.current_hand
        self.samples[hand].clear()
        self._short_durations[hand].clear()
        self.position = next(index for index, step in enumerate(self.steps) if step.hand == hand)
        self._step_duration_start = 0
        self._reset_step()
        self._tracked_wrist = None
        self._tracked_label = None
        self._message = f"{hand.title()} Hand restarted. Open this hand to begin"

    def next_or_retry(self) -> bool:
        if self._success:
            return self.next_step()
        self.retry_step()
        return False

    def _thresholds(self, side: str, kind: str) -> tuple[float, float]:
        # Derive separate close/release thresholds from this hand's open/contact
        # samples, retaining a hysteresis gap rather than one noisy cutoff.
        open_value = self.samples[side]["open"][0 if kind == "index" else 1]
        closed_value = self.samples[side][kind][0 if kind == "index" else 1]
        gap = open_value - closed_value
        return (closed_value + min(0.08, gap * 0.20),
                closed_value + min(0.20, gap * 0.45))

    def _hold_threshold(self, side: str) -> float:
        # Use observed short-pinch durations to choose a bounded drag-hold time.
        return min(0.50, max(0.26, max(self._short_durations[side], default=0.20) + 0.12))

    def values(self) -> dict[str, dict[str, float]]:
        # Export completed values; the UI decides whether to Save or discard them.
        if not self.complete:
            raise ValueError("Complete every calibration step before saving")
        values = {}
        for side in ("left", "right"):
            hold = self._hold_threshold(side)
            index_on, index_off = self._thresholds(side, "index")
            middle_on, middle_off = self._thresholds(side, "middle")
            values[side] = {"middle_on": middle_on, "middle_off": middle_off,
                            "hold_seconds": hold}
            values[side].update(index_on=index_on, index_off=index_off)
            if self.rhythm_mode:
                values[side].update(rhythm_on=index_on, rhythm_off=index_off)
        return values

    def observe(self, hands: Sequence[DetectedHand], now: float) -> CalibrationFeedback:
        # One frame: select the requested hand -> normalize -> capture/practice ->
        # feedback. Never call InputInjector: practice cannot control another app.
        step = self.step
        if step is None:
            return CalibrationFeedback("Calibration complete", self._detected, "Press Save to apply to this profile", True)
        hand = self._select_hand(hands, step.hand)
        if hand is None:
            self._cursor_anchor.reset()
            had_tracking = bool(self._measurements or self._pressed or self._distances[step.hand])
            self._measurements.clear()
            self._distances[step.hand].clear()
            self._pressed = False
            self._armed = False
            self._down_at = None
            self._moved = False
            self._tap_times.clear()
            self._tracked_wrist = None
            visible_sides = {physical_hand_side(item) for item in hands}
            wrong_hand = len(hands) == 1 and ("right" if step.hand == "left" else "left") in visible_sides
            self._detected = ("Wrong hand detected" if wrong_hand else
                              "Hand lost" if had_tracking else "No hand detected")
            self._message = (f"Show your {step.hand} hand; the other hand has its own section"
                             if wrong_hand else
                             "Keep the same hand visible; press Retry to restart this test"
                             if had_tracking else
                             f"Show your {step.hand} hand, including the wrist, in good light")
            return self.feedback()
        try:
            index, middle = hand_distances(hand)
        except ValueError as exc:
            self._cursor_anchor.reset()
            self._measurements.clear()
            self._distances[step.hand].clear()
            self._pressed = False
            self._armed = False
            self._detected = "Unclear hand"
            self._message = str(exc)
            return self.feedback()
        cursor = (1 - hand.landmarks[8].x if self.mirror else hand.landmarks[8].x,
                  hand.landmarks[8].y)
        if step.kind in ("open", "index", "middle"):
            if not self._success:
                self._capture(step, index, middle)
        elif not self._success:
            kind = "middle" if step.kind in ("right_click", "right_drag") else "index"
            is_drag = step.kind in ("left_drag", "right_drag")
            phase = ("drag" if is_drag and self._pressed and self._down_at is not None
                     and now - self._down_at >= self._hold_threshold(step.hand)
                     else "pending" if self._pressed else None)
            tip, _ = self._cursor_anchor.update(
                hand.landmarks[8], hand.landmarks[5], (index, middle),
                (self._thresholds(step.hand, "index")[1],
                 self._thresholds(step.hand, "middle")[1]), now,
                phase=phase, kind=kind if self._pressed else None,
                eligible=(kind == "index" and self._armed, kind == "middle" and self._armed))
            cursor = (1 - tip.x if self.mirror else tip.x, tip.y)
            was_pressed = self._pressed
            self._practice(step, index, middle, cursor, now)
            if was_pressed and not self._pressed:
                self._cursor_anchor.finish()
        return self.feedback(cursor)

    def feedback(self, cursor: tuple[float, float] | None = None) -> CalibrationFeedback:
        step = self.step
        return CalibrationFeedback(step.instruction if step else "Calibration complete",
                                   self._detected, self._message, self._success, cursor)

    def _select_hand(self, hands: Sequence[DetectedHand], side: str) -> DetectedHand | None:
        # Physical handedness stays independent of the mirrored preview position.
        # MediaPipe's label is stable through a centre crossing. Wrist position
        # only chooses a hand when no handedness label is available.
        candidates = [hand for hand in hands if physical_hand_side(hand) == side]
        if self._tracked_wrist is not None:
            candidates += [hand for hand in hands if hand.handedness is None]
            candidates = sorted(candidates, key=lambda hand: distance(hand.wrist, self._tracked_wrist))
            if not candidates or distance(candidates[0].wrist, self._tracked_wrist) > 0.30:
                return None
            chosen = candidates[0]
        elif candidates:
            chosen = candidates[0]
        else:

            fallback = [hand for hand in hands if hand.handedness is None and
                        ((hand.wrist.x >= 0.5) == (side == "left"))]
            if not fallback:
                return None
            chosen = fallback[0]
        if self._tracked_label and chosen.handedness and chosen.handedness != self._tracked_label:
            return None
        self._tracked_wrist = chosen.wrist
        self._tracked_label = chosen.handedness or self._tracked_label
        return chosen

    def _capture(self, step: CalibrationStep, index: float, middle: float) -> None:
        # Accept a pose sample only after enough stable, separated measurements.
        self._measurements.append((index, middle))
        self._detected = f"Index {index:.2f} · middle {middle:.2f} hand widths"
        if len(self._measurements) < 8:
            self._message = f"Hold steady: {len(self._measurements)}/8 clear frames"
            return
        indices = [item[0] for item in self._measurements]
        middles = [item[1] for item in self._measurements]
        def unstable(values: list[float]) -> bool:
            ordered = sorted(values)
            quartile = len(ordered) // 4
            return (ordered[-quartile-1] - ordered[quartile] > 0.30 or
                    median(abs(value - median(values)) for value in values) > 0.16)
        if unstable(indices) or unstable(middles):
            self._message = "Landmarks are unstable. Hold still, improve lighting, or press Retry"
            return
        ix, mid = median(indices), median(middles)
        if step.kind == "open":
            valid = ix > 0.28 and mid > 0.28
        else:
            if "open" not in self.samples[step.hand]:
                valid = False
            else:
                open_ix, open_mid = self.samples[step.hand]["open"]
                closed, other, opening = (ix, mid, open_ix) if step.kind == "index" else (mid, ix, open_mid)
                valid = closed < opening - 0.18 and other > closed + 0.10
        if not valid:
            self._measurements.clear()
            self._message = ("Spread your thumb away from index and middle, then hold steady"
                             if step.kind == "open" else
                             "Touch only the requested fingertip; separate the other finger or press Retry")
            return
        self.samples[step.hand][step.kind] = (ix, mid)
        self._success = True
        self._message = "Clear sample captured. Press Next"

    def _practice(self, step: CalibrationStep, index: float, middle: float,
                  cursor: tuple[float, float], now: float) -> None:
        # Virtual scoring: release-to-rearm, target aim, pinch timing and actual
        # movement determine success. Mirror only the displayed target positions.
        kind = "middle" if step.kind in ("right_click", "right_drag") else "index"
        history = self._distances[step.hand]
        history.append((index, middle))
        stable = median(item[0 if kind == "index" else 1] for item in history)
        on, off = self._thresholds(step.hand, kind)
        other = median(item[1 if kind == "index" else 0] for item in history)
        other_on, _ = self._thresholds(step.hand, "middle" if kind == "index" else "index")
        preview_left = (step.hand == "left") == self.mirror
        pickup_x = 0.34 if preview_left else 0.66
        drop_x = 0.68 if preview_left else 0.32
        near_pickup = abs(cursor[0] - pickup_x) < 0.17 and abs(cursor[1] - 0.50) < 0.22
        near_drop = abs(cursor[0] - drop_x) < 0.18 and abs(cursor[1] - 0.50) < 0.22
        is_drag = step.kind in ("left_drag", "right_drag")
        is_hold = step.kind == "rhythm_hold"
        if stable >= off:
            self._armed = True
            if self._pressed:
                if self._down_cursor and ((cursor[0] - self._down_cursor[0])**2 +
                                          (cursor[1] - self._down_cursor[1])**2)**0.5 > 0.12:
                    self._moved = True
                duration = now - (self._down_at or now)
                self._pressed = False
                self._detected = "Released"
                if is_drag:
                    self._success = duration >= self._hold_threshold(step.hand) and self._moved and near_drop
                elif is_hold:
                    self._success = duration >= 0.35
                elif duration < self._hold_threshold(step.hand) and not self._moved:
                    self._short_durations[step.hand].append(duration)
                    self._tap_times.append(now)
                    if step.kind in ("click", "right_click"):
                        self._success = True
                    elif step.kind == "double":
                        self._success = (len(self._tap_times) >= 2 and
                                         self._tap_times[-1] - self._tap_times[-2] <= self.double_click_seconds)
                    elif step.kind == "rhythm_taps":
                        self._success = len(self._tap_times) >= 3
                if self._success:
                    self._message = "Practice succeeded. Press Next"
                elif step.kind == "double" and len(self._tap_times) == 1:
                    self._message = "First click detected. Pinch index again quickly"
                elif step.kind == "rhythm_taps" and self._tap_times:
                    self._message = f"{len(self._tap_times)}/3 taps detected. Keep tapping"
                else:
                    self._message = "Try again: use the target and release clearly"
            else:
                self._detected = "Open / ready"
            return
        if not self._pressed and self._armed and stable <= on:
            if other <= other_on:
                self._message = "Both pinches detected. Separate the other finger and retry"
                return
            if (not is_drag and not is_hold and step.kind != "rhythm_taps" and not near_pickup) or (is_drag and not near_pickup):
                self._message = "Aim at the pickup target before pinching"
                return
            self._pressed = True
            self._armed = False
            self._down_at = now
            self._down_cursor = cursor
            self._moved = False
            self._detected = "Middle pinch" if kind == "middle" else "Index pinch"
            self._message = "Hold and move" if is_drag else "Release to tap" if not is_hold else "Keep holding"
        elif self._pressed:
            if self._down_cursor and ((cursor[0] - self._down_cursor[0])**2 +
                                      (cursor[1] - self._down_cursor[1])**2)**0.5 > 0.12:
                self._moved = True
            if is_drag and now - (self._down_at or now) >= self._hold_threshold(step.hand):
                self._detected = "Dragging (virtual)"
            elif is_hold and now - (self._down_at or now) >= 0.35:
                self._detected = "Holding (virtual)"
            else:
                self._detected = "Pinch held"
