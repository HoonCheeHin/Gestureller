# MODULE: Short desktop feedback and hold-progress popups without stealing focus.
from __future__ import annotations

import tkinter as tk
from time import monotonic

from . import ui_theme as theme


NO_HAND_TEXT = "No hand detected"
NO_HAND_DELAY_SECONDS = 0.8
_TRANSPARENT = "#010203"


class CommandToast:

    def __init__(self, parent: tk.Misc, *, opacity: int = 100) -> None:
        # The color-keyed foreground stays opaque above the blended background.
        self.background_window = self._make_window(parent, theme.BORDER)
        self.set_opacity(opacity)
        shell = tk.Frame(self.background_window, bg=theme.HEADER, bd=0)
        shell.pack(fill="both", expand=True, padx=3, pady=3)
        tk.Frame(shell, bg=theme.HEADER_HIGHLIGHT, height=2).pack(fill="x", padx=4, pady=(2, 0))
        tk.Frame(shell, bg=theme.SHADOW, height=3).pack(side="bottom", fill="x", padx=4, pady=(0, 2))
        self.window = self._make_window(parent, _TRANSPARENT)
        self.window.attributes("-transparentcolor", _TRANSPARENT)
        self.canvas = tk.Canvas(self.window, bg=_TRANSPARENT, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        font = ("Segoe UI", 15, "bold")
        self._shadow = self.canvas.create_text(0, 0, font=font, justify="center", fill="#000000")
        self._message = self.canvas.create_text(0, 0, font=font, justify="center", fill=theme.TEXT)
        self._timer = None
        self._progress_active = False
        self._progress_key: tuple[str, bool, int] | None = None
        self._hand_missing_since: float | None = None
        self._showing_no_hand = False

    @staticmethod
    def _make_window(parent: tk.Misc, color: str) -> tk.Toplevel:
        window = tk.Toplevel(parent, bg=color)
        window.withdraw()
        window.overrideredirect(True)
        window.attributes("-topmost", True)
        return window

    def set_opacity(self, percent: int) -> None:
        if type(percent) is not int or not 30 <= percent <= 100:
            raise ValueError("Message background opacity must be an integer from 30 to 100")
        self.background_window.attributes("-alpha", percent / 100)

    def show(self, text: str) -> None:
        self._showing_no_hand = False
        self._progress_active = False
        self._progress_key = None
        if self._timer is not None:
            self.window.after_cancel(self._timer)
            self._timer = None
        self._render(text)
        self._timer = self.window.after(2400, self.hide)

    def set_hand_missing(self, missing: bool) -> None:
        """Keep a passive warning visible after sustained loss of both hands."""
        if not missing:
            self._hand_missing_since = None
            if self._showing_no_hand:
                self.hide()
            return
        now = monotonic()
        if self._hand_missing_since is None:
            self._hand_missing_since = now
        elif (now - self._hand_missing_since >= NO_HAND_DELAY_SECONDS
              and self._timer is None and not self._showing_no_hand):
            self._render(NO_HAND_TEXT)
            self._showing_no_hand = True

    def _render(self, text: str) -> None:
        import win32api
        import win32con
        import win32gui

        monitor = win32api.MonitorFromPoint(win32gui.GetCursorPos(), win32con.MONITOR_DEFAULTTONEAREST)
        left, top, right, bottom = win32api.GetMonitorInfo(monitor)["Work"]
        wrap = min(420, max(1, right-left-54))
        for item in (self._shadow, self._message):
            self.canvas.itemconfigure(item, text=f"Gestureller\n{text}", width=wrap)
        x1, y1, x2, y2 = self.canvas.bbox(self._message)
        width = min(max(340, x2-x1+54), right-left)
        height = max(76, y2-y1+36)
        x, y = left+(right-left-width)//2, top+16
        self.canvas.coords(self._shadow, width/2+1, height/2+2)
        self.canvas.coords(self._message, width/2, height/2)
        # Raise the foreground last so text stays above its background.
        for window in (self.background_window, self.window):
            window.geometry(f"{width}x{height}{x:+d}{y:+d}")
            window.update_idletasks()
            handle = win32gui.GetAncestor(window.winfo_id(), win32con.GA_ROOT)
            style = win32gui.GetWindowLong(handle, win32con.GWL_EXSTYLE)
            win32gui.SetWindowLong(handle, win32con.GWL_EXSTYLE,
                                  style | win32con.WS_EX_NOACTIVATE | win32con.WS_EX_TOOLWINDOW
                                  | win32con.WS_EX_TRANSPARENT | win32con.WS_EX_LAYERED)
            window.deiconify()
            win32gui.SetWindowPos(handle, win32con.HWND_TOPMOST, x, y, width, height,
                                 win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW)
            if window is self.background_window:
                alpha = int(float(window.attributes("-alpha")) * 255)
                win32gui.SetLayeredWindowAttributes(handle, 0, alpha, win32con.LWA_ALPHA)
            window.update_idletasks()
            win32gui.RedrawWindow(handle, None, None,
                                 win32con.RDW_INVALIDATE | win32con.RDW_ALLCHILDREN | win32con.RDW_UPDATENOW)

    def show_progress(self, progress: float | None, *, resume: bool = False, command: str = "pause") -> None:
        # Display recognition hold progress, distinct from a successful OS action.
        if progress is None:
            if self._progress_active:
                self.hide()
            return
        percent = min(100, max(0, int(progress * 10) * 10))
        key = (command, resume, percent)
        if self._progress_active and self._progress_key == key:
            return
        action = "resume" if resume else "pause"
        self.show(f"Hold for Backspace: {percent}%\nIndex LEFT; thumb UP; other fingers folded"
                  if command == "backspace" else
                  f"Hold index + little finger up to {action}: {percent}%\nMiddle + ring folded; thumb away")
        self._progress_active = True
        self._progress_key = key

    def hide(self) -> None:
        if self._timer is not None:
            self.window.after_cancel(self._timer)
        self.window.withdraw()
        self.background_window.withdraw()
        self._timer = None
        self._progress_active = False
        self._progress_key = None
        self._showing_no_hand = False

    def destroy(self) -> None:
        if self._timer is not None:
            self.window.after_cancel(self._timer)
        self.window.destroy()
        self.background_window.destroy()
