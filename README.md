<h1 align="center">Gestureller</h1>

<p align="center">
  Control Windows with hand gestures and turn air writing into typed text using a webcam.
</p>

<p align="center">
  <a href="https://github.com/HoonCheeHin/Gestureller/releases/download/Gestureller/Gestureller-v0.2.0-Windows-x64.zip"><img src="assets/download.svg" width="342" alt="Download Gestureller v0.2.0 for Windows x64"></a>
</p>

<p align="center">
  <a href="https://github.com/HoonCheeHin/Gestureller/releases/tag/Gestureller">Windows release</a> ·
  <a href="https://github.com/HoonCheeHin/Gestureller/archive/refs/heads/main.zip">Source code (ZIP)</a> ·
  <a href="#gesture-guide">Gesture guide</a> ·
  <a href="#run-from-source">Run from source</a>
</p>

I built Gestureller for my final year project to explore how people can use a PC when their hands are away from the keyboard and mouse. For example, you can change slides while presenting, scroll through a web page, or write a word in the air and insert it into a document.

![Auto Calibrate showing a left-hand drag from the pickup target to the drop target](assets/calibration.png)

*Auto Calibrate uses a virtual practice area. The simulated hand above shows a drag in progress. Practice gestures stay inside the app.*

## Get started on Windows

1. Download **[Gestureller-v0.2.0-Windows-x64.zip](https://github.com/HoonCheeHin/Gestureller/releases/download/Gestureller/Gestureller-v0.2.0-Windows-x64.zip)** (145 MB) and select **Extract All**. The portable build includes Python.
2. Open **Gestureller.exe**. Keep **GesturellerInk.exe** and the `_internal` folder beside it. The app starts the handwriting helper automatically.
3. Connect a webcam and allow desktop apps to use it. Choose **Auto Calibrate** to practise or **Start Tracking** to control the active application.
4. Keep your wrist and fingertips visible. Point at a target with your index finger, then pinch your thumb and index finger together and release to click.

**Stop Tracking** closes the camera, releases held buttons and exits writing mode. Pausing keeps the camera on so you can resume with a gesture.

## Gesture guide

These are the default controls for **General Desktop**. Left and right follow the camera preview. Release each pose before repeating it.

| Action | Gesture |
| --- | --- |
| Move the pointer | Point with either index finger. |
| Left click or double-click | Pinch thumb and index finger briefly, then release. Repeat quickly for a double-click. |
| Right click | Pinch thumb and middle finger, then release. |
| Drag and drop | Hold a click pinch, move your hand, then release. |
| Scroll up | Point your index finger up, push toward the camera, then pull back. |
| Scroll down | Make a fist, extend your index and middle fingers, then swipe up. Make a fist to reset. |
| Enter, browser Back or Forward | Fold four fingers and point your thumb up, left or right respectively. Hold for 0.6 seconds. |
| Backspace | Point your index finger left and thumb up. Fold the other fingers and hold for 0.6 seconds. |
| Pause or resume | Extend your index and little fingers, fold the middle and ring fingers and keep your thumb apart. Hold for 1 second. |

### Write a word in the air

1. Click in a text field. Touch your thumb to your little finger for **1 second** with the other three fingers straight to open writing mode.
2. Pinch your thumb and index finger to draw. Keep your ring or little finger extended. Release to lift the pen between strokes.
3. Check the suggested words on the transparent toolbar. Hold thumb and middle finger together for **0.35 seconds** to insert the selected word, or use thumb and ring finger to insert it with a space.
4. Use **Undo Stroke** to remove ink or **Backspace** to edit typed text. Repeat the thumb and little finger gesture to exit.

Handwriting uses Windows Ink and requires an installed handwriting language pack. Gestureller checks the target window before inserting text.

## Make it your own

| [Dashboard](assets/dashboard.png) | [Profiles](assets/profiles.png) | [Settings](assets/settings.png) |
| --- | --- | --- |
| [![Dashboard and gesture guide](assets/dashboard.png)](assets/dashboard.png) | [![Presentation gesture mappings](assets/profiles.png)](assets/profiles.png) | [![Auto Zoom and camera settings](assets/settings.png)](assets/settings.png) |
| See the active profile, detected gesture, frame rate and latency. | Assign shortcuts or switch between desktop, browsing, presentation and rhythm controls. | Adjust pointer smoothing, scroll distance, camera options and overlay opacity. |

**Auto Zoom** enlarges distant hands in the preview while detection uses the full camera frame. Up close, smaller movements take the pointer farther. If you hold one hand steady, Gestureller also tries to zoom out on supported cameras. With a fixed lens, move back if your hand leaves the frame.

Profiles, per-hand calibration and settings are stored in `%LOCALAPPDATA%\Gestureller\profiles.json`. Camera frames and handwriting are processed locally. The optional performance report records timing data without camera images or handwriting.

## How it works

Gestureller uses a pretrained MediaPipe model to locate 21 landmarks per hand. Python rules interpret movement, finger positions and hold times. For example, the pointer stays anchored while the fingers close for a click. Holding the pinch long enough switches to dragging.

| Module | Technology and role |
| --- | --- |
| [Camera and tracking](src/gestureller/vision.py) | OpenCV captures frames. MediaPipe Hands locates up to two hands and supplies the landmarks. |
| [Gesture recognition](src/gestureller/gestures.py) | Hand-relative distances, separate pinch and release thresholds, and exponential smoothing reduce jitter. |
| [Calibration](src/gestureller/calibration.py) and [Auto Zoom](src/gestureller/auto_zoom.py) | Calibration measures each hand separately. Palm size guides adjustments to preview scale and pointer reach. |
| [Tracking engine](src/gestureller/engine.py) and [Windows input](src/gestureller/input_injector.py) | A background worker applies profile mappings and sends mouse and keyboard events through the Windows `SendInput` API. |
| [Writing overlay](src/gestureller/writing_overlay.py) and [handwriting](src/gestureller/handwriting.py) | Tkinter displays strokes over the active application. A separate WinRT worker asks Windows Ink for text candidates. |
| [Desktop interface](src/gestureller/ui.py) | CustomTkinter and Pillow render the interface and camera preview. |

## Run from source

Use Windows x64 with Python 3.11 and Git. From PowerShell, run the following commands.

```powershell
git clone https://github.com/HoonCheeHin/Gestureller.git
Set-Location Gestureller
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe run.py
```

### Check the installation

The diagnostic loads MediaPipe on a blank frame. The [Auto Zoom tests](tests/test_auto_zoom.py) use simulated landmarks, camera drivers and desktop input. Both checks run with the webcam off.

```powershell
.\.venv\Scripts\python.exe run.py --diagnose --verify-vision
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

### Build the Windows app

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe -m PyInstaller packaging/Gestureller.spec
```

The [PyInstaller build](packaging/Gestureller.spec) creates `dist\Gestureller`. Keep the entire folder together when distributing it.
