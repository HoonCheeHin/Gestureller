# MODULE: Main-thread desktop interface, page layouts and user button actions.
# CODE MAP: _build_* draws pages; _poll_* consumes worker results; _save_*
# validates staged edits. Gesture recognition itself stays in gestures.py.
from __future__ import annotations

from tkinter import messagebox, filedialog, Canvas
from concurrent.futures import ThreadPoolExecutor
import time
import queue
import threading
from pathlib import Path
from copy import deepcopy

import customtkinter as ctk
from PIL import Image

from .config import ACTIONS, GESTURES, TrackingSettings
from .diagnostics import system_information
from .startup import save_settings
from .tray import SystemTray
from .engine import EngineSnapshot, TrackingEngine, WritingAction
from .profiles import ProfileManager
from .handwriting import recognize_handwriting
from .input_injector import InputInjector, VK_BACK, VK_RETURN, VK_SPACE
from .writing_overlay import WritingOverlay
from .command_toast import CommandToast, NO_HAND_TEXT
from .shortcuts import parse_shortcut
from .calibration import CalibrationSession
from .vision import CameraHandler, GestureDetector
from .engine import windows_double_click_seconds
from . import ui_theme as theme
from .ui_style import RaisedButton
from .ui_scroll import ScrollableFrame


# EXTEND: Add readable labels for new config.GESTURES/config.ACTIONS keys.
# Changing a label changes presentation only; identifiers remain stable in JSON.
LABELS = {
    "pinch": "Thumb + index fingertips (desktop)",
    "middle_pinch": "Thumb + middle pinch",
    "two_finger_up": "Index finger forward tap",
    "two_finger_down": "Two-finger swipe up",
    "thumb_up": "Thumb up (hold 0.6s)",
    "thumb_left": "Thumb left (hold 0.6s)",
    "thumb_right": "Thumb right (hold 0.6s)",
    "left_click": "Left click",
    "right_click": "Right click",
    "scroll_up": "Scroll up",
    "scroll_down": "Scroll down",
    "previous": "Previous",
    "next": "Next",
    "enter": "Enter",
    "back": "Browser Back",
    "forward": "Browser Forward",
    "none": "No action",
}


def action_label(action: str) -> str:
    return action.removeprefix("shortcut:") if action.startswith("shortcut:") else LABELS.get(action, action)


_OPACITY_SETTINGS = {"writing_panel_opacity", "message_background_opacity"}
_STEPPED_SETTINGS = _OPACITY_SETTINGS | {"scroll_amount"}


def setting_value_label(key: str, value: float) -> str:
    if key in _OPACITY_SETTINGS:
        return f"{round(value)}%"
    if key == "scroll_amount":
        ticks = round(value)
        return f"{ticks} wheel tick{'s' if ticks != 1 else ''}"
    return f"{value:.2f}"


def _writing_input_ready(app, session: int | None = None) -> bool:
    """Reject stale overlays/actions using the capture worker's current state."""
    engine = app.engine
    return (app._tracking_requested and not engine.paused
            and not getattr(engine, "pause_confirming", False)
            and not getattr(engine, "backspace_confirming", False)
            and getattr(engine, "writing_active", True)
            and app.overlay.visible
            and (session is None or session == getattr(engine, "writing_session", None)))


# EXTEND: Keep first-use instructions and Dashboard reminders in sync with any
# gesture change, including hold duration and release/rearm requirements.
QUICK_START = (
    ("1 / 3   Start and move", "Press Start Tracking. Either hand can aim with its index finger. Both hands can issue gestures together: one points or writes while the other can click, scroll, or use writing commands. Move the pointing hand out of view to switch it."),
    ("2 / 3   Click, scroll and pause", "Aim with your index fingertip. Pinch thumb + index fingertips, then release for a left click; pinch twice quickly to double-click, or hold to drag. Pinch thumb + middle and release to right-click, or hold to right drag. Release either hold to drop. Scroll up: index up → push toward camera. Scroll down: fist → two fingers → swipe up. Pause/resume: index + pinky straight, middle/ring folded, thumb away; hold 1s."),
    ("3 / 3   Write instead of typing", "Focus a text field. Hold thumb + pinky for 1 second, other fingers straight. Backspace in either mode: index LEFT, thumb UP, other fingers folded; hold 0.6s."),
)


class _DashboardPreview(ctk.CTkLabel):
    def _update_image(self):
        # CTk leaves the native label's previous photo attached on image=None.
        # Clear it before that photo is freed during Stop/restart and resizing.
        if self._image is None:
            self._label.configure(image="")
        else:
            super()._update_image()


class GesturellerApp(ctk.CTk):
    # Owns Tk windows; background workers communicate through queues/futures.
    def __init__(self, profiles: ProfileManager) -> None:
        super().__init__()
        ctk.set_appearance_mode("dark")
        theme.install()
        self.configure(fg_color=theme.BACKGROUND)
        self.profiles = profiles
        self.engine = TrackingEngine(profiles)
        self._recognition_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="handwriting")
        self._recognition_future = None
        self._requested_revision = -1
        self._recognized_revision = -1
        self._cleared_ink = None
        self._deleted_profile = None
        self.overlay = WritingOverlay(self, self._overlay_action, opacity=profiles.config.settings.writing_panel_opacity)
        self.toast = CommandToast(self, opacity=profiles.config.settings.message_background_opacity)
        self._tracking_requested = False
        self._paused = False
        self._tray_actions: queue.Queue[str] = queue.Queue()
        self.tray = SystemTray(self._tray_actions.put_nowait)
        self.title("Gestureller")
        self.geometry("1220x800")
        self.minsize(980, 650)
        self.protocol("WM_DELETE_WINDOW", self._on_window_close)
        self._camera_image: ctk.CTkImage | None = None
        self._awaiting_settings_preview = False
        self._preview_error: str | None = None
        self._current_page = "dashboard"
        self._quick_start_step = 0
        self._calibration: CalibrationSession | None = None
        self._calibration_stop = threading.Event()
        self._calibration_thread: threading.Thread | None = None
        self._calibration_frames: queue.Queue = queue.Queue(maxsize=2)
        self._calibration_resume = False
        self._calibration_profile = ""
        self._build_shell()
        self.bind("<Escape>", lambda event: self._stop_tracking() if self._tracking_requested else None)
        self._show_page("dashboard")
        self._poll_job = self.after(40, self._poll_engine)

    def _build_shell(self) -> None:
        # EXTEND: NEW PAGE - add its navigation entry and pages[] builder here.
        # Retain the shared Stop control and unsaved-edit checks in _show_page.
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        sidebar = ctk.CTkFrame(self, width=190, corner_radius=0, fg_color=theme.SIDEBAR,
                               border_width=3, border_color=theme.BORDER)
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.grid_propagate(False)
        brand = ctk.CTkFrame(sidebar, fg_color="transparent")
        brand.pack(fill="x", padx=16, pady=(24, 28))
        ctk.CTkLabel(brand, text="G", width=36, height=36, corner_radius=11,
                     fg_color=theme.PRIMARY, text_color=theme.TEXT,
                     font=ctk.CTkFont(size=21, weight="bold")).pack(side="left")
        ctk.CTkLabel(brand, text="Gestureller", font=ctk.CTkFont(size=19, weight="bold"),
                     text_color=theme.TEXT).pack(side="left", padx=(10, 0))
        ctk.CTkLabel(sidebar, text="WORKSPACE", anchor="w", text_color=theme.MUTED,
                     font=ctk.CTkFont(size=11, weight="bold")).pack(fill="x", padx=22, pady=(0, 8))
        self.nav_buttons = {}
        for key, text in (("dashboard", "Dashboard"), ("profiles", "Profiles"),
                          ("calibration", "Auto Calibrate"), ("settings", "Settings")):
            button = RaisedButton(
                sidebar,
                text=text,
                anchor="w",
                height=44,
                fg_color="transparent",
                hover_color=theme.SURFACE_HOVER,
                corner_radius=10,
                command=lambda page=key: self._show_page(page),
            )
            button.pack(fill="x", padx=12, pady=3)
            self.nav_buttons[key] = button
        self.sidebar_stop = RaisedButton(sidebar, text="Stop Tracking", height=40, state="disabled",
                                         fg_color=theme.SURFACE_RAISED, hover_color=theme.DANGER_HOVER,
                                         command=self._stop_tracking)
        self.sidebar_stop.pack(fill="x", padx=12, pady=8)
        self.sidebar_status = ctk.CTkLabel(sidebar, text="● System idle", text_color=theme.MUTED)
        self.sidebar_status.pack(side="bottom", padx=18, pady=22, anchor="w")

        self.content = ctk.CTkFrame(self, fg_color="transparent")
        self.content.grid(row=0, column=1, sticky="nsew", padx=24, pady=(22, 16))
        self.content.grid_columnconfigure(0, weight=1)
        self.content.grid_rowconfigure(0, weight=1)
        self.pages: dict[str, ctk.CTkFrame] = {}
        self.pages["dashboard"] = self._build_dashboard()
        self.pages["profiles"] = self._build_profiles()
        self.pages["calibration"] = self._build_calibration()
        self.pages["settings"] = self._build_settings()
        self.feedback = ctk.CTkLabel(self.content, text="Ready to start tracking", anchor="w",
                                    text_color=theme.MUTED, fg_color=theme.SIDEBAR,
                                    corner_radius=9, height=32, padx=12, wraplength=850)
        self.feedback.grid(row=1, column=0, sticky="ew", pady=(10, 0))

    def _feedback(self, text: str, error: bool = False) -> None:
        # Send human-readable status to both the app footer and desktop toast.
        self.feedback.configure(text=text, text_color="#fca5a5" if error else theme.SUCCESS)
        self.toast.show(text)

    def _page(self) -> ctk.CTkFrame:
        frame = ctk.CTkFrame(self.content, fg_color="transparent")
        frame.grid(row=0, column=0, sticky="nsew")
        return frame

    def _title(self, parent: ctk.CTkFrame, title: str, subtitle: str, *, compact: bool = False) -> None:
        bar = ctk.CTkFrame(parent, fg_color=theme.HEADER, border_width=3,
                          border_color=theme.BORDER, corner_radius=12, height=52)
        bar.pack(fill="x", pady=(0, 2))
        ctk.CTkFrame(bar, fg_color=theme.HEADER_HIGHLIGHT, corner_radius=0, border_width=0,
                     height=2).place(relx=.025, y=5, relwidth=.95)
        ctk.CTkFrame(bar, fg_color=theme.SHADOW, corner_radius=0, border_width=0,
                     height=2).place(relx=.025, rely=1, y=-6, relwidth=.95)
        ctk.CTkLabel(bar, text=title, font=ctk.CTkFont(family="Segoe UI", size=25, weight="bold"),
                     text_color=theme.TEXT, anchor="w").pack(
                         side="left" if compact else "top", fill="x", padx=16, pady=7)
        subtitle_label = ctk.CTkLabel(bar if compact else parent, text=subtitle,
                                     text_color=theme.TEXT if compact else theme.MUTED,
                                     font=ctk.CTkFont(size=13))
        if compact:
            subtitle_label.pack(side="left", padx=(0, 12))
        else:
            subtitle_label.pack(anchor="w", pady=(2, 10))

    def _build_dashboard(self) -> ctk.CTkFrame:
        # LAYOUT: Fixed controls/status/metrics surround a scrolling camera and
        # secondary controls; the nested Gesture Guide owns its own wheel input.
        wrapper = self._page()
        wrapper.grid_columnconfigure(0, weight=1)
        wrapper.grid_rowconfigure(3, weight=1)
        header = ctk.CTkFrame(wrapper, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 2))
        self._title(header, "Dashboard", "Your camera, gestures, and tracking controls in one place", compact=True)
        tracking_controls = ctk.CTkFrame(header, fg_color="transparent")
        self.tracking_controls = tracking_controls
        tracking_controls.pack(fill="x", pady=(0, 2))
        self.start_button = RaisedButton(
            tracking_controls, text="Start Tracking", width=150, height=42,
            fg_color=theme.TEAL, hover_color=theme.TEAL_HOVER, command=self._start_tracking)
        self.start_button.pack(side="left", padx=(0, 8))
        self.stop_button = RaisedButton(
            tracking_controls, text="Stop Tracking", width=150, height=42,
            fg_color=theme.SURFACE_RAISED, hover_color=theme.DANGER_HOVER,
            state="disabled", command=self._stop_tracking)
        self.stop_button.pack(side="left")
        ctk.CTkLabel(tracking_controls, text="Stop closes the camera and releases held buttons.",
                     text_color=theme.MUTED, anchor="w").pack(side="left", padx=16)
        page = ScrollableFrame(wrapper, fg_color="transparent")
        page.grid(row=3, column=0, sticky="nsew")
        self.dashboard_scroll = page
        self._quick_start_frame = ctk.CTkFrame(page, fg_color=theme.SURFACE_RAISED,
                                               border_width=3, border_color=theme.BORDER)
        quick_heading = ctk.CTkFrame(self._quick_start_frame, fg_color="transparent")
        quick_heading.pack(fill="x", padx=14, pady=(8, 0))
        self._quick_start_title = ctk.CTkLabel(quick_heading, anchor="w",
                                             font=ctk.CTkFont(size=15, weight="bold"))
        self._quick_start_title.pack(side="left", fill="x", expand=True)
        self._quick_start_body = ctk.CTkLabel(self._quick_start_frame, anchor="w", justify="left",
                                               wraplength=680, text_color=theme.TEXT)
        self._quick_start_body.pack(fill="x", padx=14, pady=(4, 10))
        quick_actions = ctk.CTkFrame(quick_heading, fg_color="transparent")
        quick_actions.pack(side="right", padx=(8, 0))
        self._quick_start_next = RaisedButton(quick_actions, text="Next", width=80,
                                             fg_color=theme.PRIMARY, hover_color=theme.PRIMARY_HOVER,
                                             command=self._next_quick_start)
        self._quick_start_next.pack(side="right")
        self._quick_start_skip = RaisedButton(
            quick_actions, text="Skip guide", width=90, fg_color="transparent",
            hover_color=theme.SURFACE_HOVER, command=self._dismiss_quick_start)
        self._quick_start_skip.pack(side="right", padx=(0, 8))
        self._update_quick_start()
        if not self.profiles.config.settings.quick_start_seen:
            self._quick_start_frame.pack(fill="x", pady=(0, 12))
        status_row = ctk.CTkFrame(wrapper, fg_color="transparent")
        self._dashboard_status = status_row
        status_row.grid(row=1, column=0, sticky="ew", pady=(0, 4))
        self.tracking_badge = ctk.CTkLabel(status_row, text="● Tracking off", text_color=theme.MUTED,
                                           fg_color=theme.SURFACE, corner_radius=8, width=130)
        self.tracking_badge.pack(side="left")
        self.camera_badge = ctk.CTkLabel(status_row, text="Camera disconnected", text_color=theme.MUTED,
                                         fg_color=theme.SURFACE, corner_radius=8, width=165)
        self.camera_badge.pack(side="left", padx=8)
        self.profile_badge = ctk.CTkLabel(status_row, text=f"Profile: {self.profiles.config.active_profile}",
                                          text_color=theme.TEXT)
        self.profile_badge.pack(side="right")

        camera_card = ctk.CTkFrame(page, fg_color=theme.SURFACE,
                                   border_width=3, border_color=theme.BORDER, height=284)
        self._dashboard_camera_card = camera_card
        camera_card.pack(fill="x")
        camera_card.pack_propagate(False)
        shortcuts = ScrollableFrame(camera_card, width=230, label_text="Gesture guide",
                                           fg_color=theme.SURFACE_RAISED)
        self.gesture_guide_scroll = shortcuts
        shortcuts.pack(side="right", fill="y", padx=(0, 8), pady=8)
        ctk.CTkLabel(shortcuts, text="CLICKS & DRAGS", anchor="w",
                     font=ctk.CTkFont(size=12, weight="bold"),
                     text_color=theme.ACCENT).pack(fill="x", padx=8, pady=(8, 0))
        self._shortcut_clicks = ctk.CTkLabel(shortcuts, justify="left", anchor="w", wraplength=200,
                                             text_color=theme.TEXT)
        self._shortcut_clicks.pack(fill="x", padx=8, pady=(2, 10))
        for title, hint in (
            ("MOVE", "Point with either index finger. Both hands can issue commands; one hand aims the shared cursor."),
            ("SCROLL / PROFILE ACTIONS", "Swipe up or tap forward."),
            ("PAUSE / RESUME", "Index + pinky straight; middle/ring folded; thumb away from fingertips. Hold 1s, release before repeating. Camera stays on."),
            ("ENTER / BROWSER", "Fold four fingers. Thumb up: Enter. Thumb left/right: Back/Forward. Hold 0.6s, relax before repeating. Directions follow the preview."),
            ("BACKSPACE / BOTH MODES", "Finger gun: index LEFT, thumb UP, other fingers folded. Hold 0.6s, then release. Left follows the preview."),
            ("OPEN / CLOSE WRITING", "Thumb + pinky, hold 1s. Other three fingers straight."),
        ):
            ctk.CTkLabel(shortcuts, text=title, anchor="w", font=ctk.CTkFont(size=12, weight="bold"),
                         text_color=theme.ACCENT).pack(fill="x", padx=8, pady=(8, 2))
            hint_label = ctk.CTkLabel(shortcuts, text=hint, anchor="w", justify="left", wraplength=200,
                                      text_color=theme.MUTED)
            hint_label.pack(fill="x", padx=8)
            if title == "SCROLL / PROFILE ACTIONS":
                self._shortcut_swipes = hint_label
            elif title == "ENTER / BROWSER":
                self._shortcut_navigation = hint_label
        ctk.CTkLabel(shortcuts, text="Release between pinches.\nA fist never clicks.", justify="left",
                     text_color=theme.MUTED, wraplength=200).pack(fill="x", padx=8, pady=8)
        self._refresh_click_hints(self.profiles.config.active_profile)
        preview_area = ctk.CTkFrame(camera_card, fg_color="transparent", width=1, height=1)
        preview_area.pack(side="left", fill="both", expand=True)
        preview_area.pack_propagate(False)
        self.coach_hint = ctk.CTkLabel(wrapper, text="Next: press Start Tracking", text_color=theme.ACCENT,
                                      wraplength=680)
        self.coach_hint.grid(row=2, column=0, sticky="ew", pady=(0, 4))
        self.camera_view = _DashboardPreview(
            preview_area,
            text="Camera preview\n\nPress Start Tracking to turn on your webcam",
            text_color=theme.MUTED,
            fg_color=theme.BACKGROUND,
            corner_radius=10,
            font=ctk.CTkFont(size=17),
            width=1, height=1,
        )
        self.camera_view.pack(fill="both", expand=True, padx=12, pady=12)

        telemetry = ctk.CTkFrame(wrapper, fg_color="transparent")
        self.telemetry = telemetry
        telemetry.grid(row=4, column=0, sticky="ew", pady=(4, 0))
        telemetry.grid_columnconfigure(0, weight=2, uniform="dashboard_metrics")
        telemetry.grid_columnconfigure((1, 2), weight=1, uniform="dashboard_metrics")
        self.gesture_value = self._metric(telemetry, 0, "Detected gesture", "No hand")
        self.fps_value = self._metric(telemetry, 1, "Frame rate", "0.0 FPS")
        self.latency_value = self._metric(telemetry, 2, "Processing latency", "0.0 ms")
        writing_controls = ctk.CTkFrame(page, fg_color="transparent")
        self.writing_controls = writing_controls
        writing_controls.pack(fill="x", pady=(14, 0))
        RaisedButton(writing_controls, text="Undo Handwriting", width=150, height=40,
                      fg_color=theme.SURFACE_RAISED, hover_color=theme.SURFACE_HOVER,
                      command=self._undo_handwriting).pack(side="left", padx=(0, 8))
        RaisedButton(
            writing_controls,
            text="Clear Handwriting",
            width=150,
            height=40,
            fg_color=theme.SURFACE_RAISED,
            hover_color=theme.SURFACE_HOVER,
            command=self._clear_handwriting,
        ).pack(side="left")
        ctk.CTkLabel(page, text="Pause/resume: index + pinky straight, middle/ring folded, thumb away; hold 1s. Stop closes the camera.",
                     text_color=theme.MUTED, wraplength=700).pack(pady=(10, 0))
        self._update_metrics_visibility()
        page._parent_canvas.bind("<Configure>", self._resize_dashboard_panels, add="+")
        self.camera_view.bind("<Configure>", self._resize_dashboard_panels, add="+")
        self._quick_start_frame.bind("<Configure>", self._resize_dashboard_panels, add="+")
        wrapper.bind("<Map>", self._resize_dashboard_panels, add="+")
        return wrapper

    def _resize_dashboard_panels(self, _event=None) -> None:
        """Only the presentation viewport changes; camera capture stays untouched."""
        if self._current_page != "dashboard":
            return
        canvas = self.dashboard_scroll._parent_canvas
        width = max(1, round(self.dashboard_scroll._reverse_widget_scaling(canvas.winfo_width())))
        height = max(1, round(self.dashboard_scroll._reverse_widget_scaling(canvas.winfo_height())))
        for label, wrap in ((self._quick_start_body, max(100, width-44)),
                            (self.coach_hint, max(100, width-20)),
                            (self.gesture_value, max(100, width//2-32))):
            if label.cget("wraplength") != wrap:
                label.configure(wraplength=wrap)
        quick_height = (round(self._quick_start_frame._reverse_widget_scaling(
            self._quick_start_frame.winfo_reqheight())) + 12
            if self._quick_start_frame.winfo_manager() else 0)
        # Normally a 220-260px preview. The first-use guide gets room at the
        # minimum window size, with status/metrics pinned outside this canvas.
        card_height = min(284, max(100, height-quick_height-4))
        if self._dashboard_camera_card.cget("height") != card_height:
            self._dashboard_camera_card.configure(height=card_height)
        if self._camera_image is not None and self.camera_view.cget("image") is not None:
            self._fit_dashboard_image(self._camera_image.cget("light_image"))

    def _fit_dashboard_image(self, image: Image.Image) -> None:
        # DISPLAY ONLY: Contain the complete frame in logical pixels; this does
        # not reduce capture resolution or change cursor/detection coordinates.
        preview = self.camera_view
        width = max(1, round(preview._reverse_widget_scaling(preview.winfo_width()))-8)
        height = max(1, round(preview._reverse_widget_scaling(preview.winfo_height()))-8)
        ratio = min(width/image.width, height/image.height)
        size = (max(1, round(image.width*ratio)), max(1, round(image.height*ratio)))
        if (self._camera_image is None
                or self._camera_image.cget("light_image").size != image.size):
            self._camera_image = ctk.CTkImage(light_image=image, dark_image=image, size=size)
        else:
            if (self._camera_image.cget("light_image") is image
                    and self._camera_image.cget("size") == size):
                return
            self._camera_image.configure(light_image=image, dark_image=image, size=size)
        preview.configure(image=self._camera_image, text="")

    def _update_metrics_visibility(self) -> None:
        # Honour the saved telemetry preference without moving the camera logic.
        if self.profiles.config.settings.show_debug_overlay:
            self.telemetry.grid()
        else:
            self.telemetry.grid_remove()

    def _refresh_click_hints(self, name: str) -> None:
        # Derive reminders from this profile's actual mappings, including rhythm.
        profile = self.profiles.config.profiles[name]
        if profile.rhythm_mode:
            self._shortcut_clicks.configure(
                text="Rhythm mode\nPreview left → left mouse\nPreview right → right mouse\n\n"
                     "Open once, then pinch thumb + index for each note. Release between notes; hold for long notes.")
            self._shortcut_swipes.configure(text="Keep one hand on each side of the preview. Both hands can play together.")
            self._shortcut_navigation.configure(text="Pause/resume: index + pinky straight, middle/ring folded; hold 1s.")
            return
        index = action_label(profile.mappings.get("pinch", "none"))
        middle = action_label(profile.mappings.get("middle_pinch", "none"))
        index_hint = ("Pinch thumb + index tips\nRelease: left click\nTwice: double click\nHold, move, release: left drag"
                      if profile.mappings.get("pinch") == "left_click"
                      else f"Pinch thumb + index tips → {index}")
        middle_hint = ("Thumb + middle\nRelease: right click\nHold, move, release: right drag"
                       if profile.mappings.get("middle_pinch") == "right_click"
                       else f"Thumb + middle → {middle}")
        self._shortcut_clicks.configure(text=f"{index_hint}\n\n{middle_hint}")
        up = action_label(profile.mappings.get("two_finger_up", "none"))
        down = action_label(profile.mappings.get("two_finger_down", "none"))
        self._shortcut_swipes.configure(text=f"Only index up, thumb away → push toward camera: {up}\n"
                                       f"Fist → two fingers → swipe up: {down}\nPull back before the next tap.")
        self._shortcut_navigation.configure(text="\n".join(
            f"Thumb {direction} → {action_label(profile.mappings.get('thumb_'+direction, 'none'))}"
            for direction in ("up", "left", "right")) +
            "\nFold four fingers. Hold 0.6s, then relax before repeating. Directions follow preview.")

    def _update_quick_start(self) -> None:
        title, body = QUICK_START[self._quick_start_step]
        self._quick_start_title.configure(text=title)
        self._quick_start_body.configure(text=body)
        self._quick_start_next.configure(text="Got it" if self._quick_start_step == 2 else "Next")

    def _next_quick_start(self) -> None:
        if self._quick_start_step < 2:
            self._quick_start_step += 1
            self._update_quick_start()
        else:
            self._dismiss_quick_start()

    def _dismiss_quick_start(self) -> None:
        self._quick_start_frame.pack_forget()
        self.profiles.config.settings.quick_start_seen = True
        try:
            self.profiles.save_profiles()
        except (ValueError, OSError):
            self.toast.show("Quick Start closed; preference could not be saved")

    def _replay_quick_start(self) -> None:
        # Reopen the existing walkthrough; do not alter gesture/settings values.
        self._show_page("dashboard")
        self._quick_start_step = 0
        self._update_quick_start()
        self._quick_start_frame.pack(fill="x", pady=(0, 12), before=self._dashboard_camera_card)

    @staticmethod
    def _metric(parent: ctk.CTkFrame, column: int, title: str, initial: str) -> ctk.CTkLabel:
        card = ctk.CTkFrame(parent, fg_color=theme.SURFACE,
                            border_width=3, border_color=theme.BORDER)
        card.grid(row=0, column=column, sticky="nsew", padx=(0 if column == 0 else 6, 0))
        ctk.CTkLabel(card, text=title, text_color=theme.MUTED).pack(pady=(6, 0))
        value = ctk.CTkLabel(card, text=initial, text_color=theme.TEXT,
                             font=ctk.CTkFont(size=17, weight="bold"))
        value.pack(fill="x", padx=8, pady=(0, 6))
        return value

    def _build_profiles(self) -> ctk.CTkFrame:
        # Draw the editor for mappings, application matches and profile actions.
        page = self._page()
        self._title(page, "Profiles", "Choose how your gestures work in each app")
        toolbar = ctk.CTkFrame(page, fg_color=theme.SURFACE,
                               border_width=3, border_color=theme.BORDER)
        toolbar.pack(fill="x", pady=(0, 12))
        first_row = ctk.CTkFrame(toolbar, fg_color="transparent")
        first_row.pack(fill="x", padx=12, pady=(10, 4))
        second_row = ctk.CTkFrame(toolbar, fg_color="transparent")
        second_row.pack(fill="x", padx=12, pady=(4, 10))
        self.profile_selector = ctk.CTkOptionMenu(first_row, values=list(self.profiles.config.profiles),
                                                 width=190,
                                                 command=self._select_profile_editor)
        self.profile_selector.set(self.profiles.config.active_profile)
        self.profile_selector.pack(side="left")
        RaisedButton(first_row, text="Use Profile", width=105, height=36,
                      fg_color=theme.PRIMARY, hover_color=theme.PRIMARY_HOVER,
                      command=self._load_profile_editor).pack(side="left", padx=(8, 0))
        RaisedButton(first_row, text="New Profile", width=110, height=36,
                      command=self._new_profile).pack(side="left", padx=(8, 0))
        RaisedButton(first_row, text="New Rhythm", width=110, height=36,
                      command=self._new_rhythm_profile).pack(side="left", padx=(8, 0))
        RaisedButton(second_row, text="Auto Calibrate", width=130, height=34,
                      fg_color=theme.SURFACE_RAISED, hover_color=theme.SURFACE_HOVER,
                      command=lambda: self._show_page("calibration")).pack(side="left")
        RaisedButton(second_row, text="Rename", width=90, height=34,
                      fg_color=theme.SURFACE_RAISED, hover_color=theme.SURFACE_HOVER,
                      command=self._rename_profile).pack(side="left", padx=(8, 0))
        RaisedButton(second_row, text="Delete", width=90, height=34,
                      fg_color=theme.DANGER, hover_color=theme.DANGER_HOVER,
                      command=self._delete_profile).pack(side="left", padx=(8, 0))
        self.mapping_frame = ScrollableFrame(page, label_text="Gesture mappings",
                                                    fg_color=theme.SURFACE, border_width=3,
                                                    border_color=theme.BORDER)
        self.mapping_frame.pack(fill="both", expand=True)
        self.mapping_vars: dict[str, ctk.StringVar] = {}
        self._render_mapping_rows()
        footer = ctk.CTkFrame(page, fg_color="transparent")
        footer.pack(fill="x", pady=(12, 0))
        self.undo_delete_button = RaisedButton(footer, text="Undo Delete", state="disabled",
                                               fg_color=theme.SURFACE_RAISED,
                                               hover_color=theme.SURFACE_HOVER,
                                               command=self._undo_profile_delete)
        self.undo_delete_button.pack(side="left")
        self.profile_discard_button = RaisedButton(
            footer, text="Discard Changes", fg_color=theme.SURFACE_RAISED,
            hover_color=theme.SURFACE_HOVER, command=self._discard_profile_changes)
        self.profile_discard_button.pack(side="right", padx=(8, 0))
        self.profile_save_button = RaisedButton(
            footer, text="Save Profile", fg_color=theme.PRIMARY,
            hover_color=theme.PRIMARY_HOVER, command=self._save_profile)
        self.profile_save_button.pack(side="right")
        return page

    def _render_mapping_rows(self) -> None:
        # EXTEND: Profile rows come from config.GESTURES/ACTIONS. Register new
        # identifiers and LABELS there rather than duplicating controls by hand.
        for child in self.mapping_frame.winfo_children():
            child.destroy()
        self.mapping_vars.clear()
        self.shortcut_vars: dict[str, ctk.StringVar] = {}
        self.shortcut_buttons: dict[str, RaisedButton] = {}
        self._previous_mapping_labels: dict[str, str] = {}
        name = self.profile_selector.get()
        profile = self.profiles.config.profiles.get(name) or self.profiles.get_active_profile()
        self._editing_profile = profile.name
        self.app_match_var = ctk.StringVar(value="; ".join(profile.app_match))
        ctk.CTkLabel(self.mapping_frame, text="Use automatically in these apps", anchor="w",
                     text_color=theme.TEXT, font=ctk.CTkFont(size=14, weight="bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=16, pady=(12, 2))
        ctk.CTkEntry(self.mapping_frame, textvariable=self.app_match_var,
                     placeholder_text="chrome.exe; My Presentation").grid(row=1, column=0, sticky="ew", padx=16)
        RaisedButton(self.mapping_frame, text="Browse .exe", width=110, command=self._browse_application).grid(
            row=1, column=1, padx=12)
        ctk.CTkLabel(self.mapping_frame, text="Separate apps with ;  •  .exe names match exact apps; other text matches window titles.\n"
                    "Apps without a match use your selected profile.", justify="left",
                    text_color=theme.MUTED, wraplength=630).grid(row=2, column=0, columnspan=2, sticky="w", padx=16, pady=8)
        self.rhythm_mode_var = ctk.BooleanVar(value=profile.rhythm_mode)
        ctk.CTkCheckBox(self.mapping_frame, text="Rhythm mode: instant mouse buttons",
                        variable=self.rhythm_mode_var).grid(row=3, column=0, columnspan=2,
                                                            sticky="w", padx=16, pady=(8, 2))
        ctk.CTkLabel(self.mapping_frame,
                     text="Preview left = left mouse; preview right = right mouse. Open once, then pinch thumb + index\n"
                          "to press immediately. Release between beats; hold for long notes. Desktop mappings below are ignored in this mode.",
                     justify="left", text_color=theme.MUTED, wraplength=630).grid(
            row=4, column=0, columnspan=2, sticky="w", padx=16, pady=(2, 12))
        ctk.CTkLabel(self.mapping_frame, text="DESKTOP GESTURES", text_color=theme.ACCENT,
                     font=ctk.CTkFont(size=12, weight="bold")).grid(
            row=5, column=0, sticky="w", padx=16, pady=(12, 8))
        ctk.CTkLabel(self.mapping_frame, text="ACTION", text_color=theme.MUTED,
                     font=ctk.CTkFont(size=11, weight="bold")).grid(row=6, column=1, padx=8, sticky="w")
        for row, gesture in enumerate(GESTURES):
            ctk.CTkLabel(self.mapping_frame, text=LABELS[gesture], text_color=theme.TEXT,
                         anchor="w").grid(
                row=row+7, column=0, sticky="ew", padx=16, pady=9
            )
            action = profile.mappings.get(gesture, "none")
            custom = action.startswith("shortcut:")
            variable = ctk.StringVar(value="Keyboard shortcut" if custom else LABELS[action])
            self.mapping_vars[gesture] = variable
            self._previous_mapping_labels[gesture] = variable.get()
            shortcut = ctk.StringVar(value=action.removeprefix("shortcut:") if custom else "")
            self.shortcut_vars[gesture] = shortcut
            action_cell = ctk.CTkFrame(self.mapping_frame, fg_color="transparent")
            action_cell.grid(row=row+7, column=1, sticky="w", padx=8, pady=9)
            menu = ctk.CTkOptionMenu(
                action_cell,
                variable=variable,
                values=[LABELS[action] for action in ACTIONS] + ["Keyboard shortcut"],
                command=lambda label, key=gesture: self._mapping_action_changed(key, label),
                dynamic_resizing=False,
                width=190,
            )
            menu.pack(side="left")
            button = RaisedButton(action_cell, text=f"Edit {shortcut.get()}", width=115,
                                   command=lambda key=gesture: self._edit_shortcut(key))
            self.shortcut_buttons[gesture] = button
            if custom:
                button.pack(side="left", padx=(8, 0))
        self.mapping_frame.grid_columnconfigure(0, weight=1)

    def _mapping_action_changed(self, gesture: str, label: str) -> None:
        # Stage a dropdown selection; Save Profile commits it after validation.
        if label == "Keyboard shortcut":
            if not self._edit_shortcut(gesture):
                self.mapping_vars[gesture].set(self._previous_mapping_labels[gesture])
                return
            self.shortcut_buttons[gesture].pack(side="left", padx=(8, 0))
        else:
            self.shortcut_buttons[gesture].pack_forget()
        self._previous_mapping_labels[gesture] = label

    def _edit_shortcut(self, gesture: str) -> bool:
        # Validate a key combination before staging its shortcut: action string.
        current = self.shortcut_vars[gesture].get()
        prompt = "Enter a shortcut (for example, CTRL+C or ALT+TAB)"
        if current:
            prompt += f"\nCurrent: {current}"
        value = ctk.CTkInputDialog(text=prompt, title="Keyboard shortcut").get_input()
        if value is None:
            return False
        value = value.strip().upper()
        try:
            parse_shortcut(value)
        except ValueError as exc:
            messagebox.showerror("Invalid shortcut", str(exc))
            return False
        self.shortcut_vars[gesture].set(value)
        self.shortcut_buttons[gesture].configure(text=f"Edit {value}")
        return True

    def _browse_application(self) -> None:
        path = filedialog.askopenfilename(title="Choose an application", filetypes=[("Windows applications", "*.exe")])
        if path:
            values = self._editor_app_matches()
            name = Path(path).name
            if name.casefold() not in [value.casefold() for value in values]:
                values.append(name)
            self.app_match_var.set("; ".join(values))

    def _editor_app_matches(self) -> list[str]:
        return [value.strip() for value in self.app_match_var.get().split(";") if value.strip()]

    def _build_settings(self) -> ctk.CTkFrame:
        # EXTEND: NEW SETTING CONTROL - add its row/variable and readable units,
        # then update config.TrackingSettings validation and the JSON schema.
        # Check type conversion in _save_settings and Save/Revert/Reset behaviour.
        page = self._page()
        self._title(page, "Settings", "Fine-tune tracking, clicks, and camera behavior")
        frame = ScrollableFrame(page, fg_color=theme.SURFACE, border_width=3,
                                       border_color=theme.BORDER)
        self.settings_scroll = frame
        frame.pack(fill="both", expand=True)
        settings = self.profiles.config.settings
        self.setting_vars: dict[str, ctk.Variable] = {}
        self._setting_value_labels = {}
        rows = (
            ("cursor_smoothing", "Cursor smoothing", 0.05, 1.0, settings.cursor_smoothing),
            ("pinch_threshold", "Pinch threshold", 0.10, 0.90, settings.pinch_threshold),
            ("click_contact_threshold", "Click contact (higher = easier touch)", 0.08, 0.30, settings.click_contact_threshold),
            ("rhythm_pinch_threshold", "Rhythm pinch contact (lower = fingertips closer)", 0.14, 0.50, settings.rhythm_pinch_threshold),
            ("writing_pinch_threshold", "Writing contact threshold (lower = closer)", 0.05, 0.35, settings.writing_pinch_threshold),
            ("cursor_sensitivity", "Cursor sensitivity", 0.25, 1.50, settings.cursor_sensitivity),
            ("scroll_amount", "Scroll amount per gesture", 1, 10, settings.scroll_amount),
            ("writing_panel_opacity", "Writing panel opacity", 30, 100, settings.writing_panel_opacity),
            ("message_background_opacity", "Message background opacity", 30, 100, settings.message_background_opacity),
            ("min_detection_confidence", "Minimum detection confidence", 0.30, 0.95, settings.min_detection_confidence),
            ("min_tracking_confidence", "Minimum tracking confidence", 0.30, 0.95, settings.min_tracking_confidence),
        )
        group_titles = {0: "POINTER & CLICKS", 6: "SCROLLING & OVERLAYS", 9: "CAMERA TRACKING"}
        for row, (key, label, minimum, maximum, value) in enumerate(rows):
            position = row * 2 + sum(start <= row for start in group_titles)
            if row in group_titles:
                ctk.CTkLabel(frame, text=group_titles[row], text_color=theme.ACCENT,
                             font=ctk.CTkFont(size=12, weight="bold")).grid(
                    row=position-1, column=0, columnspan=2, sticky="w",
                    padx=18, pady=(18 if row else 12, 2))
            variable = ctk.IntVar(value=value) if key in _STEPPED_SETTINGS else ctk.DoubleVar(value=value)
            self.setting_vars[key] = variable
            ctk.CTkLabel(frame, text=label, text_color=theme.TEXT, anchor="w").grid(
                row=position, column=0, sticky="ew", padx=18, pady=(10, 0))
            value_label = ctk.CTkLabel(frame, width=90, text=setting_value_label(key, value),
                                       text_color=theme.ACCENT)
            self._setting_value_labels[key] = value_label
            value_label.grid(row=position, column=1, sticky="e", padx=18, pady=(10, 0))
            slider = ctk.CTkSlider(frame, from_=minimum, to=maximum, variable=variable,
                                   progress_color=theme.PRIMARY, button_color=theme.ACCENT)
            if key in _STEPPED_SETTINGS:
                slider.configure(number_of_steps=maximum-minimum)
            slider.configure(command=lambda number, output=value_label, setting_key=key:
                             output.configure(text=setting_value_label(setting_key, number)))
            slider.grid(row=position + 1, column=0, columnspan=2, sticky="ew", padx=18, pady=(4, 10))
        checks = (
            ("auto_zoom", "Auto Zoom", settings.auto_zoom),
            ("mirror_camera", "Mirror camera preview and horizontal control", settings.mirror_camera),
            ("show_landmarks", "Show hand landmark overlay", settings.show_landmarks),
            ("show_debug_overlay", "Show live performance telemetry", settings.show_debug_overlay),
            ("performance_logging", "Save local performance report (no camera images or handwriting)", settings.performance_logging),
            ("start_on_boot", "Launch at Windows sign-in (camera stays off)", settings.start_on_boot),
            ("minimize_to_tray", "Keep running in tray when window is closed", settings.minimize_to_tray),
        )
        base = len(rows) * 2 + len(group_titles)
        ctk.CTkLabel(frame, text="APP & CAMERA OPTIONS", text_color=theme.ACCENT,
                     font=ctk.CTkFont(size=12, weight="bold")).grid(
            row=base, column=0, columnspan=2, sticky="w", padx=18, pady=(22, 2))
        base += 1
        ctk.CTkLabel(frame, text="Higher scroll amounts go farther. Distance depends on the app and Windows settings.\n"
                               "Opacity controls fade the backgrounds. Message text and handwriting stay solid.\n\n"
                               "Auto Zoom enlarges distant hands in the preview. Up close, the pointer travels "
                               "farther and supported cameras zoom out. Keep your whole hand in view.",
                     justify="left", wraplength=650, text_color=theme.MUTED).grid(
            row=base, column=0, columnspan=2, sticky="w", padx=18, pady=(2, 12))
        base += 1
        for offset, (key, label, value) in enumerate(checks):
            variable = ctk.BooleanVar(value=value)
            self.setting_vars[key] = variable
            ctk.CTkCheckBox(frame, text=label, variable=variable,
                            fg_color=theme.PRIMARY, checkmark_color=theme.TEXT).grid(
                row=base + offset, column=0, columnspan=2, sticky="w", padx=18, pady=9
            )
        base += len(checks)
        for offset, (key, label) in enumerate((("camera_index", "Camera number (0 = default)"), ("target_fps", "Requested camera FPS (device may limit this)"))):
            self.setting_vars[key] = ctk.StringVar(value=str(getattr(settings, key)))
            ctk.CTkLabel(frame, text=label).grid(row=base+offset, column=0, sticky="w", padx=18, pady=9)
            ctk.CTkEntry(frame, textvariable=self.setting_vars[key], width=90).grid(row=base+offset, column=1, padx=18)
        ctk.CTkLabel(frame, text="System information", text_color=theme.TEXT,
                     font=ctk.CTkFont(size=16, weight="bold")).grid(
            row=base+2, column=0, sticky="w", padx=18, pady=(20, 4))
        ctk.CTkLabel(frame, text=system_information(), justify="left", anchor="w", text_color=theme.MUTED).grid(
            row=base+3, column=0, columnspan=2, sticky="w", padx=18, pady=4)
        RaisedButton(frame, text="Open performance report folder",
                      fg_color=theme.SURFACE_RAISED, hover_color=theme.SURFACE_HOVER,
                      command=self._open_report_folder).grid(
            row=base+4, column=0, sticky="w", padx=18, pady=12)
        frame.grid_columnconfigure(0, weight=1)
        footer = ctk.CTkFrame(page, fg_color="transparent")
        footer.pack(fill="x", pady=(12, 0))
        RaisedButton(footer, text="Reset Defaults", fg_color=theme.SURFACE_RAISED,
                      hover_color=theme.SURFACE_HOVER,
                      command=self._reset_settings).pack(side="left")
        self.settings_revert_button = RaisedButton(
            footer, text="Revert Changes", fg_color=theme.SURFACE_RAISED,
            hover_color=theme.SURFACE_HOVER, command=self._revert_settings)
        self.settings_revert_button.pack(side="right", padx=(8, 0))
        self.settings_save_button = RaisedButton(
            footer, text="Save Settings", fg_color=theme.PRIMARY,
            hover_color=theme.PRIMARY_HOVER, command=self._save_settings)
        self.settings_save_button.pack(side="right")
        return page

    def _build_calibration(self) -> ctk.CTkFrame:
        # Draw the compact preview beside instructions and virtual practice.
        # Scoring and thresholds belong to calibration.CalibrationSession.
        wrapper = self._page()
        self._title(wrapper, "Auto Calibrate", "Practice each hand here; Save applies results to one profile")
        toolbar = ctk.CTkFrame(wrapper, fg_color=theme.SURFACE,
                               border_width=3, border_color=theme.BORDER)
        toolbar.pack(fill="x", pady=(0, 10))
        first_row = ctk.CTkFrame(toolbar, fg_color="transparent")
        first_row.pack(fill="x", padx=12, pady=(10, 4))
        second_row = ctk.CTkFrame(toolbar, fg_color="transparent")
        second_row.pack(fill="x", padx=12, pady=(4, 10))
        self.calibration_selector = ctk.CTkOptionMenu(first_row, values=list(self.profiles.config.profiles),
                                                      width=185)
        self.calibration_selector.set(self.profiles.config.active_profile)
        self.calibration_selector.pack(side="left")
        self.calibration_start = RaisedButton(first_row, text="Start Calibration", width=145, height=36,
                                                fg_color=theme.PRIMARY, hover_color=theme.PRIMARY_HOVER,
                                                command=self._start_calibration)
        self.calibration_start.pack(side="left", padx=(8, 0))
        self.calibration_save = RaisedButton(first_row, text="Save", width=78, height=36,
                                               fg_color=theme.PRIMARY, hover_color=theme.PRIMARY_HOVER,
                                               state="disabled", command=self._save_calibration)
        self.calibration_save.pack(side="right", padx=(8, 0))
        self.calibration_cancel = RaisedButton(first_row, text="Cancel", width=78, height=36,
                                                 fg_color=theme.SURFACE_RAISED,
                                                 hover_color=theme.SURFACE_HOVER,
                                                 state="disabled", command=self._cancel_calibration)
        self.calibration_cancel.pack(side="right")
        self.calibration_next = RaisedButton(second_row, text="Next", width=85, height=34,
                                               fg_color=theme.PRIMARY, hover_color=theme.PRIMARY_HOVER,
                                               state="disabled", command=self._next_calibration)
        self.calibration_next.pack(side="left")
        self.calibration_retry = RaisedButton(second_row, text="Retry step", width=100, height=34,
                                                fg_color=theme.SURFACE_RAISED,
                                                hover_color=theme.SURFACE_HOVER,
                                                state="disabled", command=self._retry_calibration)
        self.calibration_retry.pack(side="left", padx=(8, 0))
        self.calibration_retry_hand = RaisedButton(second_row, text="Retry hand", width=100, height=34,
                                                     fg_color=theme.SURFACE_RAISED,
                                                     hover_color=theme.SURFACE_HOVER,
                                                     state="disabled", command=self._retry_calibration_hand)
        self.calibration_retry_hand.pack(side="left", padx=(8, 0))
        ctk.CTkLabel(second_row, text="No mouse input leaves this practice screen.",
                     text_color=theme.MUTED).pack(side="right")
        sections = ctk.CTkFrame(wrapper, fg_color="transparent")
        sections.pack(fill="x", pady=(0, 10))
        sections.grid_columnconfigure((0, 1), weight=1)
        self.calibration_section_labels = {}
        for column, side in enumerate(("left", "right")):
            label = ctk.CTkLabel(sections, text=f"{side.title()} Hand · waiting", height=40,
                                 fg_color=theme.SURFACE, corner_radius=9,
                                 text_color=theme.MUTED,
                                 font=ctk.CTkFont(size=15, weight="bold"))
            label.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 5,
                                                                  5 if column == 0 else 0))
            self.calibration_section_labels[side] = label
        page = ctk.CTkFrame(wrapper, fg_color="transparent")
        page.pack(fill="both", expand=True)
        self.calibration_workspace = page
        page.grid_columnconfigure(0, weight=2, uniform="calibration_columns")
        page.grid_columnconfigure(1, weight=3, uniform="calibration_columns")
        page.grid_rowconfigure(0, weight=1)
        page.grid_propagate(False)

        self.calibration_camera_card = ctk.CTkFrame(page, width=1, height=1, fg_color=theme.SURFACE,
                                                    border_width=3, border_color=theme.BORDER)
        self.calibration_camera_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self.calibration_camera_card.grid_propagate(False)
        self.calibration_camera_card.grid_columnconfigure(0, weight=1)
        self.calibration_camera_card.grid_rowconfigure(1, weight=1)
        self.calibration_camera_hint = ctk.CTkLabel(
            self.calibration_camera_card, text="Bring one whole hand into view, with light on your fingers.",
            width=1, wraplength=220, justify="left", text_color=theme.ACCENT,
            font=ctk.CTkFont(size=12))
        self.calibration_camera_hint.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 4))
        self.calibration_preview = ctk.CTkLabel(self.calibration_camera_card, width=1, height=1,
                                                 text="Camera preview appears here", wraplength=200,
                                                 fg_color=theme.BACKGROUND, corner_radius=10,
                                                 text_color=theme.MUTED)
        self.calibration_preview.grid(row=1, column=0, sticky="nsew", padx=12, pady=(4, 12))

        practice = ctk.CTkFrame(page, width=1, height=1, fg_color=theme.SURFACE,
                                border_width=3, border_color=theme.BORDER)
        self.calibration_practice_card = practice
        practice.grid(row=0, column=1, sticky="nsew")
        practice.grid_propagate(False)
        practice.grid_columnconfigure(0, weight=1)
        practice.grid_rowconfigure(3, weight=1)
        self.calibration_step_label = ctk.CTkLabel(practice, text="Select a profile and press Start Calibration",
                                                  width=1, font=ctk.CTkFont(size=14, weight="bold"),
                                                  text_color=theme.TEXT, anchor="w",
                                                  justify="left", wraplength=360)
        self.calibration_step_label.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 2))
        self.calibration_detected = ctk.CTkLabel(practice, text="Detected: —", text_color=theme.ACCENT,
                                                 width=1, anchor="w", justify="left", wraplength=360,
                                                 font=ctk.CTkFont(size=12))
        self.calibration_detected.grid(row=1, column=0, sticky="ew", padx=12, pady=0)
        self.calibration_status = ctk.CTkLabel(practice, text="Practice sends no input to other applications",
                                               width=1, font=ctk.CTkFont(size=12),
                                               text_color=theme.MUTED, anchor="w",
                                               justify="left", wraplength=360)
        self.calibration_status.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 4))
        self.calibration_canvas = Canvas(practice, width=1, height=135, bg=theme.SURFACE,
                                         highlightthickness=0)
        self.calibration_canvas.grid(row=3, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self._calibration_cursor = None
        self._calibration_image = None
        page.bind("<Configure>", self._resize_calibration_panels, add="+")
        self.calibration_preview.bind("<Configure>", self._resize_calibration_panels, add="+")
        self.calibration_canvas.bind("<Configure>", self._resize_calibration_panels, add="+")
        self._draw_calibration_targets(None)
        return wrapper

    def _resize_calibration_panels(self, _event=None) -> None:
        # Both cards have fixed grid allocation: wrapped text cannot widen a
        # column and push the practice area outside the page.
        for label, panel in ((self.calibration_camera_hint, self.calibration_camera_card),
                             (self.calibration_step_label, self.calibration_practice_card),
                             (self.calibration_detected, self.calibration_practice_card),
                             (self.calibration_status, self.calibration_practice_card)):
            available = max(100, round(panel._reverse_widget_scaling(panel.winfo_width()))-24)
            if label.cget("wraplength") != available:
                label.configure(wraplength=available)
        preview_width = max(80, round(self.calibration_preview._reverse_widget_scaling(
            self.calibration_preview.winfo_width()))-12)
        if self.calibration_preview.cget("wraplength") != preview_width:
            self.calibration_preview.configure(wraplength=preview_width)
        if self._calibration_image is not None:
            self._fit_calibration_image(self._calibration_image.cget("light_image"))
        self._draw_calibration_targets(self._calibration_cursor)

    def _fit_calibration_image(self, image: Image.Image) -> None:
        # CTkImage sizes are logical units; winfo dimensions are native pixels.
        # Contain the complete frame, including on high-DPI displays.
        preview = self.calibration_preview
        width = max(1, round(preview._reverse_widget_scaling(preview.winfo_width()))-12)
        height = max(1, round(preview._reverse_widget_scaling(preview.winfo_height()))-12)
        ratio = min(width/image.width, height/image.height)
        size = (max(1, round(image.width*ratio)), max(1, round(image.height*ratio)))
        if (self._calibration_image is None
                or self._calibration_image.cget("light_image").size != image.size):
            self._calibration_image = ctk.CTkImage(light_image=image, dark_image=image, size=size)
        else:
            if (self._calibration_image.cget("light_image") is image
                    and self._calibration_image.cget("size") == size):
                return
            self._calibration_image.configure(light_image=image, dark_image=image, size=size)
        preview.configure(image=self._calibration_image, text="")

    def _draw_calibration_targets(self, cursor: tuple[float, float] | None) -> None:
        # Draw normalized virtual targets against the actual canvas dimensions.
        # If adding targets, align their drawing with CalibrationSession scoring.
        self._calibration_cursor = cursor
        canvas = self.calibration_canvas
        canvas.delete("all")
        width = max(canvas.winfo_width(), 1)
        height = max(canvas.winfo_height(), 1)
        step = self._calibration.step if self._calibration else None
        if step and step.kind not in ("open", "index", "middle"):
            preview_left = (step.hand == "left") == self._calibration.mirror
            pickup_x = 0.34 if preview_left else 0.66
            drop_x = 0.68 if preview_left else 0.32
            if step.kind in ("left_drag", "right_drag"):
                canvas.create_line(width*pickup_x, height*.5, width*drop_x, height*.5,
                                   fill=theme.MUTED, width=2, dash=(4, 4), arrow="last")
            for x, label, color in ((pickup_x, "PICKUP / TAP", "#2563eb"), (drop_x, "DROP", "#16a34a")):
                if label == "DROP" and step.kind not in ("left_drag", "right_drag"):
                    continue
                px, py = width*x, height*0.5
                canvas.create_oval(px-42, py-31, px+42, py+31, outline=color, width=3)
                canvas.create_text(px, py, text=label, fill="white", font=("Segoe UI", 10, "bold"))
        else:
            canvas.create_text(width/2, height/2, text="Show the requested hand in the camera",
                               fill="#cbd5e1", font=("Segoe UI", 12), width=max(1, width-24))
        if cursor:
            px, py = cursor[0]*width, cursor[1]*height
            canvas.create_oval(px-7, py-7, px+7, py+7, fill="#fbbf24", outline="white")

    def _start_calibration(self) -> None:
        # Pause ordinary tracking, stage a session and acquire its own camera.
        if self._calibration is not None:
            return
        name = self.calibration_selector.get()
        profile = self.profiles.config.profiles.get(name)
        if profile is None:
            self._feedback("Choose an existing profile", error=True)
            return
        self._calibration_profile = name
        self._calibration_resume = self._tracking_requested
        if self.engine.running:
            self._stop_tracking()
        self._calibration = CalibrationSession(rhythm_mode=profile.rhythm_mode,
                                               mirror=self.profiles.config.settings.mirror_camera,
                                               double_click_seconds=windows_double_click_seconds())
        self.calibration_selector.configure(state="disabled")
        self.calibration_start.configure(state="disabled")
        self.calibration_next.configure(state="disabled")
        self.calibration_retry.configure(state="normal")
        self.calibration_retry_hand.configure(state="normal")
        self.calibration_cancel.configure(state="normal")
        self.calibration_save.configure(state="disabled")
        self.calibration_step_label.configure(
            text=f"Step 1/{len(self._calibration.steps)}: {self._calibration.feedback().instruction}")
        self.calibration_detected.configure(text="Detected: waiting for camera")
        self.calibration_status.configure(text="Connecting to the camera…", text_color=theme.WARNING)
        self.calibration_preview.configure(image=None, text="Connecting to the camera…")
        self._update_calibration_sections()
        self._calibration_stop = threading.Event()
        while not self._calibration_frames.empty():
            try:
                self._calibration_frames.get_nowait()
            except queue.Empty:
                break
        self._start_calibration_worker()

    def _start_calibration_worker(self) -> None:
        if self._calibration is None:
            return
        if self.engine.running or (self._calibration_thread and self._calibration_thread.is_alive()):
            self.after(100, self._start_calibration_worker)
            return
        self._calibration_thread = threading.Thread(target=self._capture_calibration,
                                                    args=(self._calibration_stop, self._calibration_profile),
                                                    name="gestureller-calibration", daemon=True)
        self._calibration_thread.start()

    def _capture_calibration(self, stop_event: threading.Event, profile_name: str) -> None:
        # Worker captures/detects only; Tk reads this bounded queue on its thread.
        camera = CameraHandler(self.profiles.config.settings)
        detector = None
        try:
            camera.open_camera()
            detector = GestureDetector(self.profiles.config.settings,
                                       fast_mode=self.profiles.config.profiles[profile_name].rhythm_mode)
            while not stop_event.is_set():
                frame = detector.detect_landmarks(camera.read_frame())
                payload = (frame.preview_bgr, frame.hands or [], time.monotonic(), None)
                try:
                    self._calibration_frames.put_nowait(payload)
                except queue.Full:
                    try:
                        self._calibration_frames.get_nowait()
                    except queue.Empty:
                        pass
                    self._calibration_frames.put_nowait(payload)
        except Exception as exc:
            try:
                self._calibration_frames.put_nowait((None, [], time.monotonic(), str(exc)))
            except queue.Full:
                try:
                    self._calibration_frames.get_nowait()
                except queue.Empty:
                    pass
                self._calibration_frames.put_nowait((None, [], time.monotonic(), str(exc)))
        finally:
            if detector is not None:
                detector.close()
            camera.close_camera()

    def _poll_calibration(self) -> None:
        # Observe queued hands, update feedback and enable Next only on success.
        if self._calibration is None:
            return
        payload = None
        while True:
            try:
                payload = self._calibration_frames.get_nowait()
            except queue.Empty:
                break
        if payload is None:
            return
        frame, hands, observed_at, error = payload
        if error:
            self.calibration_status.configure(text=f"Camera error: {error}", text_color="#fca5a5")
            self.calibration_detected.configure(text="Detected: camera unavailable")
            self.calibration_next.configure(state="disabled")
            self.calibration_preview.configure(image=None, text="Camera unavailable. Press Retry to try again.")
            self._calibration_image = None
            return
        if frame is not None:
            import cv2
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            image = Image.fromarray(rgb)
            self._fit_calibration_image(image)
        feedback = self._calibration.observe(hands, observed_at)
        self.calibration_step_label.configure(
            text=f"Step {self._calibration.position+1}/{len(self._calibration.steps)}: {feedback.instruction}"
            if not self._calibration.complete else "All practice actions succeeded. Press Save to apply.")
        self.calibration_detected.configure(text=f"Detected: {feedback.detected}")
        self.calibration_status.configure(text=feedback.status,
                                           text_color="#86efac" if feedback.success else "#fbbf24")
        self.calibration_next.configure(state="normal" if feedback.success and not self._calibration.complete
                                        else "disabled")
        if self._calibration.complete:
            self.calibration_save.configure(state="normal")
            self.calibration_retry.configure(state="disabled")
        self._update_calibration_sections()
        self._draw_calibration_targets(feedback.cursor)

    def _update_calibration_sections(self) -> None:
        for side, label in self.calibration_section_labels.items():
            if self._calibration is None:
                label.configure(text=f"{side.title()} Hand · waiting", fg_color=theme.SURFACE,
                                text_color=theme.MUTED)
                continue
            done, total, status = self._calibration.section_progress(side)
            label.configure(text=f"{side.title()} Hand · {done}/{total} · {status.title()}",
                            fg_color=theme.SURFACE_RAISED if status == "active" else theme.SURFACE,
                            text_color=theme.section_status_color(status))

    def _next_calibration(self) -> None:
        if self._calibration is None:
            return
        advanced = self._calibration.next_step()
        if advanced and self._calibration.complete:
            self.calibration_step_label.configure(text="All practice actions succeeded. Press Save to apply.")
            self.calibration_next.configure(state="disabled")
            self.calibration_retry.configure(state="disabled")
            self.calibration_save.configure(state="normal")
        elif advanced:
            self.calibration_step_label.configure(
                text=f"Step {self._calibration.position+1}/{len(self._calibration.steps)}: "
                     f"{self._calibration.step.instruction}")
            self.calibration_next.configure(state="disabled")
        self._update_calibration_sections()
        self._draw_calibration_targets(None)

    def _retry_calibration(self) -> None:
        if self._calibration is None:
            return
        self._calibration.retry_step()
        self.calibration_next.configure(state="disabled")
        self.calibration_status.configure(text=self._calibration.feedback().status, text_color="#fbbf24")
        if self._calibration_thread is None or not self._calibration_thread.is_alive():
            self._start_calibration_worker()
        self._update_calibration_sections()
        self._draw_calibration_targets(None)

    def _retry_calibration_hand(self) -> None:
        if self._calibration is None:
            return
        self._calibration.retry_hand()
        self.calibration_next.configure(state="disabled")
        self.calibration_retry.configure(state="normal")
        self.calibration_save.configure(state="disabled")
        self.calibration_step_label.configure(
            text=f"Step {self._calibration.position+1}/{len(self._calibration.steps)}: "
                 f"{self._calibration.step.instruction}")
        self.calibration_status.configure(text=self._calibration.feedback().status, text_color="#fbbf24")
        if self._calibration_thread is None or not self._calibration_thread.is_alive():
            self._start_calibration_worker()
        self._update_calibration_sections()
        self._draw_calibration_targets(None)

    def _save_calibration(self) -> None:
        # Commit completed samples only to the selected profile, then clean up.
        if self._calibration is None or not self._calibration.complete:
            return
        try:
            profile = deepcopy(self.profiles.config.profiles[self._calibration_profile])
            profile.calibration = self._calibration.values()
            profile.calibration_by_hand = True
            self.profiles.update_profile(profile)
        except (KeyError, ValueError, OSError) as exc:
            self._feedback(f"Calibration was not saved: {exc}", error=True)
            return
        name = self._calibration_profile
        self._cancel_calibration()
        self._feedback(f"Calibration saved to {name}")

    def _cancel_calibration(self) -> None:
        # Discard staged samples, close its camera and preserve previous values.
        if self._calibration is None:
            return
        resume = self._calibration_resume
        self._calibration_stop.set()
        self._calibration = None
        self._calibration_resume = False
        self.calibration_selector.configure(state="normal")
        self.calibration_start.configure(state="normal")
        self.calibration_next.configure(state="disabled")
        self.calibration_retry.configure(state="disabled")
        self.calibration_retry_hand.configure(state="disabled")
        self.calibration_save.configure(state="disabled")
        self.calibration_cancel.configure(state="disabled")
        self.calibration_preview.configure(image=None, text="Camera preview appears here")
        self._calibration_image = None
        self.calibration_step_label.configure(text="Select a profile and press Start Calibration")
        self.calibration_detected.configure(text="Detected: —")
        self.calibration_status.configure(text="Calibration ended. Unsaved values were discarded.",
                                           text_color="#94a3b8")
        self._update_calibration_sections()
        self._draw_calibration_targets(None)
        if resume:
            self._resume_after_calibration()

    def _resume_after_calibration(self) -> None:
        if self._calibration is not None:
            return
        if self._calibration_thread and self._calibration_thread.is_alive():
            self.after(100, self._resume_after_calibration)
        elif not self.engine.running:
            self._start_tracking()

    def _show_page(self, name: str) -> None:
        # Navigation stays centralized so dirty profile edits are not lost.
        if self._current_page == "calibration" and name != "calibration" and self._calibration is not None:
            self._cancel_calibration()
        self._current_page = name
        self.pages[name].tkraise()
        for key, button in self.nav_buttons.items():
            button.configure(fg_color=theme.SURFACE_RAISED if key == name else "transparent",
                             text_color=theme.ACCENT if key == name else theme.TEXT,
                             border_color=theme.ACCENT if key == name else theme.BORDER)
        if name == "profiles":
            self._refresh_profile_selector()
        if name == "calibration" and self._calibration is None:
            self.calibration_selector.configure(values=list(self.profiles.config.profiles))
            self.calibration_selector.set(self.profile_selector.get())

    def _start_tracking(self) -> None:
        # User entry point: start/resume the worker and update control states.
        if self._calibration is not None:
            return
        if self.engine.running:
            if self.engine.paused:
                self.engine.resume()
            return
        self._paused = False
        self.engine.start()
        self._tracking_requested = True
        self.tray.set_tracking(True)
        self.toast.show("Tracking started")
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal", fg_color=theme.DANGER)
        self.sidebar_stop.configure(state="normal", fg_color=theme.DANGER)
        self.tracking_badge.configure(text="● Starting…", text_color="#f59e0b")

    def _stop_tracking(self) -> None:
        # User entry point: close writing and request safe camera/input cleanup.
        if self._calibration is not None:
            self._calibration_resume = False
            self._cancel_calibration()
        self._tracking_requested = False
        self.overlay.hide()
        self.engine.stop()
        self._set_stopped()
        self.toast.show("Tracking stopped - writing mode off")

    def _poll_engine(self) -> None:
        # Tk timer reads worker queues, including toasts and tagged writing
        # commands. Do not update widgets from TrackingEngine's worker thread.
        if isinstance(self, ctk.CTk):
            self._ensure_main_window_opaque()
        while not self._tray_actions.empty():
            action = self._tray_actions.get_nowait()
            if action == "quit":
                if self._allow_profile_change():
                    self._close()
                    return
            if action == "show":
                self.deiconify()
                self.lift()
            elif action == "stop":
                self._stop_tracking()
        if (self._tracking_requested and not self.engine.paused
                and not getattr(self.engine, "pause_confirming", False)
                and not getattr(self.engine, "backspace_confirming", False)
                and getattr(self.engine, "writing_active", True)):
            self._poll_handwriting()
        snapshot = self.engine.latest()
        while not self.engine.commands.empty():
            try:
                command = self.engine.commands.get_nowait()
            except queue.Empty:
                break
            if self._tracking_requested:
                self.toast.show(command)
        if snapshot is not None and (self._tracking_requested or snapshot.error):
            try:
                self._apply_snapshot(snapshot)
                self._preview_error = None
            except Exception as exc:
                # Tk callbacks otherwise stop here, leaving the last status
                # and the empty preview frozen with no visible explanation.
                message = f"Camera preview update failed: {exc}"
                if message != getattr(self, "_preview_error", None):
                    self._feedback(message, error=True)
                    self._preview_error = message
        while not self.engine.writing_actions.empty():
            try:
                action = self.engine.writing_actions.get_nowait()
            except queue.Empty:
                break
            if isinstance(action, WritingAction):
                if _writing_input_ready(self, action.session):
                    self._overlay_action(action.action, session=action.session)
            elif _writing_input_ready(self):
                self._overlay_action(action)
        if not self.engine.running and self.stop_button.cget("state") == "normal":
            self._set_stopped()
        if getattr(self, "_calibration", None) is not None:
            GesturellerApp._poll_calibration(self)
        self._poll_job = self.after(40, self._poll_engine)

    def _ensure_main_window_opaque(self) -> None:
        """Undo any native alpha applied to the dashboard window itself."""
        import win32con
        import win32gui

        handle = win32gui.GetAncestor(self.winfo_id(), win32con.GA_ROOT)
        if not win32gui.GetWindowLong(handle, win32con.GWL_EXSTYLE) & win32con.WS_EX_LAYERED:
            return
        try:
            _, alpha, flags = win32gui.GetLayeredWindowAttributes(handle)
        except win32gui.error:
            return
        if flags & win32con.LWA_ALPHA and alpha < 255:
            # Tk knows the desired value is 1.0, but its cached value can
            # disagree with the native layered-window alpha. Setting it again
            # removes the unexpected layered style and restores full opacity.
            self.attributes("-alpha", 1.0)

    def _poll_handwriting(self) -> None:
        # Request recognition after a pen-up pause; apply results only when the
        # ink revision still matches, so old results cannot overwrite new ink.
        ink = self.engine.ink.snapshot()
        if ink.revision != self._recognized_revision:
            self.overlay.set_insert_enabled(False)
        if self._recognition_future is not None and self._recognition_future.done():
            future, revision = self._recognition_future, self._requested_revision
            self._recognition_future = None
            try:
                choices = future.result()
                if revision == ink.revision:
                    if choices:
                        self.overlay.set_choices(choices)
                        self._recognized_revision = revision
                        self.overlay.set_status("Middle: insert | Ring: space | Thumb up: Enter | Gun LEFT: Backspace")
                    else:
                        self.overlay.set_status("No text recognized. Clear and try writing larger letters.")
            except Exception as exc:
                if revision == ink.revision:
                    self.overlay.set_status(f"Handwriting recognition unavailable: {exc}")
        if (self._recognition_future is None and ink.strokes and not ink.pen_down
                and ink.revision != self._requested_revision
                and time.monotonic() - ink.updated_at >= 1.2):
            self._requested_revision = ink.revision
            self.overlay.set_status("Recognizing handwriting…")
            self._recognition_future = self._recognition_pool.submit(recognize_handwriting, ink.strokes)

    def _clear_handwriting(self, remember: bool = True) -> None:
        # Clear ink/candidates; optionally retain a copy for Undo Handwriting.
        previous = self.engine.ink.snapshot()
        cleared_revision = self.engine.clear_writing_trail()
        self._cleared_ink = (previous.strokes, cleared_revision) if remember and previous.strokes else None
        self._recognized_revision = -1
        self.overlay.set_choices([])
        self.overlay.set_status("Write below the bar, then lift the pen to recognize")

    def _undo_handwriting(self) -> None:
        # Edit stroke history; this is separate from Backspace on typed text.
        ink = self.engine.ink.snapshot()
        if self._cleared_ink and ink.revision == self._cleared_ink[1]:
            self.engine.ink.restore(self._cleared_ink[0])
            self._cleared_ink = None
            text = "Cleared handwriting restored"
        elif self.engine.ink.undo_stroke():
            text = "Last stroke undone"
        else:
            self._feedback("Nothing to undo")
            return
        self._recognized_revision = -1
        self.overlay.set_choices([])
        self.overlay.set_status(f"{text}. Lift the pen to recognize again.")
        self._feedback(text)

    def _overlay_action(self, action: str, *, session: int | None = None) -> None:
        # EXTEND: NEW WRITING ACTION - route a new toolbar/gesture action here.
        # Update writing_overlay's controls and both engine event-to-action
        # paths. Keep session, Stop/pause and target-focus validation intact.
        if action not in ("stop", "exit") and not _writing_input_ready(self, session):
            return
        input_options = {"session": session} if session is not None else {}
        if action == "insert":
            self._insert_handwriting(**input_options)
        elif action == "space":
            self._insert_handwriting(suffix=" ", **input_options)
        elif action == "enter":
            self._insert_handwriting(press_enter=True, **input_options)
        elif action == "backspace":
            self._backspace_handwriting(**input_options)
        elif action == "next":
            self.overlay.next_choice()
            self.toast.show("Next handwriting choice")
        elif action == "clear":
            self._clear_handwriting()
            self.toast.show("Handwriting cleared")
        elif action == "undo":
            self._undo_handwriting()
        elif action == "exit":
            self.engine.exit_writing()
            self.overlay.hide()
        elif action == "stop":
            self._stop_tracking()

    def _backspace_handwriting(self, *, session: int | None = None) -> None:
        # Send one Backspace to the verified writing target; preserve pending ink.
        import win32gui
        import win32process

        if not _writing_input_ready(self, session):
            self.toast.show("Resume tracking and open writing mode before using Backspace")
            return
        if session is None:
            session = getattr(self.engine, "writing_session", None)

        # Finish a live stroke without clearing ink or changing its recognition revision.
        self.engine.ink.update(None, False)
        target = self.engine.target_window
        try:
            if target is None:
                raise RuntimeError("Exit writing, focus a text field, then open writing mode again.")
            handle, pid = target
            if not win32gui.IsWindow(handle) or win32process.GetWindowThreadProcessId(handle)[1] != pid:
                raise RuntimeError("The target window has closed. Focus a text field and reopen writing mode.")
            if win32gui.GetForegroundWindow() != handle:
                win32gui.SetForegroundWindow(handle)
            # Recheck identity after focus restoration to reject a recycled window handle.
            if (not win32gui.IsWindow(handle)
                    or win32process.GetWindowThreadProcessId(handle)[1] != pid
                    or win32gui.GetForegroundWindow() != handle):
                raise RuntimeError("Windows could not verify focus on the target; Backspace was not sent.")
            if not _writing_input_ready(self, session):
                raise RuntimeError("Tracking or writing mode stopped before Backspace could be sent.")
            InputInjector().hotkey(VK_BACK)
            self.overlay.set_status("Backspace sent to typed text. Ink kept; Undo Stroke removes ink.")
            self.toast.show("Backspace")
        except Exception as exc:
            message = f"Could not send Backspace: {exc}"
            self.overlay.set_status(message)
            self.toast.show(message)

    def _insert_handwriting(self, suffix: str = "", press_enter: bool = False,
                            *, session: int | None = None) -> None:
        # Recognition is only a suggestion until this action verifies the ink
        # revision, window identity, focus and active writing session before input.
        import win32gui
        import win32process

        if not _writing_input_ready(self, session):
            self.toast.show("Resume tracking and open writing mode before inserting text")
            return
        if session is None:
            session = getattr(self.engine, "writing_session", None)

        ink = self.engine.ink.snapshot()
        if ink.pen_down or (ink.strokes and ink.revision != self._recognized_revision):
            self.toast.show("Insert requested - wait for recognized text")
            return
        text = self.overlay.selected_text() if ink.strokes else ""
        if ink.strokes and not text:
            self.toast.show("Wait for a recognized word before inserting")
            return
        if not text and not suffix and not press_enter:
            self.toast.show("Write a word first, then insert it")
            return
        target = self.engine.target_window
        if target is None:
            self.overlay.set_status("Exit writing, focus a text field, then open writing mode again.")
            return
        handle, pid = target
        try:
            if not win32gui.IsWindow(handle) or win32process.GetWindowThreadProcessId(handle)[1] != pid:
                raise RuntimeError("The target window has closed. Focus a text field and try again.")
            if win32gui.GetForegroundWindow() != handle:
                win32gui.SetForegroundWindow(handle)
            if (not win32gui.IsWindow(handle)
                    or win32process.GetWindowThreadProcessId(handle)[1] != pid
                    or win32gui.GetForegroundWindow() != handle):
                raise RuntimeError("Windows could not focus the target window; text was not inserted.")
            if not _writing_input_ready(self, session):
                raise RuntimeError("Tracking or writing mode stopped before text could be inserted.")
            injector = InputInjector()
            if text:
                injector.type_text(text)
            if suffix:
                if not _writing_input_ready(self, session):
                    raise RuntimeError("Tracking or writing mode stopped before Space could be sent.")
                injector.hotkey(VK_SPACE)
            if press_enter:
                if not _writing_input_ready(self, session):
                    raise RuntimeError("Tracking or writing mode stopped before Enter could be sent.")
                injector.hotkey(VK_RETURN)
            if ink.strokes:
                self._clear_handwriting(remember=False)
            message = "Enter pressed" if press_enter else "Word + space inserted" if suffix and text else "Space inserted" if suffix else "Text inserted"
            self.overlay.set_status(message + ". Continue writing.")
            self.toast.show(message)
        except Exception as exc:
            message = f"Could not insert: {exc}"
            self.overlay.set_status(message)
            self.toast.show(message)

    def _apply_snapshot(self, snapshot: EngineSnapshot) -> None:
        # Render worker feedback, preview and writing overlay on Tk's thread.
        # A snapshot describes a frame; current engine state authorizes input.
        if snapshot.error:
            self._set_stopped()
            recovery = ("Check camera permissions and close other apps using the camera, then press Start Tracking."
                        if "camera" in snapshot.error.lower()
                        else "Review the error below. Tracking is stopped; press Start Tracking when ready to retry.")
            self._feedback("Tracking stopped. " + recovery, error=True)
            messagebox.showerror("Tracking stopped", f"{snapshot.error}\n\n{recovery}")
            return
        if snapshot.backspace_progress is not None:
            self.toast.show_progress(snapshot.backspace_progress, command="backspace")
        else:
            self.toast.show_progress(snapshot.hold_progress, resume=snapshot.paused)
        if snapshot.paused:
            self.overlay.hide()
            if not self._paused:
                self._recognized_revision = -1
                self._cleared_ink = None
                self.overlay.set_choices([])
        elif snapshot.writing_mode:
            if not self.overlay.visible:
                self.overlay.set_choices([])
                self.overlay.set_status("Write below the bar; keep ring or little finger extended while pinching index")
                self.overlay.show(snapshot.screen_bounds)
            self.overlay.update(self.engine.ink.snapshot(), snapshot.cursor, snapshot.pen_down)
            if not self._tracking_requested:
                return
        elif self.overlay.visible:
            self.overlay.hide()
        hand_missing = (self._tracking_requested and snapshot.frame_bgr is not None
                        and not snapshot.paused and snapshot.hands_seen == 0)
        self.toast.set_hand_missing(hand_missing)
        self._paused = snapshot.paused
        self.start_button.configure(text="Resume Tracking" if snapshot.paused else "Start Tracking",
                                    state="normal" if snapshot.paused else "disabled")
        self.tracking_badge.configure(text="● Tracking paused" if snapshot.paused else "● Tracking active",
                                      text_color="#f59e0b" if snapshot.paused else "#22c55e")
        self.camera_badge.configure(text="Camera on (paused)" if snapshot.paused else
                                    f"Camera connected · {snapshot.hands_seen} hand{'s' if snapshot.hands_seen != 1 else ''}"
                                    if snapshot.frame_bgr is not None else "Waiting for camera frame",
                                    text_color="#22c55e" if snapshot.frame_bgr is not None else "#f59e0b")
        self.sidebar_status.configure(text="● Paused" if snapshot.paused else "● System active",
                                      text_color="#f59e0b" if snapshot.paused else "#22c55e")
        self.tray.set_paused(snapshot.paused)
        self.profile_badge.configure(text=f"Profile: {snapshot.profile}")
        if snapshot.profile in self.profiles.config.profiles:
            self._refresh_click_hints(snapshot.profile)
        if snapshot.paused:
            self.coach_hint.configure(text=snapshot.gesture if snapshot.hold_progress is not None else
                                      "Paused: index + pinky straight, middle/ring folded, thumb away; hold 1s to resume. Or press Resume Tracking.")
        elif self.profiles.config.profiles.get(snapshot.profile) and self.profiles.config.profiles[snapshot.profile].rhythm_mode:
            self.coach_hint.configure(text="Rhythm: open once, pinch thumb + index to press immediately; release for each beat or hold for long notes.")
        elif snapshot.backspace_progress is not None or snapshot.hold_progress is not None or "finger gun" in snapshot.gesture.lower():
            self.coach_hint.configure(text=snapshot.gesture)
        elif snapshot.writing_mode:
            self.coach_hint.configure(text="Writing: index writes; middle inserts; ring adds space; thumb up Enter; gun LEFT 0.6s Backspace.")
        elif snapshot.distance_hint:
            self.coach_hint.configure(text=snapshot.distance_hint)
        elif "No hand" in snapshot.gesture:
            self.coach_hint.configure(text="Bring either hand fully into view, with light on your fingers.")
        elif "Switching hands" in snapshot.gesture:
            self.coach_hint.configure(text="Release the gesture. The remaining hand will take control next.")
        elif "Scroll reset" in snapshot.gesture:
            self.coach_hint.configure(text="For down: extend index + middle and swipe up. For up: index up, then tap toward camera.")
        else:
            self.coach_hint.configure(text="Release fingers between pinches. Thumb + pinky opens handwriting.")
        self.gesture_value.configure(text=NO_HAND_TEXT if hand_missing else snapshot.gesture)
        self.fps_value.configure(text=f"{snapshot.fps:.1f} FPS")
        self.latency_value.configure(text=f"{snapshot.latency_ms:.1f} ms")
        if snapshot.frame_bgr is not None:
            import cv2

            rgb = cv2.cvtColor(snapshot.frame_bgr, cv2.COLOR_BGR2RGB)
            image = Image.fromarray(rgb)
            self._fit_dashboard_image(image)
            if self._awaiting_settings_preview:
                self._awaiting_settings_preview = False
                self._feedback("Settings saved. Camera preview ready")
        elif self._awaiting_settings_preview:
            self.camera_view.configure(image=None, text="Waiting for camera frames…")

    def _set_stopped(self) -> None:
        # Reset display/ink state after Stop or failure; engine owns camera cleanup.
        self._tracking_requested = False
        self._awaiting_settings_preview = False
        self._paused = False
        self.toast.set_hand_missing(False)
        self.toast.show_progress(None)
        self.tray.set_tracking(False)
        self.overlay.hide()
        self.engine.ink.clear()
        self._cleared_ink = None
        self._recognized_revision = -1
        self.overlay.set_choices([])
        self.coach_hint.configure(text="Next: press Start Tracking. Stop also closes handwriting.")
        self.start_button.configure(state="normal", text="Start Tracking")
        self.stop_button.configure(state="disabled", fg_color=theme.SURFACE_RAISED)
        self.sidebar_stop.configure(state="disabled", fg_color=theme.SURFACE_RAISED)
        self.tracking_badge.configure(text="● Tracking off", text_color="#94a3b8")
        self.camera_badge.configure(text="Camera disconnected", text_color="#94a3b8")
        self.sidebar_status.configure(text="● System idle", text_color="#94a3b8")
        self.camera_view.configure(image=None, text="Camera preview\n\nStart tracking to activate the webcam")
        self._camera_image = None

    def _refresh_profile_selector(self) -> None:
        values = list(self.profiles.config.profiles)
        self.profile_selector.configure(values=values)
        if self.profile_selector.get() not in values:
            self.profile_selector.set(self.profiles.config.active_profile)

    def _load_profile_editor(self) -> None:
        name = self.profile_selector.get()
        if self._profile_editor_dirty():
            if not messagebox.askyesno("Unsaved changes", "Save your edits before using this profile?"):
                return
            if not self._save_profile():
                return
        try:
            self.profiles.set_active_profile(name)
            self._render_mapping_rows()
            self.profile_badge.configure(text=f"Profile: {name}")
            self._refresh_click_hints(name)
            self._feedback(f"Using profile: {name}")
        except (ValueError, OSError) as exc:
            self._feedback(f"Profile was not changed: {exc}", error=True)

    def _editor_mappings(self) -> dict[str, str]:
        actions = {LABELS[action]: action for action in ACTIONS}
        return {gesture: ("shortcut:" + self.shortcut_vars[gesture].get().strip().upper()
                          if variable.get() == "Keyboard shortcut" else actions[variable.get()])
                for gesture, variable in self.mapping_vars.items()}

    def _profile_editor_dirty(self) -> bool:
        # Compare staged editor fields with saved data before navigation/deletion.
        profile = self.profiles.config.profiles.get(self._editing_profile)
        return bool(profile and (self._editor_mappings() != {gesture: profile.mappings.get(gesture, "none") for gesture in GESTURES}
                                 or self._editor_app_matches() != profile.app_match
                                 or self.rhythm_mode_var.get() != profile.rhythm_mode))

    def _select_profile_editor(self, name: str) -> None:
        if not self._allow_profile_change():
            self.profile_selector.set(self._editing_profile)
            return
        self.profile_selector.set(name)
        self._render_mapping_rows()

    def _allow_profile_change(self) -> bool:
        if self._profile_editor_dirty():
            answer = messagebox.askyesnocancel("Unsaved changes",
                f"Save edits to '{self._editing_profile}' before switching?\nNo discards edits. Cancel keeps editing.")
            if answer is None or (answer and not self._save_profile()):
                return False
        return True

    def _discard_profile_changes(self) -> None:
        self._render_mapping_rows()
        self._feedback("Unsaved profile changes discarded")

    def _new_profile(self) -> None:
        if not self._allow_profile_change():
            return
        value = ctk.CTkInputDialog(text="Profile name", title="Create profile").get_input()
        if value:
            try:
                profile = self.profiles.create_profile(value)
                self._refresh_profile_selector()
                self.profile_selector.set(profile.name)
                self._render_mapping_rows()
                self._feedback(f"Profile created: {profile.name}")
            except (ValueError, OSError) as exc:
                messagebox.showerror("Create profile", str(exc))

    def _new_rhythm_profile(self) -> None:
        if not self._allow_profile_change():
            return
        try:
            profile = self.profiles.create_rhythm_profile()
            self._refresh_profile_selector()
            self.profile_selector.set(profile.name)
            self._render_mapping_rows()
            self._feedback(f"Rhythm profile created: {profile.name}. Press Use Profile to activate it.")
        except (ValueError, OSError) as exc:
            messagebox.showerror("Create rhythm profile", str(exc))

    def _rename_profile(self) -> None:
        if not self._allow_profile_change():
            return
        old_name = self.profile_selector.get()
        value = ctk.CTkInputDialog(text="New profile name", title="Rename profile").get_input()
        if value:
            try:
                self.profiles.rename_profile(old_name, value)
                self.profile_selector.set(self.profiles._clean_name(value))
                self._refresh_profile_selector()
                self._render_mapping_rows()
                self._feedback("Profile renamed")
            except (ValueError, OSError) as exc:
                messagebox.showerror("Rename profile", str(exc))

    def _delete_profile(self) -> None:
        name = self.profile_selector.get()
        if not messagebox.askyesno("Delete profile", f"Delete '{name}'?"):
            return
        try:
            deleted = deepcopy(self.profiles.config.profiles[name])
            self.profiles.delete_profile(name)
            self._deleted_profile = deleted
            self.undo_delete_button.configure(state="normal")
            self.profile_selector.set(self.profiles.config.active_profile)
            self._refresh_profile_selector()
            self._render_mapping_rows()
            self._feedback(f"Profile deleted: {name}. Undo Delete is available.")
        except (ValueError, OSError) as exc:
            messagebox.showerror("Delete profile", str(exc))

    def _undo_profile_delete(self) -> None:
        if self._deleted_profile is None:
            return
        if not self._allow_profile_change():
            return
        try:
            profile = self._deleted_profile
            self.profiles.restore_profile(profile)
            self._deleted_profile = None
            self.undo_delete_button.configure(state="disabled")
            self._refresh_profile_selector()
            self.profile_selector.set(profile.name)
            self._render_mapping_rows()
            self._feedback(f"Profile restored: {profile.name}")
        except (ValueError, OSError) as exc:
            self._feedback(f"Could not restore profile: {exc}", error=True)

    def _save_profile(self) -> bool:
        # Validate a staged profile; persistence must succeed before activating it.
        name = self._editing_profile
        profile = deepcopy(self.profiles.config.profiles[name])
        profile.mappings = self._editor_mappings()
        profile.app_match = self._editor_app_matches()
        profile.rhythm_mode = self.rhythm_mode_var.get()
        try:
            self.profiles.update_profile(profile)
            self._refresh_click_hints(self.profiles.config.active_profile)
            self._feedback(f"Profile saved: {name}")
            return True
        except (ValueError, OSError) as exc:
            messagebox.showerror("Profile not saved", f"{exc}\nYour previous saved profile is unchanged.")
            return False

    def _revert_settings(self) -> None:
        # Reload saved values into controls, discarding only unsaved settings.
        settings = self.profiles.config.settings
        for key, variable in self.setting_vars.items():
            variable.set(getattr(settings, key))
            if key in self._setting_value_labels:
                self._setting_value_labels[key].configure(text=setting_value_label(key, getattr(settings, key)))
        self._feedback("Unsaved settings reverted")

    def _save_settings(self) -> None:
        # Convert control types, validate/save, then restart the worker if needed.
        # EXTEND: Include new integer fields in the conversion rules below.
        previous = self.profiles.config.settings
        settings = deepcopy(previous)
        try:
            for key, variable in self.setting_vars.items():
                value = variable.get()
                if key in _STEPPED_SETTINGS and float(value) != int(value):
                    raise ValueError("Scroll amount and opacity must be whole numbers")
                if key in _STEPPED_SETTINGS or key in ("camera_index", "target_fps"):
                    value = int(value)
                setattr(settings, key, value)
        except (TypeError, ValueError, OverflowError):
            messagebox.showerror("Settings not saved", "Camera number, FPS, scroll amount and opacity must be whole numbers.")
            return
        settings.pinch_release_threshold = min(1.25, settings.pinch_threshold + 0.10)
        settings.click_contact_release_threshold = settings.click_contact_threshold + 0.10
        settings.rhythm_pinch_release_threshold = settings.rhythm_pinch_threshold + 0.12
        settings.writing_pinch_release_threshold = settings.writing_pinch_threshold + 0.08
        was_running = self.engine.running
        try:
            save_settings(self.profiles, settings)
        except (ValueError, OSError) as exc:
            messagebox.showerror("Settings not saved", f"{exc}\nPrevious settings are still active. Adjust the values and try again.")
            return
        self.overlay.set_opacity(settings.writing_panel_opacity)
        if settings.message_background_opacity != previous.message_background_opacity:
            self.toast.set_opacity(settings.message_background_opacity)
        if isinstance(self, ctk.CTk):
            self._ensure_main_window_opaque()
        if was_running:
            self._stop_tracking()
            self._show_page("dashboard")
            self._awaiting_settings_preview = True
            self.camera_view.configure(image=None, text="Restarting camera…")
            self._restart_tracking_after_settings()
            self.after(7000, self._check_settings_preview)
        self._update_metrics_visibility()
        self._feedback("Settings saved. Restarting tracking…" if was_running else "Settings saved")

    def _restart_tracking_after_settings(self, attempts: int = 0) -> None:
        # Camera reads can outlast engine.stop()'s bounded join. Starting while
        # that worker is still alive would skip the new worker entirely.
        if self.engine.running:
            if attempts >= 100:
                self._feedback("Settings saved, but the camera did not stop. Press Start Tracking to retry.", error=True)
                return
            self.after(100, lambda: self._restart_tracking_after_settings(attempts + 1))
            return
        self.engine.latest()  # Drop final frames from the old writing/preview session.
        self._start_tracking()

    def _check_settings_preview(self) -> None:
        if self._awaiting_settings_preview and self._tracking_requested:
            self._feedback("Settings saved, but no camera frame has appeared. Check the camera setting or restart tracking.",
                           error=True)

    def _reset_settings(self) -> None:
        # Stage defaults for review; Save commits them and profiles are retained.
        if not messagebox.askyesno("Reset settings", "Restore default settings? Profiles and gesture mappings are kept.\n"
                                   "Defaults are staged for review. Press Save Settings to apply them, or Revert Changes to cancel."):
            return
        defaults = TrackingSettings()
        for key, variable in self.setting_vars.items():
            variable.set(getattr(defaults, key))
            if key in self._setting_value_labels:
                self._setting_value_labels[key].configure(text=setting_value_label(key, getattr(defaults, key)))
        self._feedback("Defaults ready for review. Save Settings to apply, or Revert Changes to cancel.")

    def _open_report_folder(self) -> None:
        import os
        try:
            self.profiles.path.parent.mkdir(parents=True, exist_ok=True)
            os.startfile(self.profiles.path.parent)
        except OSError as exc:
            self._feedback(f"Could not open report folder: {exc}", error=True)

    def _hide_to_tray(self) -> None:
        # Hide the main window while retaining the configured tracking lifecycle.
        try:
            self.tray.show()
            self.tray.set_tracking(self._tracking_requested)
        except Exception as exc:
            self._feedback(f"Tray unavailable; window kept open: {exc}", error=True)
            self.deiconify()
            return
        self.withdraw()
        self.toast.show("Gestureller is in the tray. Right-click its icon for Show, Stop, or Quit.")

    def _on_window_close(self) -> None:
        if not self._allow_profile_change():
            return
        if self._calibration is not None:
            self._calibration_resume = False
            self._cancel_calibration()
        if self.profiles.config.settings.minimize_to_tray:
            self._hide_to_tray()
        else:
            self._close()

    def _close(self) -> None:
        # Final application cleanup: stop workers, recognition, overlays and tray.
        self._calibration_stop.set()
        if getattr(self, "_poll_job", None) is not None:
            self.after_cancel(self._poll_job)
            self._poll_job = None
        self.tray.close()
        self.engine.stop()
        self._recognition_pool.shutdown(wait=False, cancel_futures=True)
        self.overlay.destroy()
        self.toast.destroy()
        self.destroy()
