"""Synthetic frames, landmarks and camera controls. No live input or webcam."""
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from gestureller.auto_zoom import AutoZoom
from gestureller.config import AppConfig, TrackingSettings
from gestureller.engine import TrackingEngine
from gestureller.gestures import Point3D, RecognitionResult, map_camera_to_screen
from gestureller.profiles import ProfileManager
from gestureller.vision import CameraHandler, DetectionFrame


def palm(size, x=0.5, y=0.48):
    points = [Point3D(x, y)] * 21
    points[0] = Point3D(x, y + size)
    points[5] = Point3D(x - size / 5, y)
    points[17] = Point3D(x + size / 5, y)
    points[8] = Point3D(x, y - size * 0.8)
    return points


class ZoomTests(unittest.TestCase):
    def setUp(self):
        self.zoom = AutoZoom()
        self.camera = Mock(return_value=False)
        self.notify = Mock()
        self.frame = np.zeros((360, 640, 3), dtype=np.uint8)
        self.now = 0.0

    def feed(self, points, count=40, **options):
        args = dict(mirror=False, locked=False, single_hand=True, idle=True,
                    zoom_out=self.camera, notify=self.notify)
        args.update(options)
        for _ in range(count):
            result = self.zoom.update(points, self.frame, self.now, **args)
            self.now += 1 / 30
        return result

    def test_far_preview_includes_mirrored_hand_without_altering_the_frame(self):
        for mirror in (True, False):
            self.zoom.reset()
            points = palm(0.08, x=0.15)
            original = points.copy()
            x = round((0.85 if mirror else 0.15) * 640)
            self.frame.fill(0)
            self.frame[172, x] = 255
            view = self.feed(points, mirror=mirror)
            self.assertLess(view.shape[0], 300)
            self.assertAlmostEqual(view.shape[1] / view.shape[0], 16/9, delta=0.01)
            self.assertTrue(np.shares_memory(view, self.frame))
            self.assertEqual(view.sum(), 765)
            self.assertEqual(points, original)
            self.assertEqual(self.zoom.pointer(.6, .85), (.6, .85))
        self.camera.assert_not_called()

    def test_edge_and_second_hand_restore_full_view(self):
        self.feed(palm(.08))
        self.assertIs(self.feed(palm(.08, x=.025), 1), self.frame)
        self.feed(palm(.08))
        self.assertIs(self.feed(palm(.08), 1, single_hand=False), self.frame)
        self.feed(palm(.4), single_hand=False)
        self.camera.assert_not_called()
        self.notify.assert_not_called()

    def test_ordinary_distance_and_finger_curl_do_not_change_reach(self):
        hand = palm(.17)
        for tip in (.35, .45, .23):
            hand[8] = Point3D(.53, tip)
            self.assertIs(self.feed(hand), self.frame)
            self.assertEqual(self.zoom.pointer(.6, .85), (.6, .85))
        self.camera.assert_not_called()

    def test_near_hand_can_reach_screen_bottom_with_less_motion(self):
        self.feed(palm(.34), 2)
        first = self.zoom.pointer(.68, .85)[1]
        self.feed(palm(.34), 70)
        y, gain = self.zoom.pointer(.68, .85)
        self.assertLess(.85, first)
        self.assertLess(first, gain)
        self.assertLessEqual(gain, 1.36)
        self.assertLess(map_camera_to_screen(.5, .68, 1920, 1080, sensitivity=.85)[1], 1080-1)
        for mirror in (False, True):
            self.assertEqual(map_camera_to_screen(.5, y, 1920, 1080, mirror=mirror,
                                                  sensitivity=gain)[1], 1079)
        self.feed(palm(.16), 90)
        self.assertAlmostEqual(self.zoom.pointer(.68, .85)[1], .85, places=4)

    def test_locks_freeze_reach_and_loss_cancels_pending_zoom(self):
        self.feed(palm(.31), 14)
        before = self.zoom.pointer(.4, .85)
        self.feed(palm(.4), 40, locked=True)
        self.assertEqual(before, self.zoom.pointer(.4, .85))
        self.feed(palm(.4), 14)
        self.zoom.reset()
        self.assertEqual(self.zoom.pointer(.4, .85), (.4, .85))
        self.feed(palm(.4), 14)
        self.camera.assert_not_called()
        self.notify.assert_not_called()

    def test_camera_waits_for_steady_idle_hand_and_limits_step_rate(self):
        for x in (.35, .45, .55, .65):
            self.feed(palm(.30, x=x), 12)
        self.feed(palm(.30), 30, idle=False)
        self.feed(palm(.30), 16)
        self.camera.assert_not_called()
        self.feed(palm(.30), 12)
        self.camera.assert_called_once_with()
        self.feed(palm(.30), 21)
        self.assertEqual(self.camera.call_count, 2)

    def test_warnings_debounce_do_not_repeat_and_clear(self):
        self.feed(palm(.38), 12)
        self.notify.assert_not_called()
        self.feed(palm(.38), 300)
        self.notify.assert_called_once_with("Hand too close. Move back slightly.")
        self.feed(palm(.17))
        self.assertFalse(self.zoom.hint)
        self.feed(palm(.16, x=.05))
        self.assertIn("edge", self.zoom.hint)
        self.assertEqual(self.notify.call_count, 2)


class CameraTests(unittest.TestCase):
    def setUp(self):
        self.handler = CameraHandler(TrackingSettings())
        self.capture = self.handler._capture = Mock()
        self.capture.set.return_value = True

    def test_never_write_to_an_unsupported_driver(self):
        for zoom in (0, -1, float("nan"), OSError("no camera control")):
            self.setUp()
            self.capture.get.side_effect = [zoom]
            self.assertFalse(self.handler.zoom_out())
            self.assertFalse(self.handler.zoom_out())
            self.handler.close_camera()
            self.capture.set.assert_not_called()
            self.capture.release.assert_called_once()

    def test_rejected_or_ignored_driver_write_is_not_retried(self):
        for accepted in (True, False):
            self.setUp()
            self.capture.get.return_value = 100
            self.capture.set.return_value = accepted
            self.assertFalse(self.handler.zoom_out())
            self.assertFalse(self.handler.zoom_out())
            self.handler.close_camera()
            self.capture.set.assert_called_once_with(cv2.CAP_PROP_ZOOM, 95)

    def test_camera_restores_original_zoom_on_close(self):
        self.capture.get.side_effect = [200, 190, 190, 180, 180]
        self.assertTrue(self.handler.zoom_out())
        self.assertTrue(self.handler.zoom_out())
        self.handler.close_camera()
        self.assertEqual([call.args[1] for call in self.capture.set.call_args_list], [190, 180, 200])
        self.capture.release.assert_called_once()

    def test_read_error_rolls_back_attempt(self):
        self.capture.get.side_effect = [200, OSError("cannot verify")]
        self.assertFalse(self.handler.zoom_out())
        self.assertEqual(self.capture.set.call_args.args[1], 200)
        self.handler.close_camera()
        self.capture.release.assert_called_once()

    def test_external_zoom_change_is_preserved(self):
        self.capture.get.side_effect = [200, 190, 150]
        self.assertTrue(self.handler.zoom_out())
        self.handler.close_camera()
        self.capture.set.assert_called_once_with(cv2.CAP_PROP_ZOOM, 190)

    def test_disabled_mode_does_not_query_zoom(self):
        self.handler.settings.auto_zoom = False
        self.assertFalse(self.handler.zoom_out())
        self.handler.close_camera()
        self.capture.get.assert_not_called()
        self.capture.set.assert_not_called()


class IntegrationTests(unittest.TestCase):
    def test_old_config_and_saved_setting_preserve_mappings(self):
        payload = AppConfig.default().to_dict()
        del payload["settings"]["auto_zoom"]
        payload["profiles"]["General Desktop"]["mappings"]["pinch"] = "shortcut:Ctrl+F"
        config = AppConfig.from_dict(payload)
        self.assertTrue(config.settings.auto_zoom)
        schema = json.loads((ROOT / "profiles.schema.json").read_text())
        self.assertEqual(schema["properties"]["settings"]["properties"]["auto_zoom"],
                         {"type": "boolean", "default": True})
        with tempfile.TemporaryDirectory() as directory:
            manager = ProfileManager(Path(directory) / "profiles.json")
            config.settings.auto_zoom = False
            manager.save_profiles(config)
            saved = manager.load_profiles()
            self.assertFalse(saved.settings.auto_zoom)
            self.assertEqual(saved.to_dict()["profiles"], payload["profiles"])
        for invalid in ("false", 1, None):
            with self.assertRaisesRegex(ValueError, "auto_zoom"):
                TrackingSettings(auto_zoom=invalid).validate()

    def test_engine_disables_camera_adjustment_outside_normal_tracking(self):
        for mode in ("disabled", "pause", "writing", "confirm", "active"):
            with self.subTest(mode=mode), patch("gestureller.engine.CameraHandler") as camera, \
                    patch("gestureller.engine.InputInjector") as injector, \
                    patch("gestureller.engine.GestureDetector") as detector, \
                    patch("gestureller.engine.WindowMonitor") as monitor, \
                    patch("gestureller.engine.GestureRecognizer") as recognizer, \
                    patch("gestureller.engine.time.perf_counter", side_effect=(i / 30 for i in range(1000))):
                manager = ProfileManager()
                manager.config.settings.auto_zoom = mode != "disabled"
                manager.config.settings.performance_logging = False
                engine = TrackingEngine(manager)
                monitor.return_value.current = ("General Desktop", 0)
                injector.return_value.screen_size.return_value = (1920, 1080)
                rec = recognizer.return_value
                rec.paused, rec.writing_mode = mode == "pause", mode == "writing"
                rec.update.return_value = RecognitionResult([], "Point", Point3D(.5, .68), 1.0,
                    hold_progress=0.2 if mode == "confirm" else None, neutral_pointer=True)
                detector.return_value.detect_landmarks.return_value = DetectionFrame(
                    np.zeros((180, 320, 3), dtype=np.uint8), palm(.34))
                snapshots = []

                def publish(snapshot):
                    snapshots.append(snapshot)
                    if len(snapshots) == 30:
                        engine._stop.set()

                engine._publish = publish
                engine._run()
                self.assertFalse(snapshots[-1].error, snapshots[-1].error)
                self.assertEqual(camera.return_value.zoom_out.called, mode == "active")
                self.assertEqual(round(snapshots[-1].cursor[1]) == 1079, mode == "active")
                if mode in ("pause", "writing"):
                    injector.return_value.move_mouse.assert_not_called()
                camera.return_value.close_camera.assert_called_once()


if __name__ == "__main__":
    unittest.main()
