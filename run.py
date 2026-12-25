# ENTRY POINT: Run this file to launch the source app or dependency diagnostics.
# Features belong in src/gestureller; this file only bootstraps imports/streams.
from pathlib import Path
import os
import sys


# PyInstaller's windowed bootloader leaves these streams unset. GUI libraries
# can still write harmless warnings to them during import.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")


sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from gestureller.__main__ import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
