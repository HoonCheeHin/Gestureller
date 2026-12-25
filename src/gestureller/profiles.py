# MODULE: Local JSON persistence and application/profile matching.
# Model fields and validation live in config.py; this file commits valid changes.
from __future__ import annotations

import json
import os
import re
import tempfile
from copy import deepcopy
from pathlib import Path

from .config import AppConfig, GestureProfile, TrackingSettings, app_data_dir


class ProfileManager:
    """Validated, atomic local JSON profile storage."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = (path or app_data_dir() / "profiles.json").resolve()
        self.config = AppConfig.default()

    def load_profiles(self) -> AppConfig:
        # Reject duplicate keys, non-finite numbers and invalid migrated models.
        if not self.path.exists():
            self.save_profiles()
            return self.config
        try:
            def reject_constant(value: str):
                raise ValueError(f"Non-finite JSON number is not allowed: {value}")
            def unique_object(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError(f"Duplicate JSON field: {key}")
                    result[key] = value
                return result
            payload = json.loads(self.path.read_text(encoding="utf-8"), parse_constant=reject_constant,
                                 object_pairs_hook=unique_object)
            self.config = AppConfig.from_dict(payload)
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError(f"Could not load profile configuration: {exc}") from exc
        return self.config

    def save_profiles(self, config: AppConfig | None = None) -> None:
        # Validate first, write a temporary file, then atomically replace JSON.
        # A failed save must not destroy the previous working configuration.
        config = config or self.config
        config.validate()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        encoded = json.dumps(config.to_dict(), indent=2, allow_nan=False) + "\n"
        handle, temporary_name = tempfile.mkstemp(
            prefix="profiles-", suffix=".tmp", dir=self.path.parent, text=True
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_name, self.path)
        except Exception:
            try:
                os.unlink(temporary_name)
            except OSError:
                pass
            raise

    def get_active_profile(self) -> GestureProfile:
        return self.config.profiles[self.config.active_profile]

    def _commit(self, candidate: AppConfig) -> None:
        # Commit to disk BEFORE swapping live state, keeping failed edits isolated.
        self.save_profiles(candidate)
        self.config = candidate

    def update_settings(self, settings: TrackingSettings) -> None:
        candidate = deepcopy(self.config)
        candidate.settings = deepcopy(settings)
        self._commit(candidate)

    def update_profile(self, profile: GestureProfile) -> None:
        # Apply a validated copy so editing one profile does not mutate others.
        if profile.name not in self.config.profiles:
            raise ValueError("This profile no longer exists. Choose another profile.")
        candidate = deepcopy(self.config)
        candidate.profiles[profile.name] = deepcopy(profile)
        self._commit(candidate)

    def restore_profile(self, profile: GestureProfile) -> None:
        if profile.name in self.config.profiles:
            raise ValueError("That profile name is already in use. Rename it before restoring.")
        candidate = deepcopy(self.config)
        candidate.profiles[profile.name] = deepcopy(profile)
        self._commit(candidate)

    def set_active_profile(self, name: str) -> None:
        if name not in self.config.profiles:
            raise KeyError(name)
        candidate = deepcopy(self.config)
        candidate.active_profile = name
        self._commit(candidate)

    def create_profile(self, name: str) -> GestureProfile:
        name = self._clean_name(name)
        if name in self.config.profiles:
            raise ValueError("a profile with that name already exists")
        profile = GestureProfile(name=name)
        candidate = deepcopy(self.config)
        candidate.profiles[name] = profile
        self._commit(candidate)
        return profile

    def create_rhythm_profile(self) -> GestureProfile:
        base = "Rhythm Game"
        name = base
        suffix = 2
        while name in self.config.profiles:
            name = f"{base} {suffix}"
            suffix += 1
        profile = GestureProfile(name=name, rhythm_mode=True)
        candidate = deepcopy(self.config)
        candidate.profiles[name] = profile
        self._commit(candidate)
        return profile

    def rename_profile(self, old_name: str, new_name: str) -> None:
        new_name = self._clean_name(new_name)
        if old_name not in self.config.profiles:
            raise KeyError(old_name)
        if new_name != old_name and new_name in self.config.profiles:
            raise ValueError("a profile with that name already exists")
        candidate = deepcopy(self.config)
        profile = candidate.profiles.pop(old_name)
        profile.name = new_name
        candidate.profiles[new_name] = profile
        if candidate.active_profile == old_name:
            candidate.active_profile = new_name
        self._commit(candidate)

    def delete_profile(self, name: str) -> None:
        if name not in self.config.profiles:
            raise KeyError(name)
        if len(self.config.profiles) == 1:
            raise ValueError("the last profile cannot be deleted")
        candidate = deepcopy(self.config)
        del candidate.profiles[name]
        if candidate.active_profile == name:
            candidate.active_profile = next(iter(candidate.profiles))
        self._commit(candidate)

    def select_for_application(self, executable: str, title: str = "") -> str:
        # EXTEND: Application matching rules belong here. Executable names match
        # exactly; other tokens match title fragments. Preserve first-match order
        # and explicit rhythm mode; new gesture recognition does not belong here.
        config = self.config
        # Explicitly choosing rhythm play must keep working in a browser game
        # even when the general Web Browsing profile matches the same process.
        if config.profiles[config.active_profile].rhythm_mode:
            return config.active_profile
        for name, profile in config.profiles.items():
            if any((token.casefold() == Path(executable).name.casefold() if token.casefold().endswith(".exe")
                    else token.casefold() in title.casefold()) for token in profile.app_match):
                return name
        return config.active_profile

    @staticmethod
    def _clean_name(name: str) -> str:
        value = re.sub(r"\s+", " ", name).strip()
        if not value or len(value) > 64 or any(ord(char) < 32 for char in value):
            raise ValueError("profile name must contain 1-64 printable characters")
        return value
