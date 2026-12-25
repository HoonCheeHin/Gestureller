# MODULE: Command-line options, diagnostics and main desktop startup.
from __future__ import annotations

import argparse
import os
from pathlib import Path

from .diagnostics import format_checks, run_checks, verify_vision
from .profiles import ProfileManager


def parser() -> argparse.ArgumentParser:
    # EXTEND: Add launch/diagnostic flags here; saved UI settings belong in config.
    result = argparse.ArgumentParser(description="Gestureller webcam gesture controller")
    result.add_argument("--diagnose", action="store_true", help="check platform and dependencies, then exit")
    result.add_argument("--data-dir", type=Path, help="override the local profile storage directory")
    result.add_argument("--minimized", action="store_true", help="start in tray with camera OFF")
    result.add_argument("--verify-vision", action="store_true", help="with --diagnose, test model loading without a camera")
    result.add_argument("--diagnose-output", type=Path, help="write dependency diagnostics to a text file (also enables --diagnose)")
    return result


def main(argv: list[str] | None = None) -> int:
    # Set DPI awareness, optionally diagnose, validate profiles, then start Tk.
    # Camera capture begins only after the user presses Start Tracking.
    if os.name == "nt":

        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except OSError:
            pass
    args = parser().parse_args(argv)
    if args.data_dir:
        os.environ["GESTURELLER_DATA_DIR"] = str(args.data_dir.resolve())
    if args.diagnose or args.diagnose_output:
        checks = run_checks()
        if args.verify_vision:
            checks.append(verify_vision())
        report = format_checks(checks)
        if args.diagnose_output:
            args.diagnose_output.write_text(report + "\n", encoding="utf-8")
        print(report)
        return 0 if all(item.ok for item in checks) else 1
    try:
        from .ui import GesturellerApp
    except ImportError as exc:
        print(f"Gestureller could not start: {exc}")
        print("Install dependencies with: python -m pip install -r requirements.txt")
        return 2
    profiles = ProfileManager()
    try:
        profiles.load_profiles()
    except ValueError as exc:
        print(exc)
        print(f"Fix or remove the local configuration file: {profiles.path}")
        return 2
    app = GesturellerApp(profiles)
    if args.minimized:
        app.after(100, app._hide_to_tray)
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
