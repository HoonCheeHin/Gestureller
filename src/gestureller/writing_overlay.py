# MODULE: Desktop handwriting display and gesture-operated toolbar hit testing.
# Keep this overlay click-through/non-activating so it cannot steal typing focus.
from __future__ import annotations

import tkinter as tk
from typing import Callable

from .handwriting import InkSnapshot
from . import ui_theme as theme


TOOLBAR_HEIGHT = 165
# EXTEND: NEW TOOLBAR CONTROL - add bounds here, a label in _draw_toolbar,
# availability rules in _can_use if needed, and a route in ui._overlay_action.
# Drawing and hit testing must continue to share control_bounds().
CONTROLS = {
    "insert": (20, 62, 140, 104),
    "next": (150, 62, 270, 104),
    "clear": (280, 62, 400, 104),
    "exit": (410, 62, 530, 104),
    "undo": (540, 62, 660, 104),
    "stop": (670, 62, 790, 104),
    "space": (20, 110, 140, 152),
    "enter": (150, 110, 270, 152),
    "backspace": (280, 110, 400, 152),
}


def control_bounds(width: int) -> dict[str, tuple[float, float, float, float]]:
    """Fit the writing toolbar on narrower monitors without changing its actions."""
    scale = min(1.0, max(0.4, width / 810))
    return {name: (left * scale, top, right * scale, bottom)
            for name, (left, top, right, bottom) in CONTROLS.items()}


def control_at(x: float, y: float, width: int = 810) -> str | None:
    # Convert a pen/cursor position into a toolbar action; do not inject input.
    return next((name for name, (left, top, right, bottom) in control_bounds(width).items()
                 if left <= x <= right and top <= y <= bottom), None)


class WritingOverlay:
    """Transparent, non-activating desktop ink; gestures operate its toolbar."""

    def __init__(self, parent: tk.Misc, on_action: Callable[[str], None], *, opacity: int = 60) -> None:
        # Only this small background window is alpha-blended. The separate
        # colour-keyed foreground keeps text, buttons and handwriting opaque.
        self.panel_window = tk.Toplevel(parent)
        self.panel_window.withdraw()
        self.panel_window.overrideredirect(True)
        self.panel_window.configure(bg=theme.SIDEBAR)
        self.panel_window.attributes("-topmost", True)
        self.set_opacity(opacity)
        self.window = tk.Toplevel(parent)
        self.window.withdraw()
        self.window.overrideredirect(True)
        self.window.configure(bg="#010203")
        self.window.attributes("-transparentcolor", "#010203")
        self.window.attributes("-topmost", True)
        self.canvas = tk.Canvas(self.window, bg="#010203", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.on_action = on_action
        self.visible = False
        self.choices: list[str] = []
        self.choice_index = 0
        self.status = "Write below this bar, then lift the pen to recognize"
        self.insert_enabled = False
        self.has_ink = False
        self._revision = -1
        self._held = False
        self._width = 0

    def set_opacity(self, percent: int) -> None:
        # Fade only panel background layers; keep strokes and text readable.
        if type(percent) is not int or not 30 <= percent <= 100:
            raise ValueError("Writing panel opacity must be an integer from 30 to 100")
        self.opacity = percent
        self.panel_window.attributes("-alpha", percent/100)

    @staticmethod
    def _show_noactivate(window: tk.Toplevel, bounds: tuple[int, int, int, int]) -> int:
        import win32con
        import win32gui

        left, top, width, height = bounds
        window.geometry(f"{width}x{height}{left:+d}{top:+d}")
        window.update_idletasks()
        handle = win32gui.GetAncestor(window.winfo_id(), 2)
        style = win32gui.GetWindowLong(handle, win32con.GWL_EXSTYLE)
        win32gui.SetWindowLong(handle, win32con.GWL_EXSTYLE,
                              style | win32con.WS_EX_LAYERED | win32con.WS_EX_TRANSPARENT
                              | win32con.WS_EX_NOACTIVATE | win32con.WS_EX_TOOLWINDOW)
        window.deiconify()
        win32gui.SetWindowPos(handle, win32con.HWND_TOPMOST, left, top, width, height,
                             win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW)
        return handle

    def show(self, bounds: tuple[int, int, int, int]) -> None:
        # Position the overlay on the writing target's monitor without activation.
        left, top, width, height = bounds
        self._width = width
        self.panel_hwnd = self._show_noactivate(self.panel_window, (left, top, width, TOOLBAR_HEIGHT))
        # Foreground is raised last, above the translucent panel.
        self.hwnd = self._show_noactivate(self.window, bounds)
        self.visible = True
        self._held = False
        self._revision = -1
        self._draw_toolbar()

    def hide(self) -> None:
        self.window.withdraw()
        self.panel_window.withdraw()
        self.visible = False
        self._held = False

    def set_status(self, text: str) -> None:
        self.status = text
        if self.visible:
            self._draw_toolbar()

    def set_choices(self, choices: list[str]) -> None:
        self.choices = choices
        self.choice_index = 0
        self.insert_enabled = bool(choices)
        self._draw_toolbar()

    def set_insert_enabled(self, enabled: bool) -> None:
        if enabled != self.insert_enabled:
            self.insert_enabled = enabled
            self._draw_toolbar()

    def selected_text(self) -> str:
        return self.choices[self.choice_index] if self.choices else ""

    def next_choice(self) -> None:
        if self.choices:
            self.choice_index = (self.choice_index + 1) % len(self.choices)
            self._draw_toolbar()

    def update(self, ink: InkSnapshot, cursor: tuple[float, float] | None, pen_down: bool) -> None:
        # Redraw changed strokes/cursor and accept one toolbar action per pen press.
        if not self.visible:
            return
        if ink.revision != self._revision:
            had_ink = self.has_ink
            self.has_ink = bool(ink.strokes)
            if had_ink != self.has_ink:
                self._draw_toolbar()
            self._revision = ink.revision
            self.canvas.delete("ink")
            for stroke in ink.strokes:
                if len(stroke) > 1:
                    self.canvas.create_line(*[value for point in stroke for value in point],
                                            fill=theme.SUCCESS, width=4, capstyle="round", tags="ink")
                elif stroke:
                    x, y = stroke[0]
                    self.canvas.create_oval(x-2, y-2, x+2, y+2, fill=theme.SUCCESS,
                                            outline="", tags="ink")
        self.canvas.delete("cursor")
        if cursor is not None:
            x, y = cursor
            self.canvas.create_oval(x-8, y-8, x+8, y+8,
                                    outline=theme.SUCCESS if pen_down else theme.TEXT,
                                    width=2, tags="cursor")
            if pen_down and not self._held:
                action = control_at(x, y, getattr(self, "_width", 810))
                if action and self._can_use(action):
                    self.on_action(action)
        self._held = pen_down

    def _can_use(self, action: str) -> bool:
        # Pending/unrecognized ink blocks insertion; Backspace edits typed text.
        if action == "insert":
            return self.insert_enabled
        if action in ("space", "enter"):
            return self.insert_enabled or not self.has_ink
        return True

    def _readable_text(self, x: int, y: int, *, fill: str, **options) -> None:
        # An opaque shadow keeps labels legible even over a light application
        # with the panel at its minimum opacity. Ink is on neither alpha layer.
        self.canvas.create_text(x+1, y+1, fill="#000000", **options)
        self.canvas.create_text(x, y, fill=fill, **options)

    def _draw_toolbar(self) -> None:
        # Visual labels/gesture hints belong here; execution stays in the UI router.
        self.canvas.delete("toolbar")
        self.canvas.create_line(0, 1, max(self._width, 810), 1,
                                fill=theme.ACCENT, width=2, tags="toolbar")
        text = self.selected_text()
        limit = max(16, min(55, (self._width - 60) // 10))
        title = f"Ready to insert: {text[:limit]}" if text else "Gestureller · Writing"
        self._readable_text(20, 20, anchor="w", fill=theme.TEXT,
                            font=("Segoe UI Semibold", 16), text=title, tags="toolbar")
        self._readable_text(20, 45, anchor="w", fill=theme.MUTED, font=("Segoe UI", 10),
                            text=self.status[:90], width=min(510, max(240, self._width - 40)),
                            tags="toolbar")
        if self._width >= 1150:
            theme.rounded_panel(self.canvas, (802, 8, self._width-8, 134), fill=theme.SIDEBAR)
            self._readable_text(810, 18, anchor="nw", width=self._width-830,
                                    text="WRITE  Thumb + index; keep ring or little finger straight\n"
                                         "LIFT  Separate fingers, then pause to recognize\n"
                                         "USE  Middle: insert · Ring: word + space · Thumb up: Enter\n"
                                         "BACKSPACE  Finger gun LEFT; hold 0.6s (typed text only)\n"
                                         "NEXT CHOICE  Aim at the button + index pinch",
                                    fill=theme.SUCCESS, font=("Segoe UI", 11), tags="toolbar")
        for action, bounds in control_bounds(self._width).items():
            enabled = self._can_use(action)
            color = (theme.DANGER if action == "stop" else
                     theme.PRIMARY if action in ("insert", "next") and enabled else
                     theme.SURFACE_RAISED if enabled else theme.SURFACE)
            theme.rounded_panel(self.canvas, bounds, fill=color, width=3)
            left, top, right, bottom = bounds
            self.canvas.create_line(left+10, top+4, right-10, top+4,
                                    fill=theme.HIGHLIGHT if enabled else theme.SURFACE_HOVER,
                                    tags="toolbar")
            self.canvas.create_line(left+10, bottom-4, right-10, bottom-4,
                                    fill=theme.SHADOW, width=2, tags="toolbar")
            self.canvas.create_text((bounds[0]+bounds[2])/2, (bounds[1]+bounds[3])/2,
                                    text={"insert": "Insert Text\nThumb + middle", "next": "Next Choice\nAim + index pinch",
                                          "clear": "Clear Ink\nHold V 1 sec", "exit": "Exit Writing\nThumb + pinky",
                                          "undo": "Undo Stroke/Clear\nAim + index pinch",
                                          "stop": "Stop Tracking\nAim + index pinch",
                                          "space": "Word + Space\nThumb + ring",
                                          "enter": "Enter\nThumb up 0.6s",
                                          "backspace": "Backspace\nGun LEFT 0.6s"}[action],
                                    fill=theme.TEXT if enabled else theme.MUTED,
                                    font=("Segoe UI", 8 if self._width < 810 else 9), tags="toolbar")

    def destroy(self) -> None:
        self.window.destroy()
        self.panel_window.destroy()
