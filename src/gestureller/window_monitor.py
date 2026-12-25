# MODULE: Observe foreground applications on an independent polling thread.
# Matching rules remain in profiles.ProfileManager.select_for_application.
from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Callable


@dataclass(frozen=True, slots=True)
class ActiveWindow:
    executable: str = ""
    title: str = ""
    observed_at: float = 0.0


def get_active_window() -> ActiveWindow:
    # Read foreground executable/title; cache process name until the PID changes.
    try:
        import psutil
        import win32gui
        import win32process

        handle = win32gui.GetForegroundWindow()
        _, process_id = win32process.GetWindowThreadProcessId(handle)
        if getattr(get_active_window, "_process_id", None) != process_id:
            get_active_window._executable = psutil.Process(process_id).name()
            get_active_window._process_id = process_id
        executable = get_active_window._executable
        title = win32gui.GetWindowText(handle)
        return ActiveWindow(executable=executable, title=title, observed_at=time.perf_counter())
    except Exception:
        return ActiveWindow()


class WindowMonitor:
    """Foreground polling runs independently of slow camera capture/detection."""
    def __init__(self, select: Callable[[str, str], str], interval: float = 0.02) -> None:
        self._select = select
        self.interval = interval
        self.current: tuple[str, float] = (select("", ""), time.perf_counter())
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="gestureller-window", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)

    def _run(self) -> None:
        # Re-evaluate matches even when focus is unchanged, so profile edits apply.
        # The polling interval is not a guaranteed end-to-end profile-switch time.
        previous = ("", "")
        observed = time.perf_counter()
        while not self._stop.is_set():
            window = get_active_window()
            identity = window.executable, window.title
            changed = identity != previous
            if changed:
                observed = window.observed_at or time.perf_counter()
                previous = identity
            # Re-evaluate even without a window change: edits may change associations.
            selected = self._select(*identity)
            if not changed and selected != self.current[0]:
                observed = time.perf_counter()
            self.current = selected, observed
            self._stop.wait(self.interval)
