# Build from repository root: python -m PyInstaller --noconfirm packaging/Gestureller.spec
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

root = Path(SPECPATH).parent
datas, binaries, hidden = [], [], []
for package in ("customtkinter", "mediapipe"):
    package_data, package_bins, package_hidden = collect_all(package)
    datas += package_data
    binaries += package_bins
    hidden += [name for name in package_hidden
               if not any(part in ("test", "tests") or part.endswith("_test") for part in name.split("."))
               and not name.startswith("mediapipe.tasks.python.genai.")]
hidden += collect_submodules("winrt") + ["pystray._win32", "win32timezone"]
for package in ("customtkinter", "mediapipe", "opencv-contrib-python", "numpy", "psutil", "pystray", "winrt-runtime"):
    datas += copy_metadata(package)
# Explicit __main__ avoids PyInstaller mutating this shared list during analysis,
# which otherwise invalidates the cache on every subsequent build.
excluded = ["__main__", "tensorflow", "torch", "IPython", "pytest", "notebook", "sentencepiece",
            "mediapipe.tasks.python.test", "mediapipe.tasks.python.genai.bundler",
            "mediapipe.tasks.python.genai.converter", "mediapipe.tasks.cc.metadata.tests"]
app = Analysis([str(root / "run.py")], pathex=[str(root / "src")], datas=datas,
               binaries=binaries, hiddenimports=hidden, excludes=excluded)
app_pyz = PYZ(app.pure)
app_exe = EXE(app_pyz, app.scripts, [], exclude_binaries=True, name="Gestureller", console=False)
ink = Analysis([str(root / "tools" / "ink_worker.py")], pathex=[str(root / "src")],
               hiddenimports=collect_submodules("winrt"), excludes=excluded)
ink_pyz = PYZ(ink.pure)
ink_exe = EXE(ink_pyz, ink.scripts, [], exclude_binaries=True, name="GesturellerInk", console=True)
COLLECT(app_exe, ink_exe, app.binaries, app.datas, ink.binaries, ink.datas, name="Gestureller")
