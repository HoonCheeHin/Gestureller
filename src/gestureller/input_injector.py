# MODULE: Windows mouse/key output through ctypes and SendInput.
# Keep gesture detection outside this module; callers authorize accepted actions.
from __future__ import annotations

import ctypes
import platform
from ctypes import wintypes


class InputInjectionError(RuntimeError):
    pass


MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
WHEEL_DELTA = 120


if platform.system() == "Windows":
    ULONG_PTR = wintypes.WPARAM

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("union",)
        _fields_ = [("type", wintypes.DWORD), ("union", _INPUTUNION)]


class InputInjector:
    # EXTEND: NEW WINDOWS OPERATION - add a reusable method beside existing
    # mouse/key methods and route it through _send for error checking.
    # Also register a profile action in config/schema/UI and engine._dispatch.
    """Minimal Windows SendInput wrapper that verifies every injected event."""

    def __init__(self) -> None:
        if platform.system() != "Windows":
            raise OSError("Gestureller input injection is supported only on Windows")
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
        self._user32.SendInput.restype = wintypes.UINT
        self._dragging = False
        self._right_dragging = False

    def screen_size(self) -> tuple[int, int]:
        # Return the primary desktop dimensions used for absolute mouse mapping.
        return self._user32.GetSystemMetrics(0), self._user32.GetSystemMetrics(1)

    def move_mouse(self, x: int, y: int) -> None:
        # Clamp screen pixels and convert them to Windows' 0..65535 coordinates.
        width, height = self.screen_size()
        dx = round(max(0, min(width - 1, x)) * 65535 / max(1, width - 1))
        dy = round(max(0, min(height - 1, y)) * 65535 / max(1, height - 1))
        self._send_mouse(dx=dx, dy=dy, flags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE)

    def left_click(self) -> None:
        self._click(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)

    def right_click(self) -> None:
        self._click(MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP)

    def _click(self, down: int, up: int) -> None:
        # Send a press/release pair; attempt release if Windows accepts only part.
        events = [INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(0, 0, 0, flag, 0, 0))
                  for flag in (down, up)]
        try:
            self._send(events)
        except InputInjectionError:
            # A partial batch may have pressed the button. Try to release it
            # even when Windows rejected the click as a whole.
            try:
                self._send_mouse(flags=up)
            except InputInjectionError:
                pass
            raise

    def set_dragging(self, active: bool) -> None:
        # Keep left-button state across frames; release ends the drag.
        if active == self._dragging:
            return
        self._send_mouse(flags=MOUSEEVENTF_LEFTDOWN if active else MOUSEEVENTF_LEFTUP)
        self._dragging = active

    def set_right_dragging(self, active: bool) -> None:
        # Right-button drag has its own state and cleanup path.
        if active == self._right_dragging:
            return
        self._send_mouse(flags=MOUSEEVENTF_RIGHTDOWN if active else MOUSEEVENTF_RIGHTUP)
        self._right_dragging = active

    def scroll(self, amount: int) -> None:
        # Signed wheel ticks: positive up, negative down; pixels depend on the app.
        self._send_mouse(data=amount * WHEEL_DELTA, flags=MOUSEEVENTF_WHEEL)

    def hotkey(self, *virtual_keys: int) -> None:
        # Press a key combination, release in reverse order, recover on failure.
        if not virtual_keys:
            return
        inputs = [INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(vk, 0, 0, 0, 0)) for vk in virtual_keys]
        inputs.extend(
            INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, 0))
            for vk in reversed(virtual_keys)
        )
        try:
            self._send(inputs)
        except InputInjectionError:
            # Partial SendInput success must not leave a shortcut modifier held.
            releases = [INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, 0))
                        for vk in reversed(virtual_keys)]
            try:
                self._send(releases)
            except InputInjectionError:
                pass
            raise

    def release_all(self) -> None:
        # Safety cleanup shared by Stop, tracking loss and mode/profile changes.
        if self._dragging:
            self.set_dragging(False)
        if getattr(self, "_right_dragging", False):
            self.set_right_dragging(False)

    def type_text(self, text: str) -> None:
        # Inject Unicode text; focus/session checks happen before this call.
        """Insert Unicode text without changing the user's clipboard."""
        encoded = text.encode("utf-16-le")
        for offset in range(0, len(encoded), 2):
            unit = int.from_bytes(encoded[offset:offset + 2], "little")
            self._send([
                INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(0, unit, KEYEVENTF_UNICODE, 0, 0)),
                INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0)),
            ])

    def _send_mouse(self, dx: int = 0, dy: int = 0, data: int = 0, flags: int = 0) -> None:
        self._send([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx, dy, data, flags, 0, 0))])

    def _send(self, inputs: list[INPUT]) -> None:
        # Central native boundary: reject partial/failed SendInput operations.
        array = (INPUT * len(inputs))(*inputs)
        # SendInput can fail without setting a useful last error. Clear a
        # value left by an earlier Windows call before reporting this one.
        ctypes.set_last_error(0)
        inserted = self._user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT))
        if inserted != len(inputs):
            error = ctypes.get_last_error()
            detail = f"error {error}" if error else "no Windows error code"
            raise InputInjectionError(
                f"Windows accepted {inserted}/{len(inputs)} input events ({detail}). "
                "Input may be blocked by another app or by Windows permissions."
            )


VK_LEFT = 0x25
VK_RIGHT = 0x27
VK_RETURN = 0x0D
VK_SPACE = 0x20
VK_ALT = 0x12
VK_BACK = 0x08
