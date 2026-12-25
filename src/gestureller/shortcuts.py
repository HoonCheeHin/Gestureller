# MODULE: Validate supported shortcut strings and convert them to Windows key IDs.
from __future__ import annotations


# EXTEND: Add supported named keys here and test valid/invalid combinations.
# Accept key combinations only; shortcut strings are never scripts or commands.
MODIFIERS = {"CTRL": 0x11, "ALT": 0x12, "SHIFT": 0x10, "WIN": 0x5B}
KEYS = {"TAB": 0x09, "ENTER": 0x0D, "ESC": 0x1B, "SPACE": 0x20,
        "BACKSPACE": 0x08, "DELETE": 0x2E, "HOME": 0x24, "END": 0x23,
        "PAGEUP": 0x21, "PAGEDOWN": 0x22, "LEFT": 0x25, "UP": 0x26,
        "RIGHT": 0x27, "DOWN": 0x28}
KEYS.update({chr(value): value for value in range(ord("A"), ord("Z")+1)})
KEYS.update({str(value): ord(str(value)) for value in range(10)})
KEYS.update({f"F{value}": 0x6F+value for value in range(1, 25)})


def parse_shortcut(text: str) -> tuple[int, ...]:
    # Return ordered modifier/key codes, rejecting ambiguous/unsupported syntax.
    if not isinstance(text, str) or len(text) > 80:
        raise ValueError("Shortcut must be text, for example Ctrl+Shift+C.")
    tokens = [token.strip().upper() for token in text.split("+")]
    aliases = {"CONTROL": "CTRL", "WINDOWS": "WIN", "ESCAPE": "ESC", "RETURN": "ENTER"}
    tokens = [aliases.get(token, token) for token in tokens]
    if not tokens or any(not token for token in tokens) or len(set(tokens)) != len(tokens):
        raise ValueError("Use a shortcut such as Ctrl+C, Alt+Tab or F5, with no repeated keys.")
    if tokens[-1] not in KEYS or any(token not in MODIFIERS for token in tokens[:-1]):
        raise ValueError("Use Ctrl/Alt/Shift/Win followed by one letter, digit, function key or named key.")
    return tuple(MODIFIERS[token] for token in tokens[:-1]) + (KEYS[tokens[-1]],)


def validate_action(action: str) -> bool:
    # Validate the shortcut: action form used by config/profile validation.
    if not isinstance(action, str):
        return False
    if action.startswith("shortcut:"):
        parse_shortcut(action.removeprefix("shortcut:"))
        return True
    return False
