# MODULE: System-tray Show/Stop/Quit menu and tracking status.
"""Tray callbacks only enqueue actions; Tk widgets stay on the main thread."""
from __future__ import annotations

from typing import Callable
from PIL import Image, ImageDraw


class SystemTray:
    def __init__(self, callback: Callable[[str], None]) -> None:
        self.callback = callback
        self._icon = None

    def show(self) -> None:
        # EXTEND: Add tray menu items here, but enqueue action names for ui.py to
        # handle on Tk's thread. Never manipulate Tk from a tray callback.
        if self._icon:
            return
        import pystray
        image = Image.new("RGBA", (64, 64), (15, 23, 42, 255))
        draw = ImageDraw.Draw(image)
        draw.ellipse((10, 10, 54, 54), outline=(96, 165, 250), width=6)
        draw.ellipse((26, 26, 38, 38), fill=(134, 239, 172))
        def item(label: str, action: str, default: bool = False):
            return pystray.MenuItem(label, lambda icon, menu_item: self.callback(action), default=default)
        icon = pystray.Icon("Gestureller", image, "Gestureller — tracking idle",
                            pystray.Menu(item("Show Gestureller", "show", True),
                                         item("Stop tracking & writing", "stop"), item("Quit", "quit")))
        icon.run_detached()
        self._icon = icon

    def set_tracking(self, active: bool) -> None:
        if self._icon:
            self._icon.title = "Gestureller — tracking " + ("active" if active else "idle")

    def close(self) -> None:
        if self._icon:
            self._icon.stop()
            self._icon = None

    def set_paused(self, paused: bool) -> None:
        if self._icon:
            self._icon.title = "Gestureller — tracking " + ("paused (camera on)" if paused else "active")
