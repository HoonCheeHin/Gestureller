# MODULE: Shared colours, borders and static drawing helpers.
# EXTEND: Edit these tokens for a visual restyle; layouts/actions stay in ui.py.
"""Shared visual tokens for the desktop window and handwriting overlay."""

BACKGROUND = "#202c36"
SIDEBAR = "#293e4b"
SURFACE = "#304957"
SURFACE_RAISED = "#3d5a6b"
SURFACE_HOVER = "#4b6d80"
BORDER = "#111e28"
TEXT = "#f4f8fc"
MUTED = "#bfced9"
ACCENT = "#91dcf1"
PRIMARY = "#176786"
PRIMARY_HOVER = "#217b9a"
SUCCESS = "#62e1b5"
WARNING = "#ffd16f"
DANGER = "#ab3547"
DANGER_HOVER = "#c13d51"
HEADER = "#285e86"
HEADER_HIGHLIGHT = "#79b9e5"
HIGHLIGHT = "#87a9bc"
SHADOW = "#122430"
DISABLED = "#899eac"
TEAL = "#097669"
TEAL_HOVER = "#118675"
RADIUS = 12
OUTLINE = 3


def install() -> None:
    # Apply existing CTk theme values in memory before creating app widgets.
    """Configure CTk's existing theme in memory, including native CTk dialogs."""
    import customtkinter as ctk

    ctk.set_default_color_theme("blue")
    tokens = ctk.ThemeManager.theme
    overrides = {
        "CTk": {"fg_color": BACKGROUND},
        "CTkToplevel": {"fg_color": BACKGROUND},
        "CTkFrame": {"corner_radius": RADIUS, "border_width": 0,
                     "fg_color": SURFACE, "top_fg_color": SURFACE_RAISED, "border_color": BORDER},
        "CTkButton": {"corner_radius": 10, "border_width": OUTLINE, "border_color": BORDER,
                      "fg_color": PRIMARY, "hover_color": PRIMARY_HOVER,
                      "text_color": TEXT, "text_color_disabled": DISABLED},
        "CTkLabel": {"text_color": TEXT},
        "CTkEntry": {"corner_radius": 9, "border_width": 2, "border_color": BORDER,
                     "fg_color": BACKGROUND, "text_color": TEXT, "placeholder_text_color": MUTED},
        "CTkOptionMenu": {"corner_radius": 9, "fg_color": SURFACE_RAISED,
                          "button_color": PRIMARY, "button_hover_color": PRIMARY_HOVER,
                          "text_color": TEXT, "text_color_disabled": DISABLED},
        "CTkCheckBox": {"corner_radius": 6, "border_width": 3, "border_color": HIGHLIGHT,
                        "fg_color": TEAL, "hover_color": TEAL_HOVER, "text_color": TEXT,
                        "text_color_disabled": DISABLED, "checkmark_color": TEXT},
        "CTkSlider": {"fg_color": SHADOW, "progress_color": PRIMARY,
                      "button_color": ACCENT, "button_hover_color": HEADER_HIGHLIGHT},
        "CTkScrollbar": {"button_color": SURFACE_HOVER, "button_hover_color": HIGHLIGHT},
        "CTkScrollableFrame": {"label_fg_color": HEADER},
        "DropdownMenu": {"fg_color": SIDEBAR, "hover_color": PRIMARY, "text_color": TEXT},
    }
    for widget, values in overrides.items():
        tokens[widget].update(values)
    tokens["CTkFont"].update(family="Segoe UI", size=13)


def rounded_panel(canvas, bounds, *, fill: str, outline: str = BORDER,
                  radius: int = 9, width: int = 2, tags: str = "toolbar") -> None:
    """Small static vector surface; no bitmap assets, timers or hit-test changes."""
    left, top, right, bottom = bounds
    radius = min(radius, (right-left)/2, (bottom-top)/2)
    canvas.create_polygon(
        left+radius, top, right-radius, top, right, top, right, top+radius,
        right, bottom-radius, right, bottom, right-radius, bottom,
        left+radius, bottom, left, bottom, left, bottom-radius, left, top+radius,
        left, top, smooth=True, splinesteps=12, fill=fill, outline=outline, width=width, tags=tags)


def section_status_color(status: str) -> str:
    # Map calibration section states to the existing status palette.
    return {"active": ACCENT, "complete": SUCCESS}.get(status, MUTED)
