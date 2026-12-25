# MODULE: Coordinates camera, gesture recognition, profiles and Windows input.
# THREADING: This worker publishes snapshots/commands; ui.py owns Tk widgets.
from __future__ import annotations

import queue
import os
import ctypes
import threading
import time
from dataclasses import dataclass
from typing import Any

from .gestures import EMAFilter, GestureEvent, GestureRecognizer, map_camera_to_screen
from .input_injector import InputInjectionError, InputInjector, VK_LEFT, VK_RIGHT, VK_RETURN, VK_ALT, VK_BACK
from .profiles import ProfileManager
from .rhythm import RhythmController
from .vision import ActiveHandSelector, CameraHandler, DetectedHand, GestureDetector
from .window_monitor import WindowMonitor
from .performance import PerformanceLogger
from .shortcuts import parse_shortcut
from .handwriting import HandwritingBuffer
from .writing_overlay import TOOLBAR_HEIGHT
from .calibration import physical_hand_side, preview_side
from .auto_zoom import AutoZoom


@dataclass(slots=True)
class EngineSnapshot:
    # Latest display state for Tk; the UI must not use it as input authorization.
    frame_bgr: Any | None = None
    status: str = "Idle"
    gesture: str = "No hand"
    fps: float = 0.0
    latency_ms: float = 0.0
    profile: str = ""
    error: str = ""
    writing_mode: bool = False
    pen_down: bool = False
    cursor: tuple[float, float] | None = None
    screen_bounds: tuple[int, int, int, int] = (0, 0, 1920, 1080)
    paused: bool = False
    hold_progress: float | None = None
    backspace_progress: float | None = None
    hands_seen: int = 0
    distance_hint: str = ""


@dataclass(frozen=True, slots=True)
class WritingAction:
    # Tag queued writing commands so old sessions cannot type after Stop/pause.
    action: str
    session: int


class DoubleClickAnchor:
    # Keep nearby rapid clicks at one screen point for Windows double-clicking.


    def __init__(self, window_seconds: float, radius: int = 24) -> None:
        self.window_seconds = window_seconds
        self.radius = radius
        self.last_at: float | None = None
        self.last_point: tuple[int, int] | None = None

    def clear(self) -> None:
        self.last_at = None
        self.last_point = None

    def anchor(self, point: tuple[float, float], now: float) -> tuple[float, float]:
        if (self.last_at is not None and self.last_point is not None
                and now - self.last_at < self.window_seconds - 0.12
                and abs(point[0] - self.last_point[0]) <= self.radius
                and abs(point[1] - self.last_point[1]) <= self.radius):
            return self.last_point
        return point

    def clicked(self, point: tuple[int, int], now: float) -> bool:
        paired = (self.last_at is not None and self.last_point == point
                  and now - self.last_at <= self.window_seconds)
        if paired:
            self.clear()
        else:
            self.last_at = now
            self.last_point = point
        return paired


def windows_double_click_seconds() -> float:
    try:
        return ctypes.windll.user32.GetDoubleClickTime() / 1000.0
    except (AttributeError, OSError):
        return 0.5


def apply_hand_calibration(recognizer: GestureRecognizer, profile, hand: DetectedHand,
                           settings) -> None:
    # Apply the selected physical hand's values; legacy profiles use preview side.
    side = (physical_hand_side(hand) or ("left" if hand.wrist.x >= 0.5 else "right")
            if profile.calibration_by_hand else preview_side(hand, settings.mirror_camera))
    values = profile.calibration.get(side, {})

    if not values and not getattr(recognizer, "_hand_calibration_applied", False):
        return
    recognizer._hand_calibration_applied = bool(values)
    for pinch, contact, kind in ((recognizer.index_pinch, recognizer.click_contact, "index"),
                                  (recognizer.middle_pinch, recognizer.middle_click_contact, "middle")):
        pinch.on_threshold = values.get(f"{kind}_on", settings.pinch_threshold)
        pinch.off_threshold = values.get(f"{kind}_off", settings.pinch_release_threshold)
        contact.on_threshold = values.get(f"{kind}_on", settings.click_contact_threshold)
        contact.off_threshold = values.get(f"{kind}_off", settings.click_contact_release_threshold)
    recognizer.drag_hold_seconds = values.get("hold_seconds", recognizer.DRAG_HOLD_SECONDS)


class TrackingEngine:
    def __init__(self, profiles: ProfileManager) -> None:
        self.profiles = profiles
        self.events: queue.Queue[EngineSnapshot] = queue.Queue(maxsize=2)
        self.commands: queue.Queue[str] = queue.Queue(maxsize=64)
        self.writing_actions: queue.Queue[WritingAction] = queue.Queue(maxsize=16)
        self._stop = threading.Event()
        self._exit_writing = threading.Event()
        self._resume = threading.Event()
        self.paused = False
        self.pause_confirming = False
        self.backspace_confirming = False
        self.writing_active = False
        self.writing_session = 0
        self.ink = HandwritingBuffer()
        self.target_window: tuple[int, int] | None = None
        self._thread: threading.Thread | None = None
        self._active_injector: InputInjector | None = None
        self._last_input_warning_at = 0.0

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        # Start a background capture worker, keeping Tk's event loop responsive.
        if self.running:
            return
        self._stop.clear()
        self._exit_writing.clear()
        self._resume.clear()
        self.paused = False
        self.pause_confirming = False
        self.backspace_confirming = False
        self._invalidate_writing()
        self._thread = threading.Thread(target=self._run, name="gestureller-tracking", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        # Invalidate writing and request cleanup; do not leave mouse buttons held.
        self._stop.set()
        self._exit_writing.set()
        if self._active_injector is not None:
            try:
                self._active_injector.release_all()
            except InputInjectionError:
                pass
        self.pause_confirming = False
        self.backspace_confirming = False
        self._invalidate_writing()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2.0)
        self.ink.clear()
        self.latest()
        while not self.writing_actions.empty():
            try:
                self.writing_actions.get_nowait()
            except queue.Empty:
                break
        while not self.commands.empty():
            try:
                self.commands.get_nowait()
            except queue.Empty:
                break

    def _notify(self, command: str) -> None:
        try:
            self.commands.put_nowait(command)
        except queue.Full:
            try:
                self.commands.get_nowait()
            except queue.Empty:
                pass
            self.commands.put_nowait(command)

    def _try_input(self, action) -> bool:
        # Catch Windows input rejection, report it and attempt safe button release.
        try:
            action()
            return True
        except InputInjectionError as exc:
            if self._active_injector is not None:
                try:
                    self._active_injector.release_all()
                except InputInjectionError:
                    pass
            now = time.monotonic()
            if now - self._last_input_warning_at >= 3.0:
                self._notify(f"Input unavailable: {exc}")
                self._last_input_warning_at = now
            return False

    def latest(self) -> EngineSnapshot | None:
        # Drain old snapshots: the UI needs the latest frame, not a stale backlog.
        value: EngineSnapshot | None = None
        try:
            while True:
                value = self.events.get_nowait()
        except queue.Empty:
            return value

    def clear_writing_trail(self) -> int:
        return self.ink.clear()

    def exit_writing(self) -> None:
        self._exit_writing.set()
        self._invalidate_writing()

    def _discard_writing_actions(self) -> None:
        while True:
            try:
                self.writing_actions.get_nowait()
            except queue.Empty:
                break

    def _invalidate_writing(self) -> None:
        # Advance the session identity and discard commands from the old session.
        self.writing_active = False
        self.writing_session += 1
        self._discard_writing_actions()

    def resume(self) -> None:
        self._resume.set()

    def _publish(self, snapshot: EngineSnapshot) -> None:
        try:
            self.events.put_nowait(snapshot)
        except queue.Full:
            try:
                self.events.get_nowait()
            except queue.Empty:
                pass
            self.events.put_nowait(snapshot)

    def _run(self) -> None:
        # MAIN PIPELINE: capture -> stable hand selection -> current profile ->
        # per-hand calibration -> recognition -> screen mapping -> guarded input
        # -> display snapshot. All camera/model cleanup stays in finally below.
        # EXTEND: Ordinary mapped actions belong in _dispatch, not this loop.
        # A new reserved/mode command must cover pointer AND command-hand paths.
        settings = self.profiles.config.settings
        camera = CameraHandler(settings)
        detector: GestureDetector | None = None
        injector: InputInjector | None = None
        recognizer: GestureRecognizer | None = None
        monitor = WindowMonitor(self.profiles.select_for_application)
        metrics = PerformanceLogger(self.profiles.path.parent / "performance_report.txt") if settings.performance_logging else None
        try:
            monitor.start()
            if metrics:
                metrics.start()
            camera.open_camera()
            last_profile = self.profiles.config.active_profile
            detector_fast_mode = self.profiles.get_active_profile().rhythm_mode
            detector = GestureDetector(settings, fast_mode=detector_fast_mode)
            injector = InputInjector()
            self._active_injector = injector
            width, height = injector.screen_size()
            screen_bounds = (0, 0, width, height)
            smoothing = EMAFilter(settings.cursor_smoothing)
            zoom = AutoZoom() if settings.auto_zoom else None
            click_anchor = DoubleClickAnchor(windows_double_click_seconds())
            command_click_anchor = DoubleClickAnchor(windows_double_click_seconds())
            hand_selector = ActiveHandSelector()
            command_hand_selector = ActiveHandSelector()
            recognizer = GestureRecognizer(settings.pinch_threshold, settings.pinch_release_threshold,
                                           settings.writing_pinch_threshold, settings.writing_pinch_release_threshold,
                                           mirror_camera=settings.mirror_camera,
                                           click_on=settings.click_contact_threshold,
                                           click_off=settings.click_contact_release_threshold)
            command_recognizer = GestureRecognizer(settings.pinch_threshold, settings.pinch_release_threshold,
                                                   settings.writing_pinch_threshold, settings.writing_pinch_release_threshold,
                                                   mirror_camera=settings.mirror_camera,
                                                   click_on=settings.click_contact_threshold,
                                                   click_off=settings.click_contact_release_threshold)
            command_hand_present = False
            drag_owner: str | None = None
            rhythm = RhythmController(mirror=settings.mirror_camera,
                                      pinch_on=settings.rhythm_pinch_threshold,
                                      pinch_off=settings.rhythm_pinch_release_threshold)
            rhythm_was_active = False
            self.ink.clear()
            frames = 0
            fps_started = time.perf_counter()
            fps = 0.0
            last_pointer: tuple[float, float] | None = None
            locked_pointer: tuple[float, float] | None = None
            pointer_offset: tuple[float, float] | None = None
            while not self._stop.is_set():
                # FRAME INPUT: Full camera data is independent of preview size.
                started = time.perf_counter()
                frame = camera.read_frame()
                detection = detector.detect_landmarks(frame)
                visible_hands = (detection.hands if detection.hands is not None else
                                 [DetectedHand(detection.landmarks, detection.handedness)]
                                 if detection.landmarks else [])
                controlling_hand = hand_selector.select(visible_hands)
                command_hand = command_hand_selector.select(
                    [hand for hand in visible_hands if hand is not controlling_hand]
                    if controlling_hand is not None else [])
                if self._stop.is_set():
                    break
                selected, observed_at = monitor.current
                if zoom and (controlling_hand is None or selected != last_profile):
                    zoom.reset()
                profile_lag = 0.0
                if selected != last_profile:
                    self._try_input(injector.release_all)
                    rhythm.reset()
                    drag_owner = None
                    click_anchor.clear()
                    command_click_anchor.clear()
                    locked_pointer = None
                    command_recognizer.reset()
                    profile_lag = (time.perf_counter()-observed_at)*1000
                    last_profile = selected
                    self._notify(f"Profile: {selected}")
                # PROFILE: The foreground monitor chooses mappings independently
                # of camera capture; calibration remains specific to each hand.
                selected_profile = self.profiles.config.profiles.get(last_profile) or self.profiles.get_active_profile()
                rhythm.calibration = selected_profile.calibration
                rhythm.calibration_by_hand = selected_profile.calibration_by_hand
                if selected_profile.rhythm_mode != detector_fast_mode:
                    self._try_input(injector.release_all)
                    rhythm.reset()
                    detector.close()
                    detector_fast_mode = selected_profile.rhythm_mode
                    detector = GestureDetector(settings, fast_mode=detector_fast_mode)
                if self._exit_writing.is_set():
                    self._try_input(injector.release_all)
                    drag_owner = None
                    click_anchor.clear()
                    command_click_anchor.clear()
                    locked_pointer = None
                    self._exit_writing.clear()
                    self._invalidate_writing()
                    recognizer.writing_mode = False
                    recognizer.reset()
                    command_recognizer.writing_mode = False
                    command_recognizer.reset()
                    self._notify("Writing mode off")
                    self.ink.update(None, False)
                if self._resume.is_set():
                    self._resume.clear()
                    if recognizer.paused:
                        recognizer.set_paused(False)
                        command_recognizer.set_paused(False)
                        self.paused = False
                        self.pause_confirming = False
                        smoothing.reset()
                        self._notify("Tracking resumed")
                if selected_profile.rhythm_mode:
                    if not rhythm_was_active:
                        self._try_input(injector.release_all)
                        recognizer.writing_mode = False
                        command_recognizer.writing_mode = False
                        recognizer.reset()
                        command_recognizer.reset()
                        self._invalidate_writing()
                        self.ink.clear()
                        rhythm.reset()
                        drag_owner = None
                        locked_pointer = None
                    rhythm_was_active = True
                    rhythm_results = []
                    for game_recognizer, hand in ((recognizer, controlling_hand),
                                                  (command_recognizer, command_hand)):
                        if hand is None:
                            game_recognizer.reset()
                            continue
                        result = game_recognizer.update(hand.landmarks)
                        rhythm_results.append((game_recognizer, result))
                        if game_recognizer.writing_mode:
                            game_recognizer.writing_mode = False
                            game_recognizer.reset()
                    transition = next(((event, game_recognizer)
                                       for game_recognizer, result in rhythm_results
                                       for event in result.events
                                       if event in (GestureEvent.PAUSE, GestureEvent.RESUME)), None)
                    if transition is not None:
                        paused = transition[0] is GestureEvent.PAUSE
                        for game_recognizer in (recognizer, command_recognizer):
                            if game_recognizer.paused != paused:
                                game_recognizer.set_paused(paused)
                        self.paused = paused
                        self._try_input(injector.release_all)
                        rhythm.reset()
                        self._notify("Tracking paused" if paused else "Tracking resumed")
                    progress_values = [result.hold_progress for _, result in rhythm_results
                                       if result.hold_progress is not None]
                    hold_progress = max(progress_values, default=None)
                    self.paused = recognizer.paused or command_recognizer.paused
                    self.pause_confirming = hold_progress is not None
                    self.backspace_confirming = False
                    self.writing_active = False
                    self.ink.update(None, False)
                    for lane, pressed in rhythm.update(
                            visible_hands if not self.paused and not self.pause_confirming else []):
                        action = (lambda state=pressed: injector.set_dragging(state)) if lane == "left" else (
                            lambda state=pressed: injector.set_right_dragging(state))
                        if not self._try_input(action):
                            rhythm.reset()
                            break
                    left_pressed, right_pressed = rhythm.pressed
                    label = ("Paused: hold index + little finger up for 1s to resume" if self.paused else
                             "Hold index + little finger up to pause" if self.pause_confirming else
                             "Rhythm: left and right held" if left_pressed and right_pressed else
                             "Rhythm: left held" if left_pressed else
                             "Rhythm: right held" if right_pressed else
                             "Rhythm: pinch thumb + index on either hand")
                    now = time.perf_counter()
                    frames += 1
                    elapsed = now - fps_started
                    if elapsed >= 0.5:
                        fps = frames / elapsed
                        frames = 0
                        fps_started = now
                    latency_ms = (time.perf_counter() - started) * 1000.0
                    if metrics:
                        metrics.record(fps, latency_ms, profile_lag)
                        if metrics.error:
                            self._notify(metrics.error)
                            metrics.stop()
                            metrics = None
                    self._publish(EngineSnapshot(
                        frame_bgr=detection.preview_bgr,
                        status="Tracking paused" if self.paused else "Rhythm mode active",
                        gesture=label, fps=fps, latency_ms=latency_ms,
                        profile=last_profile, writing_mode=False, pen_down=False,
                        screen_bounds=screen_bounds, paused=self.paused,
                        hold_progress=hold_progress, hands_seen=len(visible_hands),
                    ))
                    continue
                if rhythm_was_active:
                    self._try_input(injector.release_all)
                    rhythm.reset()
                    recognizer.set_paused(False)
                    command_recognizer.set_paused(False)
                    self.paused = False
                    self.pause_confirming = False
                    rhythm_was_active = False
                command_result = None
                if command_hand is None:
                    if command_hand_present:
                        command_recognizer.reset()
                        command_click_anchor.clear()
                        if drag_owner == "command":
                            self._try_input(injector.release_all)
                            drag_owner = None
                    command_hand_present = False
                else:
                    if not command_hand_present:
                        command_recognizer.reset()
                    command_hand_present = True
                    if command_recognizer.paused != recognizer.paused:
                        command_recognizer.set_paused(recognizer.paused)
                    if command_recognizer.writing_mode != recognizer.writing_mode:
                        command_recognizer.writing_mode = recognizer.writing_mode
                        command_recognizer.reset()
                    profile = self.profiles.config.profiles.get(last_profile) or self.profiles.get_active_profile()
                    command_recognizer.drag_enabled = profile.mappings.get("pinch") == "left_click"
                    command_recognizer.right_drag_enabled = profile.mappings.get("middle_pinch") == "right_click"
                    apply_hand_calibration(command_recognizer, profile, command_hand, settings)
                    command_result = command_recognizer.update(command_hand.landmarks)
                command_pause_changed = command_result is not None and command_recognizer.paused != recognizer.paused
                command_mode_changed = (command_result is not None and
                                        command_recognizer.writing_mode != recognizer.writing_mode)
                command_transition = command_pause_changed or command_mode_changed
                if (command_result is not None and drag_owner is not None and
                        (command_transition or command_result.hold_progress is not None or
                         command_result.backspace_progress is not None)):
                    self._try_input(injector.release_all)
                    drag_owner = None
                cursor = None
                pen_down = False
                hold_progress = None
                backspace_progress = None
                gesture_label = ("Paused: hold index + little finger up for 1s to resume" if recognizer.paused else
                                 "Writing mode: no hand / pen lifted" if recognizer.writing_mode else "No hand")
                if controlling_hand is None and visible_hands:
                    gesture_label = "Switching hands: release fingers before continuing"
                if controlling_hand is not None:
                    previous_mode = recognizer.writing_mode
                    active_profile = self.profiles.config.profiles.get(last_profile) or self.profiles.get_active_profile()
                    recognizer.drag_enabled = active_profile.mappings.get("pinch") == "left_click"
                    recognizer.right_drag_enabled = active_profile.mappings.get("middle_pinch") == "right_click"
                    apply_hand_calibration(recognizer, active_profile, controlling_hand, settings)
                    recognition = recognizer.update(controlling_hand.landmarks)
                    self.paused = recognizer.paused
                    if ((recognition.hold_progress is not None and not self.pause_confirming)
                            or (recognition.backspace_progress is not None and not self.backspace_confirming)):
                        self.writing_session += 1
                    self.pause_confirming = (recognition.hold_progress is not None or command_transition or
                                             command_result is not None and command_result.hold_progress is not None)
                    self.backspace_confirming = (recognition.backspace_progress is not None or
                                                 command_result is not None and command_result.backspace_progress is not None)
                    if self.pause_confirming or self.backspace_confirming:
                        self._discard_writing_actions()
                    writing_active = (recognizer.writing_mode and not self._exit_writing.is_set()
                                      and not self._stop.is_set() and not recognizer.paused)
                    if writing_active != self.writing_active:
                        self._invalidate_writing()
                        self.writing_active = writing_active
                    if GestureEvent.PAUSE in recognition.events:
                        click_anchor.clear()
                        self.ink.clear()
                        self._discard_writing_actions()
                        self._try_input(injector.release_all)
                        drag_owner = None
                    if recognition.control_suspended:
                        self._try_input(injector.release_all)
                        drag_owner = None
                        smoothing.reset()
                    if recognizer.writing_mode != previous_mode:
                        self._try_input(injector.release_all)
                        drag_owner = None
                        click_anchor.clear()
                        locked_pointer = None
                    if recognizer.writing_mode and not previous_mode:
                        self._remember_target()
                        screen_bounds = self._writing_screen(width, height)
                        self.ink.clear()
                        smoothing.reset()
                    gesture_label = recognition.label
                    hold_progress = recognition.hold_progress
                    backspace_progress = recognition.backspace_progress
                    mapped_width, mapped_height = screen_bounds[2:] if recognizer.writing_mode else (width, height)
                    # POINTER: Use stabilization for desktop aim, retaining raw
                    # recognition data and separate writing-session safety gates.
                    cursor_tip = recognition.cursor_tip or recognition.index_tip
                    pointer_y, sensitivity = cursor_tip.y, settings.cursor_sensitivity
                    if zoom:
                        if (recognizer.writing_mode or self.paused or self.pause_confirming
                                or self.backspace_confirming or self._stop.is_set()):
                            zoom.reset()
                        else:
                            # Only the pointer hand sets reach. A command hand
                            # needs the full preview and can also own a drag.
                            locked = (recognition.cursor_locked or recognition.control_suspended
                                      or drag_owner is not None or bool(recognition.events)
                                      or command_result is not None and
                                      (command_result.cursor_locked or bool(command_result.events)))
                            detection.preview_bgr = zoom.update(
                                controlling_hand.landmarks, detection.preview_bgr, started,
                                mirror=settings.mirror_camera, locked=locked,
                                single_hand=len(visible_hands) == 1, idle=recognition.neutral_pointer,
                                zoom_out=camera.zoom_out, notify=self._notify)
                            pointer_y, sensitivity = zoom.pointer(pointer_y, sensitivity)
                    x, y = map_camera_to_screen(
                        cursor_tip.x,
                        pointer_y,
                        mapped_width,
                        mapped_height,
                        mirror=settings.mirror_camera,
                        margin=settings.interaction_margin,
                        sensitivity=sensitivity,
                    )
                    raw_pointer = (x, y)
                    pointer_dragging = getattr(recognizer, "_mouse_phase", None) == "drag"
                    if recognition.cursor_tip is None or (not recognition.cursor_locked and not pointer_dragging):
                        pointer_offset = None
                    if pointer_offset is not None:
                        x, y = x + pointer_offset[0], y + pointer_offset[1]
                        x = min(mapped_width - 1, max(0, x))
                        y = min(mapped_height - 1, max(0, y))
                    x, y = smoothing.update(x, y)
                    if drag_owner is None and (recognition.cursor_locked or
                                               (command_result is not None and command_result.cursor_locked
                                                and not command_result.cursor_approach)):
                        if locked_pointer is None:
                            pickup = last_pointer if last_pointer is not None else (x, y)
                            if ((getattr(recognizer, "_mouse_phase", None) == "pending"
                                 and getattr(recognizer, "_mouse_kind", "index") == "index")
                                    or (recognition.cursor_approach
                                        and getattr(getattr(recognizer, "cursor_anchor", None), "kind", None) == 0)):
                                pickup = click_anchor.anchor(pickup, time.monotonic())
                            elif (getattr(command_recognizer, "_mouse_phase", None) == "pending"
                                  and getattr(command_recognizer, "_mouse_kind", "index") == "index"):
                                pickup = command_click_anchor.anchor(pickup, time.monotonic())
                            locked_pointer = pickup
                        x, y = locked_pointer
                        if recognition.cursor_tip is not None and recognition.cursor_locked:
                            if pointer_offset is None or any(event in recognition.events for event in (
                                    GestureEvent.DRAG_START, GestureEvent.RIGHT_DRAG_START)):
                                pointer_offset = (x - raw_pointer[0], y - raw_pointer[1])
                            # Do not accumulate hidden fingertip motion in the
                            # smoother and jump when the drag hold completes.
                            smoothing.reset()
                            smoothing.update(x, y)
                    else:
                        locked_pointer = None
                    pointer_ready = True
                    if not recognizer.writing_mode and not recognition.control_suspended and not recognizer.paused:
                        pointer_ready = self._try_input(lambda: injector.move_mouse(round(x), round(y)))
                        if pointer_ready:
                            last_pointer = (x, y)
                    profile = active_profile
                    # POINTER-HAND EVENTS: Map desktop actions or enqueue a
                    # session-tagged writing action. Extend the command-hand
                    # event handling below too for any new reserved event.
                    for event in recognition.events:
                        double_clicked = False
                        if event in (GestureEvent.DRAG_START, GestureEvent.RIGHT_DRAG_START):
                            click_anchor.clear()
                        dispatched = False
                        if not self.paused and not self.pause_confirming and not self.backspace_confirming:
                            mouse_conflict = ((event in (GestureEvent.PINCH, GestureEvent.MIDDLE_PINCH,
                                                         GestureEvent.DRAG_START, GestureEvent.RIGHT_DRAG_START)
                                               and drag_owner is not None)
                                              or (event in (GestureEvent.DRAG_END, GestureEvent.RIGHT_DRAG_END)
                                                  and drag_owner != "pointer"))
                            if (not mouse_conflict and
                                    (pointer_ready or event not in (GestureEvent.PINCH, GestureEvent.MIDDLE_PINCH,
                                                                    GestureEvent.DRAG_START, GestureEvent.RIGHT_DRAG_START))):
                                dispatched = self._try_input(
                                    lambda: self._dispatch(event, profile.mappings, injector,
                                                           scroll_amount=settings.scroll_amount))
                        if dispatched and event in (GestureEvent.DRAG_START, GestureEvent.RIGHT_DRAG_START):
                            drag_owner = "pointer"
                        elif dispatched and event in (GestureEvent.DRAG_END, GestureEvent.RIGHT_DRAG_END):
                            drag_owner = None
                        if (dispatched and event is GestureEvent.PINCH
                                and profile.mappings.get("pinch") == "left_click"):
                            double_clicked = click_anchor.clicked((round(x), round(y)), time.monotonic())
                        if event in (GestureEvent.PAUSE, GestureEvent.RESUME):
                            self._notify("Tracking paused - hold index + little finger up to resume" if event is GestureEvent.PAUSE else "Tracking resumed")
                        elif event is GestureEvent.BACKSPACE:
                            self._backspace_foreground(injector)
                        elif event in (GestureEvent.WRITE_INSERT, GestureEvent.WRITE_NEXT, GestureEvent.WRITE_CLEAR,
                                       GestureEvent.WRITE_SPACE, GestureEvent.WRITE_ENTER, GestureEvent.WRITE_BACKSPACE):
                            action = {GestureEvent.WRITE_INSERT: "insert", GestureEvent.WRITE_NEXT: "next",
                                      GestureEvent.WRITE_CLEAR: "clear", GestureEvent.WRITE_SPACE: "space",
                                      GestureEvent.WRITE_ENTER: "enter", GestureEvent.WRITE_BACKSPACE: "backspace"}[event]
                            if (self.writing_active and not self.paused and not self.pause_confirming
                                    and not self.backspace_confirming):
                                try:
                                    self.writing_actions.put_nowait(WritingAction(action, self.writing_session))
                                except queue.Full:
                                    pass
                        elif event in (GestureEvent.WRITE_START, GestureEvent.WRITE_END):
                            self._notify("Pen down" if event is GestureEvent.WRITE_START else "Pen lifted")
                        elif dispatched and event in (GestureEvent.DRAG_START, GestureEvent.DRAG_END,
                                                      GestureEvent.RIGHT_DRAG_START, GestureEvent.RIGHT_DRAG_END):
                            self._notify("Right drag started" if event is GestureEvent.RIGHT_DRAG_START else
                                         "Drag started" if event is GestureEvent.DRAG_START else "Dropped")
                        else:
                            action = profile.mappings.get(event.value, "none")
                            if dispatched and action != "none":
                                self._notify("Double click" if double_clicked else
                                             "Shortcut " + action.removeprefix("shortcut:")
                                             if action.startswith("shortcut:") else action.replace("_", " ").capitalize())
                    if recognizer.writing_mode != previous_mode and not recognizer.paused:
                        self._notify("Writing mode on" if recognizer.writing_mode else "Writing mode off")
                    cursor = (x, y)
                    pen_down = recognition.writing
                    self.ink.update((x, y), pen_down and y >= TOOLBAR_HEIGHT)
                else:
                    click_anchor.clear()
                    locked_pointer = None
                    last_pointer = None
                    self.pause_confirming = False
                    self.backspace_confirming = False
                    self._discard_writing_actions()
                    if recognizer._writing:
                        self._notify("Pen lifted - hand lost")
                    smoothing.reset()
                    recognizer.reset()
                    self._try_input(injector.release_all)
                    drag_owner = None
                    self.ink.update(None, False)

                if command_result is not None:
                    profile = self.profiles.config.profiles.get(last_profile) or self.profiles.get_active_profile()
                    if command_pause_changed and command_recognizer.paused != recognizer.paused:
                        recognizer.set_paused(command_recognizer.paused)
                        self.paused = recognizer.paused
                        self._invalidate_writing()
                        self.ink.clear()
                        pen_down = False
                        self._try_input(injector.release_all)
                        drag_owner = None
                        click_anchor.clear()
                        command_click_anchor.clear()
                        locked_pointer = None
                        smoothing.reset()
                        self._notify("Tracking paused" if recognizer.paused else "Tracking resumed")
                    if command_mode_changed and command_recognizer.writing_mode != recognizer.writing_mode:
                        recognizer.writing_mode = command_recognizer.writing_mode
                        recognizer.reset()
                        self._invalidate_writing()
                        self.writing_active = recognizer.writing_mode and not recognizer.paused
                        self.ink.clear()
                        pen_down = False
                        self._try_input(injector.release_all)
                        drag_owner = None
                        click_anchor.clear()
                        command_click_anchor.clear()
                        locked_pointer = None
                        smoothing.reset()
                        if recognizer.writing_mode:
                            self._remember_target()
                            screen_bounds = self._writing_screen(width, height)
                        else:
                            screen_bounds = (0, 0, width, height)
                        self._notify("Writing mode on" if recognizer.writing_mode else "Writing mode off")
                    if command_result.hold_progress is not None:
                        self.pause_confirming = True
                        hold_progress = command_result.hold_progress
                        self._discard_writing_actions()
                    if command_result.backspace_progress is not None:
                        self.backspace_confirming = True
                        backspace_progress = command_result.backspace_progress
                        self._discard_writing_actions()
                    # COMMAND-HAND EVENTS: Keep reserved/writing event support
                    # consistent with the pointer-hand path; do not bypass the
                    # authoritative pause, session or drag-ownership checks.
                    for event in command_result.events:
                        if event in (GestureEvent.PAUSE, GestureEvent.RESUME):
                            continue
                        if event is GestureEvent.BACKSPACE:
                            self._backspace_foreground(injector)
                            continue
                        if event in (GestureEvent.WRITE_INSERT, GestureEvent.WRITE_NEXT,
                                     GestureEvent.WRITE_CLEAR, GestureEvent.WRITE_SPACE,
                                     GestureEvent.WRITE_ENTER, GestureEvent.WRITE_BACKSPACE):
                            if self.writing_active and not self.paused and not self.pause_confirming and not self.backspace_confirming:
                                action = {GestureEvent.WRITE_INSERT: "insert", GestureEvent.WRITE_NEXT: "next",
                                          GestureEvent.WRITE_CLEAR: "clear", GestureEvent.WRITE_SPACE: "space",
                                          GestureEvent.WRITE_ENTER: "enter", GestureEvent.WRITE_BACKSPACE: "backspace"}[event]
                                try:
                                    self.writing_actions.put_nowait(WritingAction(action, self.writing_session))
                                except queue.Full:
                                    pass
                            continue
                        if event in (GestureEvent.WRITE_START, GestureEvent.WRITE_END):
                            # One pen writes at a time; either hand can use
                            # the writing commands while the other writes.
                            continue
                        if self.paused or self.pause_confirming or self.backspace_confirming:
                            continue
                        if (event in (GestureEvent.PINCH, GestureEvent.MIDDLE_PINCH,
                                      GestureEvent.DRAG_START, GestureEvent.RIGHT_DRAG_START)
                                and drag_owner is not None):
                            continue
                        if event in (GestureEvent.DRAG_END, GestureEvent.RIGHT_DRAG_END) and drag_owner != "command":
                            continue
                        dispatched = self._try_input(
                            lambda: self._dispatch(event, profile.mappings, injector,
                                                   scroll_amount=settings.scroll_amount))
                        if not dispatched:
                            continue
                        if event in (GestureEvent.DRAG_START, GestureEvent.RIGHT_DRAG_START):
                            drag_owner = "command"
                            command_click_anchor.clear()
                            self._notify("Right drag started" if event is GestureEvent.RIGHT_DRAG_START else "Drag started")
                        elif event in (GestureEvent.DRAG_END, GestureEvent.RIGHT_DRAG_END):
                            drag_owner = None
                            self._notify("Dropped")
                        else:
                            action = profile.mappings.get(event.value, "none")
                            if action != "none":
                                double_clicked = (event is GestureEvent.PINCH and action == "left_click"
                                                  and command_click_anchor.clicked(
                                                      tuple(map(round, last_pointer)), time.monotonic())) if last_pointer else False
                                self._notify("Double click" if double_clicked else
                                             "Shortcut " + action.removeprefix("shortcut:")
                                             if action.startswith("shortcut:") else action.replace("_", " ").capitalize())

                now = time.perf_counter()
                frames += 1
                elapsed = now - fps_started
                if elapsed >= 0.5:
                    fps = frames / elapsed
                    frames = 0
                    fps_started = now
                latency_ms = (time.perf_counter() - started) * 1000.0
                if metrics:
                    metrics.record(fps, latency_ms, profile_lag)
                    if metrics.error:
                        self._notify(metrics.error)
                        metrics.stop()
                        metrics = None
                self._publish(
                    EngineSnapshot(
                        frame_bgr=detection.preview_bgr,
                        status="Tracking paused" if recognizer.paused else "Tracking active",
                        gesture=gesture_label,
                        fps=fps,
                        latency_ms=latency_ms,
                        profile=last_profile,
                        writing_mode=recognizer.writing_mode,
                        pen_down=pen_down,
                        cursor=cursor,
                        screen_bounds=screen_bounds,
                        paused=recognizer.paused,
                        hold_progress=hold_progress,
                        backspace_progress=backspace_progress,
                        hands_seen=len(visible_hands),
                        distance_hint=zoom.hint if zoom else "",
                    )
                )
        except Exception as exc:
            self._publish(
                EngineSnapshot(status="Tracking stopped", profile=self.profiles.config.active_profile, error=str(exc))
            )
        finally:
            self._active_injector = None
            # CLEANUP: Every exit (Stop, camera failure or exception) invalidates
            # writing and releases held input before closing camera/model workers.
            self.paused = False
            self.pause_confirming = False
            self.backspace_confirming = False
            self._invalidate_writing()
            if recognizer is not None:
                recognizer.writing_mode = False
                recognizer.reset()
            self.ink.update(None, False)
            if injector is not None:
                try:
                    injector.release_all()
                except InputInjectionError:
                    pass
            if detector is not None:
                detector.close()
            camera.close_camera()
            monitor.stop()
            if metrics:
                metrics.stop()

    @staticmethod
    def _dispatch(event: GestureEvent, mappings: dict[str, str], injector: InputInjector,
                  *, scroll_amount: int = 1) -> None:
        # EXTEND: NEW ACTION - add its action-name branch below and register the
        # same name in config.ACTIONS, ui.LABELS and profiles.schema.json.
        # New gestures using an existing action need no new injection branch.
        # Reserved writing/pause/Backspace events use dedicated safety paths.
        if event in (GestureEvent.WRITE_START, GestureEvent.WRITE_END, GestureEvent.WRITE_INSERT,
                     GestureEvent.WRITE_NEXT, GestureEvent.WRITE_CLEAR, GestureEvent.WRITE_SPACE, GestureEvent.WRITE_ENTER,
                     GestureEvent.WRITE_BACKSPACE, GestureEvent.BACKSPACE,
                     GestureEvent.PAUSE, GestureEvent.RESUME):
            return
        if event is GestureEvent.DRAG_END:
            injector.set_dragging(False)
            return
        if event is GestureEvent.RIGHT_DRAG_END:
            injector.set_right_dragging(False)
            return
        if event is GestureEvent.DRAG_START:
            if mappings.get("pinch") == "left_click":
                injector.set_dragging(True)
            return
        if event is GestureEvent.RIGHT_DRAG_START:
            if mappings.get("middle_pinch") == "right_click":
                injector.set_right_dragging(True)
            return
        gesture_key = event.value
        action = mappings.get(gesture_key, "none")
        if action == "left_click":
            injector.left_click()
        elif action == "right_click":
            injector.right_click()
        elif action == "scroll_up":
            injector.scroll(scroll_amount)
        elif action == "scroll_down":
            injector.scroll(-scroll_amount)
        elif action == "previous":
            injector.hotkey(VK_LEFT)
        elif action == "next":
            injector.hotkey(VK_RIGHT)
        elif action == "enter":
            injector.hotkey(VK_RETURN)
        elif action == "back":
            injector.hotkey(VK_ALT, VK_LEFT)
        elif action == "forward":
            injector.hotkey(VK_ALT, VK_RIGHT)
        elif action.startswith("shortcut:"):
            injector.hotkey(*parse_shortcut(action.removeprefix("shortcut:")))

    def _backspace_foreground(self, injector: InputInjector) -> None:
        """Normal mode never restores or consults a remembered writing target."""
        import win32gui
        import win32process

        def ready() -> bool:
            return (not self._stop.is_set() and not self.paused and not self.pause_confirming
                    and not self.backspace_confirming and not self.writing_active)

        if not ready():
            return
        session = self.writing_session
        try:
            handle = win32gui.GetForegroundWindow()
            if not handle or not win32gui.IsWindow(handle):
                raise RuntimeError("No valid foreground window; Backspace was not sent.")
            pid = win32process.GetWindowThreadProcessId(handle)[1]
            if (not pid or not win32gui.IsWindow(handle)
                    or win32process.GetWindowThreadProcessId(handle)[1] != pid
                    or win32gui.GetForegroundWindow() != handle):
                raise RuntimeError("The focused window changed; Backspace was not sent.")
            if not ready() or session != self.writing_session:
                return
            injector.hotkey(VK_BACK)
            self._notify("Backspace")
        except Exception as exc:
            self._notify(f"Could not send Backspace: {exc}")

    def _remember_target(self) -> None:
        # Remember window handle AND process ID, never our own overlay/app window.
        import win32gui
        import win32process

        handle = win32gui.GetForegroundWindow()
        _, pid = win32process.GetWindowThreadProcessId(handle)
        if pid and pid != os.getpid():
            self.target_window = (handle, pid)

    def _writing_screen(self, width: int, height: int) -> tuple[int, int, int, int]:
        # Locate the writing target's monitor, including its screen-space offset.
        import win32api
        import win32con

        if self.target_window:
            monitor = win32api.MonitorFromWindow(self.target_window[0], win32con.MONITOR_DEFAULTTONEAREST)
            left, top, right, bottom = win32api.GetMonitorInfo(monitor)["Monitor"]
            return left, top, right-left, bottom-top
        return 0, 0, width, height
