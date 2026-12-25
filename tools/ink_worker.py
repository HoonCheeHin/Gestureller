# ENTRY POINT: Packaged Windows Ink helper; reads/writes the JSON recognition
# protocol. Add recognition logic in handwriting.py, not in this launcher.
from gestureller.handwriting import worker_main

if __name__ == "__main__":
    raise SystemExit(worker_main())
