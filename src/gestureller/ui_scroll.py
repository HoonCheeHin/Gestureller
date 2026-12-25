# MODULE: App-panel wheel routing; unrelated to gesture-generated OS scrolling.
"""One wheel route per window; nested panels never share a wheel event."""
from __future__ import annotations

import sys
import tkinter as tk

import customtkinter as ctk


class _WheelRouter:
    def __init__(self, root):
        self.root = root
        self.panels = {}
        self.bindings = {sequence: root.bind(sequence, self.route, add="+")
                         for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>")}

    def remove(self, panel):
        # Destroying the last panel removes only this router's window bindings.
        self.panels.pop(str(panel._parent_frame), None)
        if not self.panels:
            for sequence, binding in self.bindings.items():
                self.root.unbind(sequence, binding)
            del self.root._gestureller_wheel_router

    def route(self, event):
        # Find the deepest panel under the pointer, including native CTk children.
        # Consume boundary events so the same wheel event cannot scroll a parent.
        widget = event.widget
        try:


            if event.x_root >= 0 and event.y_root >= 0:
                widget = self.root.winfo_containing(event.x_root, event.y_root)
            while widget is not None:
                panel = self.panels.get(str(widget))
                if panel is not None:
                    delta = getattr(event, "delta", 0)
                    if getattr(event, "num", None) in (4, 5):
                        units = -1 if event.num == 4 else 1
                    else:
                        units = -int(delta if sys.platform == "darwin" else delta / 6)
                    view = (panel._parent_canvas.xview if panel._orientation == "horizontal"
                            or event.state & 1 else panel._parent_canvas.yview)
                    view("scroll", units, "units")
                    # Consume even at a boundary. Never chain to an ancestor.
                    return "break"
                widget = widget.master
        except (tk.TclError, AttributeError):
            return None
        return None


class ScrollableFrame(ctk.CTkScrollableFrame):
    # EXTEND: Use this class for new scrollable pages/nested guides. Do not add
    # another global bind_all wheel callback that would scroll multiple panels.
    def __init__(self, *args, **kwargs):
        self._installing_ctk_bindings = True
        super().__init__(*args, **kwargs)
        self._installing_ctk_bindings = False


        self._scrollbar._canvas.unbind("<MouseWheel>")
        root = self.winfo_toplevel()
        if not hasattr(root, "_gestureller_wheel_router"):
            root._gestureller_wheel_router = _WheelRouter(root)
        self._wheel_router = root._gestureller_wheel_router
        self._wheel_router.panels[str(self._parent_frame)] = self
        self.bind("<Destroy>", self._wheel_destroyed, add="+")

    def bind_all(self, sequence=None, func=None, add=None):


        if self._installing_ctk_bindings and sequence in (
                "<MouseWheel>", "<KeyPress-Shift_L>", "<KeyPress-Shift_R>",
                "<KeyRelease-Shift_L>", "<KeyRelease-Shift_R>"):
            return None
        return super().bind_all(sequence, func, add)

    def _wheel_destroyed(self, event):
        if event.widget is self:
            self._wheel_router.remove(self)
