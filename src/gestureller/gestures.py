# MODULE: Hand geometry and gesture state machines; this file never sends OS input.
# Read update() for gesture priority, and engine.py for executing accepted events.
from __future__ import annotations

import math
import statistics
import time
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Sequence


@dataclass(frozen=True, slots=True)
class Point3D:
    # MediaPipe camera coordinates; x/y are image ratios and z is relative depth.
    x: float
    y: float
    z: float = 0.0


def distance(a: Point3D, b: Point3D) -> float:
    # Euclidean separation used for hand scale and normalized fingertip gaps.
    return math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)


class PinchCursorAnchor:
    # Cursor stabilization only: closing a finger must not create a click itself.
    """Remove fingertip flexion from click aim; never recognize or emit input.

    Distances use wrist-to-middle-MCP units, just like pinch recognition.
    The index knuckle remains a translation reference, so practice still
    rejects actual hand movement and confirmed drags can move intentionally.
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.previous = None
        self.anchor = None
        self.reference = None
        self.kind = None
        self.since = None
        self.minimum = None
        self.last = None
        self.blocked = set()

    def finish(self):
        self.anchor = self.reference = self.kind = self.since = self.minimum = None

    def update(self, tip: Point3D, reference: Point3D, distances: tuple[float, float],
               releases: tuple[float, float], now: float, *, phase=None, kind=None,
               eligible=(True, True), completed=False) -> tuple[Point3D, bool]:
        previous = self.previous
        self.previous = (tip, reference, distances)
        for finger in tuple(self.blocked):
            if distances[finger] >= releases[finger] + 0.35:
                self.blocked.remove(finger)
        selected = 0 if kind == "index" else 1 if kind == "middle" else None
        if self.anchor is not None and selected is not None and selected != self.kind:
            self.finish()
        if self.anchor is not None and phase is None and not completed:
            value = distances[self.kind]
            self.minimum = min(self.minimum, value)
            # An abandoned approach cannot freeze pointing indefinitely.
            if (value > self.minimum + 0.10 or now - self.since > 0.60
                    or not eligible[self.kind]):
                self.blocked.add(self.kind)
                self.finish()
        if self.anchor is None and not completed:
            if selected is None and previous is not None:
                candidates = [finger for finger in (0, 1)
                              if eligible[finger] and finger not in self.blocked
                              and distances[finger] < previous[2][finger] - 0.04
                              and distances[finger] <= max(releases[finger] + 0.35,
                                                          previous[2][finger] * 0.85)]
                if candidates:
                    selected = min(candidates, key=lambda finger: distances[finger])
            if selected is not None and eligible[selected]:
                self.kind = selected
                self.anchor, self.reference = previous[:2] if previous else (tip, reference)
                self.since = now
                self.minimum = distances[selected]
        if self.anchor is None:
            self.last = tip
            return tip, False
        point = Point3D(self.anchor.x + (reference.x - self.reference.x),
                        self.anchor.y + (reference.y - self.reference.y),
                        self.anchor.z + (reference.z - self.reference.z))
        if completed and self.last is not None:
            point = self.last
        self.last = point
        locked = phase != "drag"
        if completed:
            self.finish()
        return point, locked


def joint_angle(a: Point3D, vertex: Point3D, c: Point3D) -> float:
    """Return the 3D angle at ``vertex`` in degrees."""
    first = (a.x - vertex.x, a.y - vertex.y, a.z - vertex.z)
    second = (c.x - vertex.x, c.y - vertex.y, c.z - vertex.z)
    first_length = math.sqrt(sum(value * value for value in first))
    second_length = math.sqrt(sum(value * value for value in second))
    if first_length <= 1e-9 or second_length <= 1e-9:
        return 0.0
    cosine = sum(left * right for left, right in zip(first, second)) / (first_length * second_length)
    return math.degrees(math.acos(max(-1.0, min(1.0, cosine))))


def finger_is_extended(points: Sequence[Point3D], mcp: int, pip: int, tip: int) -> bool:
    """Classify extension using joint geometry instead of screen orientation."""
    return joint_angle(points[mcp], points[pip], points[tip]) >= 145.0 and distance(
        points[tip], points[0]
    ) > distance(points[pip], points[0])


def normalize_landmarks(points: Sequence[Point3D], epsilon: float = 1e-6) -> tuple[list[Point3D], float]:
    # ALGORITHM: Subtract wrist position, then divide by wrist-to-middle-MCP size.
    # Geometry becomes less sensitive to distance. Keep raw points for swipes:
    # wrist-relative coordinates deliberately remove whole-hand translation.
    if len(points) != 21:
        raise ValueError("MediaPipe Hands must provide exactly 21 landmarks")
    wrist = points[0]
    scale = max(distance(wrist, points[9]), epsilon)
    normalized = [
        Point3D((point.x - wrist.x) / scale, (point.y - wrist.y) / scale, (point.z - wrist.z) / scale)
        for point in points
    ]
    return normalized, scale


class EMAFilter:
    # ALGORITHM: Smooth each cursor axis using current and previous positions.
    # Smaller alpha reduces jitter but makes movement respond more slowly.
    def __init__(self, alpha: float) -> None:
        if not 0.0 < alpha <= 1.0:
            raise ValueError("alpha must satisfy 0 < alpha <= 1")
        self.alpha = alpha
        self._value: tuple[float, float] | None = None

    def update(self, x: float, y: float) -> tuple[float, float]:
        if self._value is None:
            self._value = (x, y)
        else:
            old_x, old_y = self._value
            self._value = (
                self.alpha * x + (1.0 - self.alpha) * old_x,
                self.alpha * y + (1.0 - self.alpha) * old_y,
            )
        return self._value

    def reset(self) -> None:
        self._value = None


def map_camera_to_screen(
    u: float,
    v: float,
    width: int,
    height: int,
    *,
    mirror: bool = True,
    margin: float = 0.10,
    sensitivity: float = 1.0,
) -> tuple[int, int]:
    # ALGORITHM: Camera ratios -> interaction area -> sensitivity -> mirror ->
    # screen pixels. Dashboard preview dimensions do not determine this range.
    if width <= 0 or height <= 0:
        raise ValueError("screen dimensions must be positive")
    if not 0.0 <= margin < 0.45:
        raise ValueError("margin must be between 0 and 0.45")
    span = 1.0 - (2.0 * margin)
    mapped_u = (u - margin) / span
    mapped_v = (v - margin) / span
    mapped_u = 0.5 + (mapped_u - 0.5) * sensitivity
    mapped_v = 0.5 + (mapped_v - 0.5) * sensitivity
    if mirror:
        mapped_u = 1.0 - mapped_u
    mapped_u = min(1.0, max(0.0, mapped_u))
    mapped_v = min(1.0, max(0.0, mapped_v))
    return round((width - 1) * mapped_u), round((height - 1) * mapped_v)


class PinchHysteresis:
    # ALGORITHM: Close below "on", release above "off", retain state between.
    # This stabilizes contact; the recognizer decides click versus drag timing.
    def __init__(self, on_threshold: float, off_threshold: float) -> None:
        if not 0.0 < on_threshold < off_threshold:
            raise ValueError("pinch thresholds must satisfy 0 < on < off")
        self.on_threshold = on_threshold
        self.off_threshold = off_threshold
        self.active = False

    def update(self, normalized_distance: float) -> tuple[bool, bool, bool]:
        previous = self.active
        if not self.active and normalized_distance < self.on_threshold:
            self.active = True
        elif self.active and normalized_distance > self.off_threshold:
            self.active = False
        return self.active, (not previous and self.active), (previous and not self.active)

    def reset(self) -> None:
        self.active = False


class GestureEvent(str, Enum):
    # EXTEND: Declare the event for a new gesture here. For profile-mappable
    # events, its string must match config.GESTURES, schema and UI label keys.
    # Emitting an event does not itself inject mouse/keyboard input.
    PAUSE = "pause"
    RESUME = "resume"
    PINCH = "pinch"
    DRAG_START = "drag_start"
    DRAG_END = "drag_end"
    RIGHT_DRAG_START = "right_drag_start"
    RIGHT_DRAG_END = "right_drag_end"
    WRITE_START = "write_start"
    WRITE_END = "write_end"
    WRITE_INSERT = "write_insert"
    WRITE_NEXT = "write_next"
    WRITE_SPACE = "write_space"
    WRITE_ENTER = "write_enter"
    WRITE_BACKSPACE = "write_backspace"
    BACKSPACE = "backspace"
    WRITE_CLEAR = "write_clear"
    MIDDLE_PINCH = "middle_pinch"
    TWO_FINGER_UP = "two_finger_up"
    TWO_FINGER_DOWN = "two_finger_down"
    THUMB_UP = "thumb_up"
    THUMB_LEFT = "thumb_left"
    THUMB_RIGHT = "thumb_right"


@dataclass(slots=True)
class RecognitionResult:
    # One frame's events, feedback and cursor information sent to TrackingEngine.
    events: list[GestureEvent]
    label: str
    index_tip: Point3D
    pinch_distance: float
    writing: bool = False
    control_suspended: bool = False
    hold_progress: float | None = None
    backspace_progress: float | None = None
    cursor_locked: bool = False
    cursor_tip: Point3D | None = None
    cursor_approach: bool = False
    neutral_pointer: bool = False


class GestureRecognizer:
    # Each visible hand has its own instance, timers, contacts and release latches.
    """Small deterministic state machine built on normalized MediaPipe landmarks."""

    DRAG_HOLD_SECONDS = 0.35

    def __init__(self, pinch_on: float, pinch_off: float,
                 writing_on: float = 0.16, writing_off: float = 0.24,
                 mirror_camera: bool = True, click_on: float = 0.18,
                 click_off: float = 0.28) -> None:
        self.mirror_camera = mirror_camera
        self.index_pinch = PinchHysteresis(pinch_on, pinch_off)
        self.click_contact = PinchHysteresis(click_on, click_off)
        self.middle_pinch = PinchHysteresis(pinch_on, pinch_off)
        self.middle_click_contact = PinchHysteresis(click_on, click_off)
        self.pinky_pinch = PinchHysteresis(pinch_on, pinch_off)
        self.writing_pinch = PinchHysteresis(writing_on, writing_off)
        self.middle_control = PinchHysteresis(writing_on, writing_off)
        self.ring_control = PinchHysteresis(writing_on, writing_off)
        self._control_pose: str | None = None
        self._control_since: float | None = None
        self._control_latched = False
        self._pen_contact_since: float | None = None
        self.fist_active = False
        self._last_scroll_y: float | None = None
        self._scroll_armed = False
        self._suppress_clicks_until = 0.0
        self.writing_mode = False
        self._toggle_started_at: float | None = None
        self._toggle_latched = False
        self._pen_ready = True
        self._click_ready = True
        self._click_latched = False
        self.drag_enabled = True
        self.right_drag_enabled = True
        self.drag_hold_seconds = self.DRAG_HOLD_SECONDS
        self._mouse_phase: str | None = None
        self._mouse_kind: str | None = None
        self._mouse_since: float | None = None
        self._index_distances: deque[float] = deque(maxlen=3)
        self._middle_distances: deque[float] = deque(maxlen=3)
        self._writing = False
        self.paused = False
        self._pause_since: float | None = None
        self._pause_latched = False
        self._pause_ready = True
        self._backspace_since: float | None = None
        self._backspace_latched = False
        self._backspace_ready = True
        self._tap_baseline: tuple[float, float, float] | None = None
        self._tap_latched = False
        self._tap_release_since: float | None = None
        self._tap_push_since: float | None = None
        self._tap_history: deque[tuple[float, float, float]] = deque(maxlen=96)
        self._thumb_pose: str | None = None
        self._thumb_since: float | None = None
        self._thumb_latched = False
        self._thumb_ready = True

        self.cursor_anchor = PinchCursorAnchor()

    def set_paused(self, paused: bool) -> None:
        self.writing_mode = False
        self.reset()
        self.paused = paused

    def update(self, landmarks: Sequence[Point3D], now: float | None = None) -> RecognitionResult:
        # FLOW: Extract features first, then evaluate reserved commands before
        # ordinary clicks/scrolls. The first matching reserved branch returns.
        # EXTEND: NEW GESTURE - add a pose/motion rule in the appropriate mode
        # below. Use normalized distances, a hold/release latch when needed,
        # and GestureEvent output; never call InputInjector from this module.
        normalized, scale = normalize_landmarks(landmarks)
        current_time = time.monotonic() if now is None else now
        extended = [
            finger_is_extended(normalized, mcp, pip, tip)
            for mcp, pip, tip in ((5, 6, 8), (9, 10, 12), (13, 14, 16), (17, 18, 20))
        ]
        two_fingers = extended[0] and extended[1] and not extended[2] and not extended[3]
        is_fist = not any(extended)
        if two_fingers:
            self._suppress_clicks_until = current_time + 0.30

        pinch_distance = distance(landmarks[4], landmarks[8]) / scale
        middle_distance = distance(landmarks[4], landmarks[12]) / scale
        self._index_distances.append(pinch_distance)
        self._middle_distances.append(middle_distance)
        stable_index_distance = statistics.median(self._index_distances)
        index_active, _, _ = self.index_pinch.update(stable_index_distance)
        self.click_contact.update(stable_index_distance)
        stable_middle_distance = statistics.median(self._middle_distances)
        middle_active, _, _ = self.middle_pinch.update(stable_middle_distance)
        middle_click_contact, _, _ = self.middle_click_contact.update(stable_middle_distance)
        pinky_active, _, _ = self.pinky_pinch.update(distance(landmarks[4], landmarks[20]) / scale)
        pen_contact, _, _ = self.writing_pinch.update(pinch_distance)
        middle_contact, _, _ = self.middle_control.update(middle_distance)
        ring_distance = distance(landmarks[4], landmarks[16]) / scale
        ring_contact, _, _ = self.ring_control.update(ring_distance)

        # PRIORITY 1: Pause/resume must remain recognizable while tracking is
        # paused. New commands must not bypass the paused-state return below.
        events: list[GestureEvent] = []
        thumb_clearance = max(0.65, self.index_pinch.off_threshold,
                              self.middle_pinch.off_threshold, self.pinky_pinch.off_threshold,
                              self.writing_pinch.off_threshold, self.middle_control.off_threshold,
                              self.ring_control.off_threshold)
        thumb_separated = all(distance(normalized[4], normalized[tip]) > thumb_clearance
                              for tip in (8, 12, 16, 20))
        pause_pose = extended == [True, False, False, True] and thumb_separated
        if pause_pose:
            self._cancel_mouse_gesture(events)
            self._control_pose = None
            self._control_since = None
            self._control_latched = False
            self._thumb_pose = None
            self._thumb_since = None
            self._thumb_latched = False
            self._thumb_ready = True
            if self._writing:
                events.append(GestureEvent.WRITE_END)
            self._writing = False
            self._pen_ready = False
            self._pen_contact_since = None
            self._toggle_started_at = None
            self._scroll_armed = False
            self._last_scroll_y = None
            self._reset_tap()
            self._reset_backspace(require_release=True)
            self._click_ready = False
            self._suppress_clicks_until = current_time + 0.30
            if self._pause_ready and not self._pause_latched:
                if self._pause_since is None:
                    self._pause_since = current_time
                if current_time - self._pause_since >= 1.0:
                    since = self._pause_since
                    self.set_paused(not self.paused)
                    self._pause_since = since
                    self._pause_latched = True
                    events.append(GestureEvent.PAUSE if self.paused else GestureEvent.RESUME)
            action = "resume" if self.paused else "pause"
            progress = (min(1.0, max(0.0, current_time-self._pause_since))
                        if self._pause_ready and not self._pause_latched and self._pause_since is not None else None)
            label = ("Release index + little pose before repeating" if progress is None else
                     f"Hold index + little to {action}: {round(progress*100)}%")
            return RecognitionResult(events, label, landmarks[8], pinch_distance,
                                     control_suspended=True, hold_progress=progress)
        self._pause_since = None
        self._pause_latched = False
        self._pause_ready = True
        open_palm = all(extended) and thumb_separated
        # SAFETY: Keep this gate above every command that can control an app.
        if self.paused:
            self._cancel_mouse_gesture(events)
            self._reset_backspace(require_release=True)
            return RecognitionResult([], "Paused: hold index + little, fold middle + ring for 1s to resume",
                                     landmarks[8], pinch_distance,
                                     control_suspended=True)

        # A finger gun needs a horizontal index AND a straight upward thumb.
        # Reserve both horizontal directions so rotating a held gun right/left
        # cannot release its one-shot latch. An upright index is still a tap.
        # PRIORITY 2: Finger-gun Backspace reserves its pose while confirming.
        index_dx = normalized[8].x-normalized[5].x
        index_dy = normalized[8].y-normalized[5].y
        index_dz = normalized[8].z-normalized[5].z
        thumb_dx = normalized[4].x-normalized[2].x
        thumb_dy = normalized[4].y-normalized[2].y
        gun_family = (extended == [True, False, False, False] and thumb_separated
                      and joint_angle(normalized[2], normalized[3], normalized[4]) >= 150
                      and -thumb_dy >= 0.55 and -thumb_dy >= 1.5*abs(thumb_dx)
                      and abs(index_dx) >= 0.55 and abs(index_dx) >= abs(index_dy)
                      and abs(index_dx) >= abs(index_dz))
        if gun_family:
            self._cancel_mouse_gesture(events)
            if self._writing:
                events.append(GestureEvent.WRITE_END)
            self._writing = False
            self._pen_ready = False
            self._pen_contact_since = None
            self._control_pose = None
            self._control_since = None
            self._control_latched = False
            self._thumb_pose = None
            self._thumb_since = None
            self._thumb_latched = False
            self._toggle_started_at = None
            self._scroll_armed = False
            self._last_scroll_y = None
            self._reset_tap()
            self._click_ready = False
            self._suppress_clicks_until = current_time+0.30
            displayed_dx = -index_dx if self.mirror_camera else index_dx
            gun_left = (displayed_dx <= -0.55 and -displayed_dx >= 2.0*abs(index_dy)
                        and -displayed_dx >= 1.5*abs(index_dz))
            if not gun_left:
                self._backspace_since = None
            elif self._backspace_ready and not self._backspace_latched:
                if self._backspace_since is None:
                    self._backspace_since = current_time
                if current_time-self._backspace_since >= 0.6:
                    events.append(GestureEvent.WRITE_BACKSPACE if self.writing_mode else GestureEvent.BACKSPACE)
                    self._backspace_latched = True
            progress = (min(1.0, max(0.0, (current_time-self._backspace_since)/0.6))
                        if gun_left and self._backspace_ready and not self._backspace_latched
                        and self._backspace_since is not None else None)
            label = ("Backspace: release the finger gun before repeating" if self._backspace_latched or not self._backspace_ready
                     else "Backspace: point index LEFT and thumb UP"
                     if not gun_left else f"Hold finger gun LEFT for Backspace: {round(progress*100)}%")
            return RecognitionResult(events, label, landmarks[8], pinch_distance,
                                     control_suspended=True, backspace_progress=progress)
        self._reset_backspace()
        if open_palm:
            self._update_mouse_gesture(False, False, pinch_distance, middle_distance,
                                       current_time, events, current_time < self._suppress_clicks_until)
            cursor_locked = self._mouse_cursor_locked(events)
            cursor_tip, approach_locked = self._stabilize_cursor(
                landmarks, pinch_distance, middle_distance, current_time, events, False)
            self._control_pose = None
            self._control_since = None
            self._control_latched = False
            self._thumb_pose = None
            self._thumb_since = None
            self._thumb_latched = False
            self._thumb_ready = True
            if self._writing:
                events.append(GestureEvent.WRITE_END)
            self._writing = False
            self._pen_ready = True
            self._pen_contact_since = None
            self._toggle_started_at = None
            self._scroll_armed = False
            self._last_scroll_y = None
            self._reset_tap()
            self._click_ready = True
            self._click_latched = False
            if self.writing_mode:
                return RecognitionResult(events, "Writing: pen lifted", landmarks[8], pinch_distance, control_suspended=True)
            return RecognitionResult(events, "Move cursor", landmarks[8], pinch_distance,
                                     cursor_locked=cursor_locked or approach_locked, cursor_tip=cursor_tip,
                                     cursor_approach=approach_locked and not cursor_locked)
        clicks_suppressed = current_time < self._suppress_clicks_until
        if not pinky_active:
            self._toggle_latched = False

        # Deliberate thumbs-up/side poses require four folded fingers, a straight
        # thumb and separation from every fingertip. An ordinary fist stays reset.
        thumb_pose = None
        thumb_dx = normalized[4].x-normalized[2].x
        thumb_dy = normalized[4].y-normalized[2].y
        thumb_out = (is_fist and joint_angle(normalized[2], normalized[3], normalized[4]) >= 150
                and math.hypot(thumb_dx, thumb_dy) >= 0.55
                and all(distance(normalized[4], normalized[tip]) >= 0.60 for tip in (8, 12, 16, 20)))
        if thumb_out:
            self._cancel_mouse_gesture(events)
            if -thumb_dy >= 1.5*abs(thumb_dx):
                thumb_pose = "up"
            elif abs(thumb_dx) >= 1.5*abs(thumb_dy):
                displayed_dx = -thumb_dx if self.mirror_camera else thumb_dx
                thumb_pose = "left" if displayed_dx < 0 else "right"
        if thumb_out:
            self._control_pose = None
            self._control_since = None
            self._control_latched = False
            if self._writing:
                events.append(GestureEvent.WRITE_END)
            self._writing = False
            self._pen_ready = False
            self._pen_contact_since = None
            self._scroll_armed = False
            self._last_scroll_y = None
            self._reset_tap()
            self._click_ready = False
            self._suppress_clicks_until = current_time+0.30
            if self._thumb_pose != thumb_pose:
                self._thumb_pose = thumb_pose
                self._thumb_since = current_time
            # Changing direction while held cannot fire another command.
            if thumb_pose and self._thumb_ready and not self._thumb_latched and self._thumb_since is not None and current_time-self._thumb_since >= 0.6:
                if self.writing_mode:
                    if thumb_pose == "up":
                        events.append(GestureEvent.WRITE_ENTER)
                else:
                    events.append({"up": GestureEvent.THUMB_UP, "left": GestureEvent.THUMB_LEFT,
                                   "right": GestureEvent.THUMB_RIGHT}[thumb_pose])
                self._thumb_latched = True
            label = ("Writing: thumb up for Enter; browser navigation is off" if self.writing_mode else
                     f"Thumb {thumb_pose}: {'release before next command' if self._thumb_latched else 'hold 0.6s'}")
            if thumb_pose is None:
                label = "Straighten thumb up/left/right, or relax to release"
            return RecognitionResult(events, label, landmarks[8], pinch_distance, control_suspended=True)
        self._thumb_pose = None
        self._thumb_since = None
        self._thumb_latched = False
        self._thumb_ready = True

        # A fist naturally brings fingertips together. Reject it BEFORE any
        # pinch/mode logic, regardless of which fingertip touches the thumb.
        if is_fist:
            self._cancel_mouse_gesture(events)
            self._reset_tap()
            if self._writing:
                events.append(GestureEvent.WRITE_END)
            self._writing = False
            self._pen_contact_since = None
            self._control_pose = None
            self._control_since = None
            self._pen_ready = False
            self._click_ready = False
            self._toggle_started_at = None
            self._last_scroll_y = None
            self._scroll_armed = not self.writing_mode
            self._suppress_clicks_until = current_time + 0.30
            self.fist_active = True
            label = "Writing mode: fist / pen lifted" if self.writing_mode else "Scroll reset: two fingers, then swipe up"
            return RecognitionResult(events, label, landmarks[8], pinch_distance)
        self.fist_active = False
        if not index_active and not middle_click_contact:
            self._click_ready = True
            self._click_latched = False


        # MODE SWITCH: Thumb/pinky hold changes writing mode once per release.
        toggle_pose = (pinky_active and pinch_distance > self.index_pinch.off_threshold
                       and middle_distance > self.middle_pinch.off_threshold
                       and all(extended[:3]))
        if toggle_pose:
            self._cancel_mouse_gesture(events)
            self._reset_tap()
            if self._writing:
                events.append(GestureEvent.WRITE_END)
                self._writing = False
            self._scroll_armed = False
            self._last_scroll_y = None
            self._suppress_clicks_until = current_time + 0.30
            self._pen_ready = False
            self._pen_contact_since = None
            if self._toggle_started_at is None:
                self._toggle_started_at = current_time
            if not self._toggle_latched and current_time - self._toggle_started_at >= 1.0:
                self.writing_mode = not self.writing_mode
                self._toggle_latched = True
            mode = "Writing" if self.writing_mode else "Normal"
            label = f"{mode} mode" if self._toggle_latched else "Hold thumb + pinky to switch mode"
            return RecognitionResult(events, label, landmarks[8], pinch_distance)
        self._toggle_started_at = None

        if self.writing_mode:
            self._cancel_mouse_gesture(events)
            self._reset_tap()
            self._scroll_armed = False
            self._last_scroll_y = None
            # EXTEND: NEW WRITING GESTURE - reserve it in this mode-only block,
            # emit a WRITE_* event, then update BOTH engine hand-event paths,
            # ui._overlay_action and writing_overlay controls/hints as needed.
            control = None
            if not pen_contact and middle_contact and (not ring_contact or middle_distance <= ring_distance):
                control = "insert"
            elif not pen_contact and ring_contact:
                control = "space"
            elif two_fingers and not pen_contact and not middle_contact and not ring_contact:
                control = "clear"
            if control is None:
                self._control_pose = None
                self._control_since = None
                self._control_latched = False
            else:
                if self._writing:
                    events.append(GestureEvent.WRITE_END)
                self._writing = False
                self._pen_ready = False
                self._pen_contact_since = None
                if control != self._control_pose:
                    self._control_pose = control
                    self._control_since = current_time
                hold_seconds = 1.0 if control == "clear" else 0.35
                if (not self._control_latched and self._control_since is not None
                        and current_time - self._control_since >= hold_seconds):
                    events.append({"insert": GestureEvent.WRITE_INSERT, "space": GestureEvent.WRITE_SPACE,
                                   "clear": GestureEvent.WRITE_CLEAR}[control])
                    self._control_latched = True
                return RecognitionResult(events, f"Writing command: {control}", landmarks[8], pinch_distance)
            if not pen_contact:
                self._pen_ready = True
            candidate = pen_contact and self._pen_ready and not pinky_active and (extended[2] or extended[3])
            if candidate and self._pen_contact_since is None:
                self._pen_contact_since = current_time
            elif not candidate:
                self._pen_contact_since = None
            pen_down = (candidate and self._pen_contact_since is not None
                        and current_time - self._pen_contact_since >= 0.08)
            if pen_down and not self._writing:
                events.append(GestureEvent.WRITE_START)
            elif self._writing and not pen_down:
                events.append(GestureEvent.WRITE_END)
            self._writing = pen_down
            label = "Writing: pen down" if pen_down else "Writing mode: pinch index to write"
            return RecognitionResult(events, label, landmarks[8], pinch_distance, pen_down)


        # EXTEND: DESKTOP GESTURE HOOK - add normal-mode rules here, after the
        # writing-mode return and before ordinary taps/clicks. Check that higher
        # priority open-palm/thumb/fist rules do not already consume the pose.
        # A reserved pose needs a carefully ordered branch above those broader
        # rules, but must remain behind pause/paused-state safety handling.
        # NORMAL MODE: Upright index push uses relative depth or palm growth;
        # a pull-back is required before another tap can trigger scrolling.
        pointing = (extended[0] and not any(extended[1:]) and not index_active and not middle_active
                    and normalized[8].y < normalized[5].y - 0.10)
        if pointing:
            self._update_mouse_gesture(False, False, pinch_distance, middle_distance,
                                       current_time, events, clicks_suppressed)
            cursor_locked = self._mouse_cursor_locked(events)
            cursor_tip, approach_locked = self._stabilize_cursor(
                landmarks, pinch_distance, middle_distance, current_time, events, False)
            self._scroll_armed = False
            self._last_scroll_y = None
            self._suppress_clicks_until = current_time + 0.30
            depth = normalized[8].z
            if not self._tap_latched:
                self._tap_history.append((scale, depth, current_time))
                while len(self._tap_history) > 1 and current_time-self._tap_history[0][2] > 0.75:
                    self._tap_history.popleft()
                self._tap_baseline = self._tap_history[0]
            base_scale, base_depth, since = self._tap_baseline
            age = current_time-since
            if self._tap_latched:
                returned = scale <= base_scale*1.06 and depth >= base_depth-0.08
                if returned:
                    if self._tap_release_since is None:
                        self._tap_release_since = current_time
                    if current_time-self._tap_release_since >= 0.12:
                        self._tap_latched = False
                        self._tap_release_since = None
                        self._tap_baseline = (scale, depth, current_time)
                        self._tap_history.clear()
                        self._tap_history.append(self._tap_baseline)
                else:
                    self._tap_release_since = None
            elif age >= 0.12:
                forward = depth <= base_depth-0.22 or scale >= base_scale*1.16
                if forward:
                    if self._tap_push_since is None:
                        self._tap_push_since = current_time
                    if current_time-self._tap_push_since >= 0.06:
                        # Logical up/down keys remain stable in saved profiles.
                        events.append(GestureEvent.TWO_FINGER_UP)
                        self._tap_latched = True
                        self._tap_push_since = None
                else:
                    self._tap_push_since = None
            label = "Forward tap: pull back to reset" if self._tap_latched else "Point up, then tap toward camera"
            return RecognitionResult(events, label, landmarks[8], pinch_distance,
                                     control_suspended=self._tap_latched or self._tap_push_since is not None,
                                     neutral_pointer=not events and not self._tap_latched and self._tap_push_since is None,
                                     cursor_locked=cursor_locked or approach_locked, cursor_tip=cursor_tip,
                                     cursor_approach=approach_locked and not cursor_locked)
        self._reset_tap()


        if two_fingers:
            self._cancel_mouse_gesture(events)
        else:
            self._update_mouse_gesture(index_active, middle_click_contact, pinch_distance,
                                       middle_distance, current_time, events, clicks_suppressed)
        cursor_locked = self._mouse_cursor_locked(events)
        cursor_tip, approach_locked = self._stabilize_cursor(
            landmarks, pinch_distance, middle_distance, current_time, events,
            not two_fingers and not clicks_suppressed and self._click_ready)

        self.fist_active = is_fist

        average_y = (landmarks[8].y + landmarks[12].y) / 2.0
        if is_fist:
            self._suppress_clicks_until = current_time + 0.30
            self._scroll_armed = True
            self._last_scroll_y = None
        elif two_fingers and self._scroll_armed:
            if self._last_scroll_y is None:

                self._last_scroll_y = average_y
            else:
                delta = average_y - self._last_scroll_y
                if abs(delta) >= 0.035:
                    if delta < 0:
                        events.append(GestureEvent.TWO_FINGER_DOWN)
                    self._scroll_armed = False
                    self._last_scroll_y = None
        else:
            self._scroll_armed = False
            self._last_scroll_y = None

        if two_fingers:
            label = "Scroll ready: move up" if self._scroll_armed else "Make a fist to reset scroll up"
        elif self.fist_active:
            label = "Scroll reset: extend two fingers"
        elif self._mouse_phase == "drag":
            label = ("Right dragging: release middle pinch to drop" if self._mouse_kind == "middle"
                     else "Dragging: release index pinch to drop")
        elif self._mouse_phase == "pending":
            label = ("Release for right click; keep holding to right drag" if self._mouse_kind == "middle"
                     else "Release for click; keep holding to drag")
        elif middle_active:
            label = "Middle pinch / right click"
        else:
            label = "Move cursor"
        return RecognitionResult(events, label, landmarks[8], pinch_distance,
                                 neutral_pointer=not (events or is_fist or two_fingers or self._mouse_phase
                                                      or index_active or middle_active),
                                 cursor_locked=cursor_locked or approach_locked, cursor_tip=cursor_tip,
                                 cursor_approach=approach_locked and not cursor_locked)

    def _stabilize_cursor(self, landmarks, index_distance, middle_distance, now, events, eligible):
        # Supply a compensated cursor point separately from raw handwriting data.
        completed = any(event in events for event in (
            GestureEvent.PINCH, GestureEvent.MIDDLE_PINCH,
            GestureEvent.DRAG_END, GestureEvent.RIGHT_DRAG_END))
        return self.cursor_anchor.update(
            landmarks[8], landmarks[5], (index_distance, middle_distance),
            (self.index_pinch.off_threshold, self.middle_click_contact.off_threshold), now,
            phase=self._mouse_phase, kind=self._mouse_kind,
            eligible=(self.drag_enabled and (eligible or self._mouse_kind == "index"),
                      self.right_drag_enabled and (eligible or self._mouse_kind == "middle")),
            completed=completed)

    def _cancel_mouse_gesture(self, events: list[GestureEvent]) -> None:
        # Reserved gestures cancel pending clicks and release a confirmed drag.
        self.cursor_anchor.reset()
        if self._mouse_phase == "drag":
            events.append(GestureEvent.RIGHT_DRAG_END if self._mouse_kind == "middle" else GestureEvent.DRAG_END)
        self._mouse_phase = None
        self._mouse_kind = None
        self._mouse_since = None

    def _mouse_cursor_locked(self, events: list[GestureEvent]) -> bool:
        pending = self._mouse_phase == "pending" and (
            (self._mouse_kind == "index" and self.drag_enabled)
            or (self._mouse_kind == "middle" and self.right_drag_enabled))
        return (pending or (self.drag_enabled and GestureEvent.PINCH in events)
                or (self.right_drag_enabled and GestureEvent.MIDDLE_PINCH in events)
                or GestureEvent.DRAG_START in events or GestureEvent.RIGHT_DRAG_START in events)

    def _update_mouse_gesture(self, index_active: bool, middle_active: bool,
                              index_distance: float, middle_distance: float, now: float,
                              events: list[GestureEvent], suppressed: bool) -> None:
        # CLICK/DRAG STATES: No contact -> pending -> short release click, or
        # pending -> deliberate held drag -> release/drop. Keep release-to-rearm.
        if self._mouse_phase is not None:
            active = index_active if self._mouse_kind == "index" else middle_active
            other_active = middle_active if self._mouse_kind == "index" else index_active
            drag_enabled = self.drag_enabled if self._mouse_kind == "index" else self.right_drag_enabled
            if not active:
                if self._mouse_phase == "drag":
                    events.append(GestureEvent.RIGHT_DRAG_END if self._mouse_kind == "middle" else GestureEvent.DRAG_END)
                elif (not other_active and self._mouse_since is not None
                      and (not drag_enabled or now - self._mouse_since < self.drag_hold_seconds)):
                    events.append(GestureEvent.MIDDLE_PINCH if self._mouse_kind == "middle" else GestureEvent.PINCH)
                self._mouse_phase = None
                self._mouse_kind = None
                self._mouse_since = None
            elif (drag_enabled and self._mouse_phase == "pending" and self._mouse_since is not None
                  and now - self._mouse_since >= self.drag_hold_seconds):
                self._mouse_phase = "drag"
                events.append(GestureEvent.RIGHT_DRAG_START if self._mouse_kind == "middle" else GestureEvent.DRAG_START)
            return
        if not self._click_ready or self._click_latched or suppressed:
            return
        if index_active and (not middle_active or index_distance <= middle_distance):
            self._mouse_phase = "pending"
            self._mouse_kind = "index"
            self._mouse_since = now
        elif middle_active:
            if self.right_drag_enabled:
                self._mouse_phase = "pending"
                self._mouse_kind = "middle"
                self._mouse_since = now
            else:
                events.append(GestureEvent.MIDDLE_PINCH)
                self._click_latched = True

    def _reset_tap(self) -> None:
        self._tap_baseline = None
        self._tap_latched = False
        self._tap_release_since = None
        self._tap_push_since = None
        self._tap_history.clear()

    def _reset_backspace(self, *, require_release: bool = False) -> None:
        self._backspace_since = None
        self._backspace_latched = False
        self._backspace_ready = not require_release

    def reset(self) -> None:
        # EXTEND: Reset a new gesture's timers/history/latches here too. Hand
        # loss is not proof of release, so reacquisition must not replay input.
        self.cursor_anchor.reset()
        self._mouse_phase = None
        self._mouse_kind = None
        self._mouse_since = None
        self._index_distances.clear()
        self._middle_distances.clear()
        self._thumb_ready = False
        self._thumb_pose = None
        self._thumb_since = None
        self._thumb_latched = False
        self._pause_since = None
        self._pause_latched = False
        self._pause_ready = False
        self._reset_backspace(require_release=True)
        self._reset_tap()
        self.index_pinch.reset()
        self.click_contact.reset()
        self.middle_pinch.reset()
        self.middle_click_contact.reset()
        self.pinky_pinch.reset()
        self.writing_pinch.reset()
        self.middle_control.reset()
        self.ring_control.reset()
        self._control_pose = None
        self._control_since = None
        self._control_latched = False
        self._pen_contact_since = None
        self.fist_active = False
        self._last_scroll_y = None
        self._scroll_armed = False
        self._suppress_clicks_until = 0.0
        self._toggle_started_at = None
        self._toggle_latched = False
        self._pen_ready = False
        self._click_ready = False
        self._click_latched = False
        self._writing = False
