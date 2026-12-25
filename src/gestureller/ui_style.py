# MODULE: Raised button drawing and visual hover/press/focus decoration.
# EXTEND: Shared button appearance belongs here; preserve CTk command semantics.
"""Presentation-only CTk controls. Commands and CTk activation stay unchanged."""
from __future__ import annotations

import customtkinter as ctk

from . import ui_theme as theme


class RaisedButton(ctk.CTkButton):
    """A static bevel with event-driven pressed/focus decoration."""

    def __init__(self, master, **kwargs):
        self._visual_pressed = False
        self._visual_focus = False
        kwargs.setdefault("height", 34)
        kwargs.setdefault("font", ("Segoe UI", 13, "bold"))
        super().__init__(master, **kwargs)
        self.bind("<ButtonPress-1>", self._press_decoration, add="+")
        self.bind("<ButtonRelease-1>", self._release_decoration, add="+")
        self.bind("<Leave>", self._release_decoration, add="+")
        self.bind("<FocusIn>", self._focus_decoration, add="+")
        self.bind("<FocusOut>", self._blur_decoration, add="+")

    def _press_decoration(self, _event=None):
        self._visual_pressed = self.cget("state") != "disabled"
        self._draw()

    def _release_decoration(self, _event=None):
        self._visual_pressed = False
        self._draw()

    def _focus_decoration(self, _event=None):
        self._visual_focus = True
        self._draw()

    def _blur_decoration(self, _event=None):
        self._visual_focus = False
        self._draw()

    def _draw(self, no_color_updates=False):
        # Draw static bevels after CTk's normal button rendering; no animation loop.
        super()._draw(no_color_updates)
        self._canvas.delete("style_bevel")
        width = self._apply_widget_scaling(self._current_width)
        height = self._apply_widget_scaling(self._current_height)
        inset = self._apply_widget_scaling(10)
        edge = self._apply_widget_scaling(4)
        disabled = self._state == "disabled"
        top = theme.SHADOW if self._visual_pressed else theme.HIGHLIGHT
        bottom = theme.HIGHLIGHT if self._visual_pressed else theme.SHADOW

        if disabled:
            top, bottom = theme.SURFACE_HOVER, theme.SHADOW
        self._canvas.create_line(inset, edge, width-inset, edge, fill=top,
                                 width=1, tags="style_bevel")
        self._canvas.create_line(inset, height-edge, width-inset, height-edge,
                                 fill=bottom, width=2, tags="style_bevel")
        if self._visual_focus and not disabled:
            self._canvas.create_rectangle(2, 2, width-2, height-2, outline=theme.ACCENT,
                                          width=2, dash=(3, 2), tags="style_bevel")
