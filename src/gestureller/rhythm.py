# MODULE: Dedicated low-latency two-hand rhythm controls, separate from desktop
# click-on-release/hold-to-drag timing in GestureRecognizer.
from __future__ import annotations

from dataclasses import dataclass

from .gestures import Point3D, distance
from .vision import DetectedHand
from .calibration import physical_hand_side


@dataclass(slots=True)
class _Lane:
    wrist: Point3D | None = None
    armed: bool = False
    pressed: bool = False


class RhythmController:
    """Turn one close thumb/index pinch per visible hand into a held mouse button.

    The two hands are assigned to the left and right sides of the mirrored
    camera preview. Assignments follow wrists across frames so a held note
    cannot jump between buttons when a hand moves near the centre.
    """

    MAX_WRIST_JUMP = 0.25

    def __init__(self, *, mirror: bool, pinch_on: float, pinch_off: float) -> None:
        if not 0.0 < pinch_on < pinch_off:
            raise ValueError("Rhythm pinch thresholds must satisfy 0 < on < off")
        self.mirror = mirror
        self.pinch_on = pinch_on
        self.pinch_off = pinch_off
        self.calibration: dict[str, dict[str, float]] = {}
        self.calibration_by_hand = False
        self._lanes = {"left": _Lane(), "right": _Lane()}

    def reset(self) -> None:
        self._lanes = {"left": _Lane(), "right": _Lane()}

    def _preview_x(self, hand: DetectedHand) -> float:
        return 1.0 - hand.wrist.x if self.mirror else hand.wrist.x

    def _assign(self, hands: list[DetectedHand]) -> dict[str, DetectedHand]:
        # Preserve lane ownership by wrist continuity, then assign new hands by
        # preview side; a held note must not jump to the opposite mouse button.
        assigned: dict[str, DetectedHand] = {}
        used: set[int] = set()
        matches = []
        for lane_name, lane in self._lanes.items():
            if lane.wrist is not None:
                for index, hand in enumerate(hands):
                    travel = distance(lane.wrist, hand.wrist)
                    if travel <= self.MAX_WRIST_JUMP:
                        matches.append((travel, lane_name, index))
        for _, lane_name, index in sorted(matches):
            if lane_name not in assigned and index not in used:
                assigned[lane_name] = hands[index]
                used.add(index)
        remaining = sorted((hands[index] for index in range(len(hands)) if index not in used),
                           key=self._preview_x)
        available = [name for name in ("left", "right") if name not in assigned]
        if len(remaining) == 2 and len(available) == 2:
            assigned["left"], assigned["right"] = remaining
        elif remaining and available:
            preferred = "left" if self._preview_x(remaining[0]) < 0.5 else "right"
            assigned[preferred if preferred in available else available[0]] = remaining[0]
        return assigned

    def update(self, hands: list[DetectedHand]) -> list[tuple[str, bool]]:
        # Emit lane press/release changes using normalized per-hand hysteresis.
        # EXTEND: Rhythm-specific gesture rules belong here; retain open-to-rearm
        # and hand-loss releases, and keep physical calibration separate from lanes.
        changed: list[tuple[str, bool]] = []
        assigned = self._assign(hands[:2])
        for lane_name, lane in self._lanes.items():
            hand = assigned.get(lane_name)
            if hand is None:
                if lane.pressed:
                    changed.append((lane_name, False))
                self._lanes[lane_name] = _Lane()
                continue
            lane.wrist = hand.wrist
            scale = max(distance(hand.landmarks[0], hand.landmarks[9]), 1e-6)
            pinch_distance = distance(hand.landmarks[4], hand.landmarks[8]) / scale
            calibration_side = (physical_hand_side(hand) or ("left" if hand.wrist.x >= 0.5 else "right")
                                if self.calibration_by_hand else lane_name)
            values = self.calibration.get(calibration_side, {})
            pinch_on = values.get("rhythm_on", self.pinch_on)
            pinch_off = values.get("rhythm_off", self.pinch_off)
            if lane.pressed:
                if pinch_distance >= pinch_off:
                    lane.pressed = False
                    lane.armed = True
                    changed.append((lane_name, False))
            elif pinch_distance >= pinch_off:
                lane.armed = True
            elif lane.armed and pinch_distance <= pinch_on:
                lane.pressed = True
                lane.armed = False
                changed.append((lane_name, True))
        return changed

    @property
    def pressed(self) -> tuple[bool, bool]:
        return self._lanes["left"].pressed, self._lanes["right"].pressed
