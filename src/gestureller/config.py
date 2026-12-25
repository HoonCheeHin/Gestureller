# MODULE: Settings, profile models and validation shared by the UI and engine.
# EXTEND: Start here for a saved setting, mappable gesture or supported action.
from __future__ import annotations

import os
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from .shortcuts import validate_action


# EXTEND: NEW MAPPABLE GESTURE - add its identifier here and to GestureEvent in
# gestures.py. Also update GestureProfile defaults, from_dict migration,
# ui.py LABELS/reminders, profiles.schema.json and gesture-conflict tests.
# Reserved pause/writing controls are intentionally outside this editable list.
GESTURES = (
    "pinch",
    "middle_pinch",
    "two_finger_up",
    "two_finger_down",
    "thumb_up",
    "thumb_left",
    "thumb_right",
)

# Optional defaults are merged BEFORE saved mappings, so users keep overrides.
EXTRA_MAPPINGS = {"thumb_up": "enter", "thumb_left": "back", "thumb_right": "forward"}

# EXTEND: NEW ACTION - register its saved name here, implement _dispatch in
# engine.py, and update UI labels and the JSON schema. Add an InputInjector
# method only if existing mouse/key methods cannot perform the new action.
ACTIONS = (
    "left_click",
    "right_click",
    "scroll_up",
    "scroll_down",
    "previous",
    "next",
    "enter",
    "back",
    "forward",
    "none",
)


@dataclass(slots=True)
class TrackingSettings:
    # EXTEND: NEW SETTING - add a default field, validate its type/range below,
    # then add its schema and Settings control. Check Save/Revert/Reset and
    # integer conversion in ui.py; older JSON files use these field defaults.
    camera_index: int = 0
    camera_width: int = 1280
    camera_height: int = 720
    target_fps: int = 30
    scroll_amount: int = 1
    writing_panel_opacity: int = 60
    message_background_opacity: int = 100
    cursor_smoothing: float = 0.40
    cursor_sensitivity: float = 0.85
    pinch_threshold: float = 0.42
    pinch_release_threshold: float = 0.52
    click_contact_threshold: float = 0.18
    click_contact_release_threshold: float = 0.28
    rhythm_pinch_threshold: float = 0.30
    rhythm_pinch_release_threshold: float = 0.42
    writing_pinch_threshold: float = 0.16
    writing_pinch_release_threshold: float = 0.24
    min_detection_confidence: float = 0.65
    min_tracking_confidence: float = 0.60
    interaction_margin: float = 0.10
    mirror_camera: bool = True
    show_landmarks: bool = True
    start_on_boot: bool = False
    minimize_to_tray: bool = False
    show_debug_overlay: bool = True
    quick_start_seen: bool = False
    performance_logging: bool = True
    auto_zoom: bool = True

    def validate(self) -> None:
        # Reject invalid values before they can affect tracking or OS input.
        defaults = TrackingSettings()
        for name in self.__dataclass_fields__:
            value, default = getattr(self, name), getattr(defaults, name)
            if type(default) is bool and type(value) is not bool:
                raise ValueError(f"{name} must be true or false, not text or a number")
            if type(default) is int and type(value) is not int:
                raise ValueError(f"{name} must be an integer")
            if type(default) is float and (type(value) not in (int, float) or not math.isfinite(value)):
                raise ValueError(f"{name} must be a finite number")
        if self.camera_index < 0:
            raise ValueError("camera_index must be non-negative")
        if self.camera_width < 320 or self.camera_height < 240:
            raise ValueError("camera resolution is too small")
        if not 1 <= self.target_fps <= 120:
            raise ValueError("target_fps must be between 1 and 120")
        if not 1 <= self.scroll_amount <= 10:
            raise ValueError("scroll_amount must be between 1 and 10 wheel ticks")
        if not 30 <= self.writing_panel_opacity <= 100:
            raise ValueError("writing_panel_opacity must be between 30 and 100 percent")
        if not 30 <= self.message_background_opacity <= 100:
            raise ValueError("message_background_opacity must be between 30 and 100 percent")
        for name in (
            "cursor_smoothing",
            "min_detection_confidence",
            "min_tracking_confidence",
        ):
            value = getattr(self, name)
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be between 0 and 1")
        if not 0.01 <= self.pinch_threshold < self.pinch_release_threshold <= 2.0:
            raise ValueError("pinch thresholds must satisfy 0.01 <= on < off <= 2.0")
        if not 0.01 <= self.click_contact_threshold < self.click_contact_release_threshold <= 1.0:
            raise ValueError("click contact thresholds must satisfy 0.01 <= on < off <= 1.0")
        if not 0.01 <= self.rhythm_pinch_threshold < self.rhythm_pinch_release_threshold <= 1.0:
            raise ValueError("rhythm pinch thresholds must satisfy 0.01 <= on < off <= 1.0")
        if not 0.25 <= self.cursor_sensitivity <= 1.50:
            raise ValueError("cursor sensitivity must be between 0.25 and 1.50")
        if self.cursor_smoothing <= 0:
            raise ValueError("cursor smoothing must be greater than zero")
        if not 0.01 <= self.writing_pinch_threshold < self.writing_pinch_release_threshold <= 1.0:
            raise ValueError("writing pinch thresholds must satisfy 0.01 <= on < off <= 1.0")
        if not 0.0 <= self.interaction_margin < 0.45:
            raise ValueError("interaction_margin must be between 0 and 0.45")


@dataclass(slots=True)
class GestureProfile:
    # One application's mappings and independent left/right calibration data.
    name: str
    app_match: list[str] = field(default_factory=list)
    rhythm_mode: bool = False
    calibration: dict[str, dict[str, float]] = field(default_factory=dict)
    calibration_by_hand: bool = False
    mappings: dict[str, str] = field(
        default_factory=lambda: {
            "pinch": "left_click",
            "middle_pinch": "right_click",
            "two_finger_up": "scroll_up",
            "two_finger_down": "scroll_down",
            **EXTRA_MAPPINGS,
        }
    )

    def validate(self) -> None:
        # Require supported gesture/action names and valid calibration pairs.
        if not isinstance(self.name, str):
            raise ValueError("profile name must be text")
        clean_name = self.name.strip()
        if not clean_name or len(clean_name) > 64 or any(ord(char) < 32 for char in self.name):
            raise ValueError("profile name must contain 1-64 characters")
        if type(self.rhythm_mode) is not bool:
            raise ValueError("rhythm_mode must be true or false")
        if type(self.calibration_by_hand) is not bool:
            raise ValueError("calibration_by_hand must be true or false")
        if type(self.calibration) is not dict or set(self.calibration) - {"left", "right"}:
            raise ValueError("calibration must contain left and/or right hands")
        for hand, values in self.calibration.items():
            if type(values) is not dict or set(values) - {"index_on", "index_off", "index_base_on", "index_base_off", "middle_on", "middle_off", "rhythm_on", "rhythm_off", "hold_seconds"}:
                raise ValueError(f"invalid {hand} calibration")
            for key, value in values.items():
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError(f"{hand} {key} must be finite")
                if key == "hold_seconds":
                    if not 0.15 <= value <= 0.8:
                        raise ValueError("hold timing is out of range")
                elif not 0.01 <= value <= 1.5:
                    raise ValueError(f"{hand} {key} is out of range")
            for kind in ("index", "index_base", "middle", "rhythm"):
                if f"{kind}_on" in values or f"{kind}_off" in values:
                    if (f"{kind}_on" not in values or f"{kind}_off" not in values or
                            not 0.01 <= values[f"{kind}_on"] < values[f"{kind}_off"] <= 1.5):
                        raise ValueError(f"{hand} {kind} hysteresis is invalid")
        if type(self.mappings) is not dict or not set(GESTURES).issubset(self.mappings):
            raise ValueError("profile mappings must contain every supported gesture")
        for gesture, action in self.mappings.items():
            if gesture not in GESTURES:
                raise ValueError(f"unsupported gesture: {gesture}")
            if not isinstance(action, str) or (action not in ACTIONS and not validate_action(action)):
                raise ValueError(f"unsupported action: {action}")
        if (type(self.app_match) is not list or len(self.app_match) > 20
                or any(not isinstance(item, str) or not item.strip() or len(item) > 200
                       or any(ord(char) < 32 for char in item) for item in self.app_match)):
            raise ValueError("application match list is too large")


@dataclass(slots=True)
class AppConfig:
    active_profile: str = "General Desktop"
    profiles: dict[str, GestureProfile] = field(default_factory=dict)
    settings: TrackingSettings = field(default_factory=TrackingSettings)

    @classmethod
    def default(cls) -> "AppConfig":
        # Factory profiles; changing these does not rewrite users' saved files.
        general = GestureProfile(name="General Desktop")
        browsing = GestureProfile(
            name="Web Browsing",
            app_match=["chrome.exe", "msedge.exe", "firefox.exe"],
            mappings={**general.mappings, "two_finger_up": "scroll_up", "two_finger_down": "scroll_down"},
        )
        presentation = GestureProfile(
            name="Presentation",
            app_match=["powerpnt.exe"],
            mappings={**general.mappings, "two_finger_up": "previous", "two_finger_down": "next"},
        )
        rhythm = GestureProfile(name="Rhythm Game", rhythm_mode=True)
        return cls(profiles={p.name: p for p in (general, browsing, presentation, rhythm)})

    def validate(self) -> None:
        self.settings.validate()
        if not self.profiles:
            raise ValueError("at least one profile is required")
        for key, profile in self.profiles.items():
            profile.validate()
            if key != profile.name:
                raise ValueError("profile key and name must match")
        if self.active_profile not in self.profiles:
            raise ValueError("active profile does not exist")

    def to_dict(self) -> dict[str, Any]:
        # Convert models into JSON-compatible data for ProfileManager to save.
        return {
            "schema_version": 1,
            "active_profile": self.active_profile,
            "profiles": {
                name: {"name": profile.name, "app_match": profile.app_match, "mappings": profile.mappings,
                       "rhythm_mode": profile.rhythm_mode, "calibration": profile.calibration,
                       "calibration_by_hand": profile.calibration_by_hand}
                for name, profile in self.profiles.items()
            },
            "settings": asdict(self.settings),
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "AppConfig":
        # EXTEND: Backfill defaults for new optional mappings/settings here,
        # preserving existing mappings. Validate the migrated result before use.
        required = {"schema_version", "active_profile", "profiles", "settings"}
        if type(value) is not dict or set(value) != required:
            raise ValueError("Configuration must contain schema_version, active_profile, profiles and settings only")
        if type(value["schema_version"]) is not int or value["schema_version"] != 1:
            raise ValueError("Unsupported schema_version; expected 1")
        if not isinstance(value["active_profile"], str):
            raise ValueError("active_profile must be text")
        raw_settings = value["settings"]
        if (type(raw_settings) is not dict or not {"cursor_smoothing", "pinch_threshold"}.issubset(raw_settings)
                or set(raw_settings) - set(TrackingSettings.__dataclass_fields__)):
            raise ValueError("settings has missing required fields or unknown setting names")
        raw_profiles = value["profiles"]
        if type(raw_profiles) is not dict or not raw_profiles:
            raise ValueError("profiles must be a non-empty object")
        for name, item in raw_profiles.items():
            if (not isinstance(name, str) or type(item) is not dict
                    or not {"name", "app_match", "mappings"}.issubset(item)
                    or set(item) - {"name", "app_match", "mappings", "rhythm_mode", "calibration", "calibration_by_hand"}):
                raise ValueError("Each profile requires name, app_match and mappings, with optional rhythm mode")
            if type(item["app_match"]) is not list or type(item["mappings"]) is not dict:
                raise ValueError("app_match must be a list and mappings must be an object")
            if any(not isinstance(action, str) for action in item["mappings"].values()):
                raise ValueError("mapping actions must be text")
        settings = TrackingSettings(**raw_settings)
        profiles = {
            name: GestureProfile(
                name=item.get("name", name),
                app_match=list(item.get("app_match", [])),
                rhythm_mode=item.get("rhythm_mode", False),
                calibration=item.get("calibration", {}),
                calibration_by_hand=item.get("calibration_by_hand", False),
                # Older profiles used fist for dragging. Fist is now reserved
                # for scroll reset; preserve all other custom mappings.
                mappings={**EXTRA_MAPPINGS, **{
                    gesture: "none" if action == "drag" else action
                    for gesture, action in item.get("mappings", {}).items()
                    if gesture != "fist"
                }},
            )
            for name, item in value.get("profiles", {}).items()
        }
        config = cls(
            active_profile=value.get("active_profile", "General Desktop"),
            profiles=profiles,
            settings=settings,
        )
        config.validate()
        return config


def app_data_dir() -> Path:
    # Keep runtime profiles/logs separate from source; tests can override this.
    override = os.environ.get("GESTURELLER_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "Gestureller"
    return Path.home() / ".gestureller"
