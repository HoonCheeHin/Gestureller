# MODULE: OpenCV camera capture and MediaPipe landmark extraction.
# Preview resizing belongs in ui.py; gesture decisions belong in gestures.py.
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from .config import TrackingSettings
from .gestures import Point3D


class VisionDependencyError(RuntimeError):
    pass


@dataclass(slots=True)
class DetectionFrame:
    # Camera worker result: display frame plus raw landmarks for every hand.
    preview_bgr: Any
    landmarks: list[Point3D] | None
    handedness: str | None = None
    hands: list[DetectedHand] | None = None


@dataclass(slots=True)
class DetectedHand:
    # Keep the model's handedness label with its original camera coordinates.
    landmarks: list[Point3D]
    handedness: str | None = None

    @property
    def wrist(self) -> Point3D:
        return self.landmarks[0]


class ActiveHandSelector:
    """Keep one controlling hand stable while both remain in camera view."""

    MAX_WRIST_JUMP = 0.25

    def __init__(self) -> None:
        self._wrist: Point3D | None = None
        self._handedness: str | None = None

    def select(self, hands: list[DetectedHand]) -> DetectedHand | None:
        # Keep pointer ownership stable even if MediaPipe changes detection order.
        if not hands:
            self._wrist = None
            self._handedness = None
            return None
        if self._wrist is None:
            chosen = hands[0]
        else:
            candidates = ([hand for hand in hands if hand.handedness == self._handedness]
                          if self._handedness is not None else [])
            if self._handedness is not None and not candidates and any(hand.handedness for hand in hands):
                self._wrist = None
                self._handedness = None
                return None
            if len(candidates) != 1:
                candidates = hands
            chosen = min(candidates, key=lambda hand: (hand.wrist.x-self._wrist.x)**2
                         + (hand.wrist.y-self._wrist.y)**2)
            travel = ((chosen.wrist.x-self._wrist.x)**2 + (chosen.wrist.y-self._wrist.y)**2)**0.5
            if travel > self.MAX_WRIST_JUMP:
                # Do not let a second hand inherit a held click or pen stroke.
                # The next frame can acquire whichever hand is now visible.
                self._wrist = None
                self._handedness = None
                return None
        self._wrist = chosen.wrist
        self._handedness = chosen.handedness
        return chosen


class CameraHandler:
    def __init__(self, settings: TrackingSettings) -> None:
        self.settings = settings
        self._capture: Any = None
        self._initial_zoom: float | None = None
        self._applied_zoom: float | None = None
        self._zoom_unavailable = False

    def open_camera(self) -> None:
        # Request capture resolution/FPS from the device; the driver may choose
        try:
            import cv2
        except ImportError as exc:
            raise VisionDependencyError("OpenCV is not installed") from exc
        backend = cv2.CAP_DSHOW if hasattr(cv2, "CAP_DSHOW") else 0
        self._capture = cv2.VideoCapture(self.settings.camera_index, backend)
        if not self._capture.isOpened():
            self._capture.release()
            self._capture = None
            raise RuntimeError(f"Could not open camera {self.settings.camera_index}")
        self._capture.set(cv2.CAP_PROP_FRAME_WIDTH, self.settings.camera_width)
        self._capture.set(cv2.CAP_PROP_FRAME_HEIGHT, self.settings.camera_height)
        self._capture.set(cv2.CAP_PROP_FPS, self.settings.target_fps)
        self._zoom_unavailable = False
        if hasattr(cv2, "CAP_PROP_BUFFERSIZE"):
            self._capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)

    def read_frame(self) -> Any:
        # Return one BGR frame or report capture failure to the engine.
        if self._capture is None:
            raise RuntimeError("camera is not open")
        ok, frame = self._capture.read()
        if not ok or frame is None:
            raise RuntimeError("camera frame capture failed")
        return frame

    def zoom_out(self) -> bool:
        """Try one small driver zoom step. Fixed lenses keep software reach."""
        if not self.settings.auto_zoom or self._capture is None or self._zoom_unavailable:
            return False
        import cv2

        # The backend exposes no universal zoom range. Never assume that
        # setting 0 resets the lens or that an accepted write actually moved it.
        self._zoom_unavailable = True
        try:
            current = self._capture.get(cv2.CAP_PROP_ZOOM)
            if not math.isfinite(current) or current <= 0:
                return False
            if self._applied_zoom is not None and current != self._applied_zoom:
                # The user or another app took over. Leave their setting alone.
                self._initial_zoom = self._applied_zoom = None
                return False
            target = max(0, current - max(1, round(current * 0.05)))
            if not self._capture.set(cv2.CAP_PROP_ZOOM, target):
                return False
            try:
                actual = self._capture.get(cv2.CAP_PROP_ZOOM)
            except (cv2.error, TypeError, OSError, ValueError):
                self._capture.set(cv2.CAP_PROP_ZOOM, current)
                return False
            if not math.isfinite(actual) or actual < 0 or actual > current:
                self._capture.set(cv2.CAP_PROP_ZOOM, current)
                return False
            if actual == current:
                return False
            if self._initial_zoom is None:
                self._initial_zoom = current
            self._applied_zoom = actual
            self._zoom_unavailable = actual == 0
            return True
        except (cv2.error, AttributeError, TypeError, OSError, ValueError):
            return False

    def close_camera(self) -> None:
        # Release the device so Stop, calibration and later restarts can reuse it.
        if self._capture is not None:
            import cv2
            try:
                if self._initial_zoom is not None:
                    if self._capture.get(cv2.CAP_PROP_ZOOM) == self._applied_zoom:
                        self._capture.set(cv2.CAP_PROP_ZOOM, self._initial_zoom)
            except (cv2.error, AttributeError, TypeError, OSError, ValueError):
                pass  # A disconnected camera must not block cleanup.
            finally:
                self._initial_zoom = self._applied_zoom = None
                self._capture.release()
                self._capture = None


class GestureDetector:
    # MediaPipe supplies the existing hand model; we do not train a model here.
    def __init__(self, settings: TrackingSettings, *, fast_mode: bool = False) -> None:
        try:
            import mediapipe as mp
        except (ImportError, OSError, ValueError) as exc:
            if isinstance(exc, ModuleNotFoundError) and exc.name == "mediapipe":
                detail = "MediaPipe is not installed in this Python environment."
            else:
                detail = (f"MediaPipe could not load because of a dependency error: {exc}\n"
                          "Check this Python environment with: python -m pip check")
            raise VisionDependencyError(detail) from exc
        self.settings = settings
        self.fast_mode = fast_mode
        self._mp = mp
        try:
            hands_api = mp.solutions.hands
        except AttributeError as exc:
            raise VisionDependencyError(
                "This MediaPipe build does not expose solutions.hands; install mediapipe==0.10.21 from requirements.txt"
            ) from exc
        self._hands = hands_api.Hands(
            static_image_mode=False,
            max_num_hands=2,
            # Game controls favor frame rate; desktop controls retain the
            # fuller model for angled hand poses.
            model_complexity=0 if fast_mode else 1,
            min_detection_confidence=settings.min_detection_confidence,
            min_tracking_confidence=settings.min_tracking_confidence,
        )
        self._drawing = mp.solutions.drawing_utils
        self._connections = hands_api.HAND_CONNECTIONS

    def detect_landmarks(self, frame_bgr: Any) -> DetectionFrame:
        # FLOW: BGR -> RGB inference -> raw points/labels -> display annotations.
        # Only the preview image is flipped; tracking math mirrors coordinates
        # separately. calibration.physical_hand_side converts the model's labels.
        import cv2

        process_frame = frame_bgr
        if self.fast_mode and frame_bgr.shape[1] > 640:
            width = 640
            height = max(1, round(frame_bgr.shape[0] * width / frame_bgr.shape[1]))
            process_frame = cv2.resize(frame_bgr, (width, height), interpolation=cv2.INTER_AREA)
        rgb = cv2.cvtColor(process_frame, cv2.COLOR_BGR2RGB)
        rgb.flags.writeable = False
        result = self._hands.process(rgb)
        rgb.flags.writeable = True
        preview = process_frame.copy()
        hands: list[DetectedHand] = []
        for index, hand in enumerate(result.multi_hand_landmarks or []):
            label = (result.multi_handedness[index].classification[0].label
                     if result.multi_handedness and index < len(result.multi_handedness) else None)
            hands.append(DetectedHand([Point3D(mark.x, mark.y, mark.z) for mark in hand.landmark], label))
            if self.settings.show_landmarks:
                self._drawing.draw_landmarks(preview, hand, self._connections)
        if self.settings.mirror_camera:
            preview = cv2.flip(preview, 1)
        primary = hands[0] if hands else None
        return DetectionFrame(preview, primary.landmarks if primary else None,
                              primary.handedness if primary else None, hands)

    def close(self) -> None:
        self._hands.close()
