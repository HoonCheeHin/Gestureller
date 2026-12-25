# MODULE: Optional sign-in registration and transactional Settings persistence.
"""Opt-in, current-user Windows sign-in launch (never enables camera automatically)."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "Gestureller"


def launch_command(data_dir: Path) -> str:
    # Build the source/packaged --minimized command with the correct data folder.
    if getattr(sys, "frozen", False):
        command = [sys.executable]
    else:
        python = Path(sys.executable)
        pythonw = python.with_name("pythonw.exe")
        runner = Path(__file__).resolve().parents[2] / "run.py"
        command = [str(pythonw if pythonw.exists() else python), str(runner)]
    result = subprocess.list2cmdline(command + ["--minimized", "--data-dir", str(data_dir.resolve())])
    if len(result) > 260:
        raise ValueError("Startup command exceeds Windows' 260-character limit. Move the application to a shorter path.")
    return result


def read_startup() -> str | None:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, VALUE_NAME)[0]
    except FileNotFoundError:
        return None


def write_startup(command: str | None) -> None:
    # Change only Gestureller's current-user Run entry; None disables startup.
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if command is None:
            try:
                winreg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass
        else:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, command)


def save_settings(profiles, settings) -> None:
    # Validate settings and roll back sign-in registration if JSON saving fails.
    """Rollback startup registration when persisting preferences fails."""
    settings.validate()
    if settings.start_on_boot == profiles.config.settings.start_on_boot:
        profiles.update_settings(settings)
        return
    previous = read_startup()
    command = launch_command(profiles.path.parent) if settings.start_on_boot else None
    write_startup(command)
    try:
        profiles.update_settings(settings)
    except (ValueError, OSError) as exc:
        try:
            write_startup(previous)
        except OSError as rollback:
            raise OSError(f"Settings were not saved; restoring startup also failed: {rollback}. Check Windows Startup Apps.") from exc
        raise
