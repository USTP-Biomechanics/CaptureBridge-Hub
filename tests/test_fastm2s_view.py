"""FastM2S preview tests. No camera, FastM2S installation or GPU required."""
import io
import sys
import tkinter as tk
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fastm2s_view import LiveView, _layout, _reading  # noqa: E402


class DisplayTests(unittest.TestCase):
    def test_select_joint_and_side(self):
        angles = {"knee_angle_l": 0.0, "knee_angle_r": 32, "pelvis_tilt": -12, "hip_flexion_l": float("nan")}
        self.assertEqual(_reading(angles, "knee_angle", "r"), 32)
        self.assertEqual(_reading(angles, "knee_angle", "l"), 0)
        self.assertEqual(_reading(angles, "pelvis_tilt", "l"), -12)
        self.assertIsNone(_reading(angles, "hip_flexion", "l"))
        self.assertIsNone(_reading(None, "knee_angle", "r"))

    def test_layout_preserves_video_area(self):
        self.assertEqual(_layout(500, 300, False, False), ((500, 300), None))
        self.assertEqual(_layout(120, 80, True, False), ((120, 80), None))
        for w, h in ((340, 480), (960, 540), (480, 240), (1920, 1080)):
            (vw, vh), (x, y, pw, ph) = _layout(w, h, False, True)
            self.assertEqual((x + pw, y + ph), (w, h))
            self.assertEqual(vw * vh + pw * ph, w * h)
            self.assertGreater(min(vw, vh, pw, ph), 0)


class ViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.root = tk.Tk()
        except tk.TclError as exc:
            raise unittest.SkipTest(f"Tk display unavailable ({exc})")
        cls.root.geometry("840x540+20000+20000")
        buf = io.BytesIO()
        img = Image.new("RGB", (240, 320), "red")
        img.paste("blue", (120, 0, 240, 320))
        img.save(buf, "JPEG")
        cls.jpeg = buf.getvalue()

    @classmethod
    def tearDownClass(cls):
        cls.root.destroy()

    def setUp(self):
        self.docked = []
        self.view = LiveView(self.root, lambda: self.docked.append(1), lambda: None, lambda: None, lambda: None)
        self.view.pack(fill="both", expand=True)
        self.root.update()
        self.header = dict(state="live", time=1.0, mode="opensim", latency=2, fps=20.0, skipped=0,
                           angles={"knee_angle_r": 42.0, "knee_angle_l": 3.0})
        self.view.show_frame(self.header, self.jpeg)

    def tearDown(self):
        self.view.close()
        self.root.update()

    def labels(self):
        canvas = self.view._active
        return [canvas.itemcget(i, "text") for i in canvas.find_all() if canvas.type(i) == "text"]

    def test_detach_fullscreen_and_dock_reuse_history(self):
        self.view.detach()
        self.view._detached.geometry("+20000+20000")
        self.root.update()
        detached = self.view._detached
        self.view.detach(fullscreen=True)
        self.assertIs(self.view._detached, detached)
        self.assertTrue(detached.attributes("-fullscreen"))
        self.view._set_fullscreen(False)
        self.view.show_frame(dict(self.header, time=1.1), self.jpeg)
        self.view.attach()
        self.view.attach()
        self.assertEqual(self.docked, [1])
        self.assertFalse(self.view.detached)
        self.assertEqual(len(self.view._history), 2)
        self.assertIn("R 42°", self.labels())

    def test_feedback_mirrors_video_but_preserves_side(self):
        self.view.configure_view(angles=False, performance=False, feedback=True, mirror=True,
                                 joint="knee_angle", side="r", target_min=35, target_max=45)
        self.assertIn("Right knee flexion", self.labels())
        self.assertIn("In range", self.labels())
        self.assertIn("42.0°", self.labels())
        self.assertFalse(any("fps" in label for label in self.labels()))
        photo = self.view._photo
        self.assertAlmostEqual(photo.width() / photo.height(), 0.75, places=2)
        red, _, blue = self.root.tk.call(str(photo), "get", 5, 5)
        self.assertGreater(blue, red)
        self.view.show_frame(dict(self.header, state="gap", time=2.0), self.jpeg)
        self.assertNotIn("42.0°", self.labels())
        self.assertIn("Waiting for pose", self.labels())

    def test_history_and_stale_images(self):
        for t in (2, 3, 5, 7, 7):
            self.view.show_frame(dict(self.header, time=t), self.jpeg)
        self.assertEqual([stamp for stamp, _ in self.view._history], [2, 3, 5, 7])
        self.view.show_frame(dict(self.header, time=0.1), self.jpeg)
        self.assertEqual(len(self.view._history), 1)
        self.view.reset_history()
        self.assertFalse(self.view._history)
        self.view.show_status("Loading")
        self.assertEqual(self.labels(), ["Loading"])
        self.assertIsNone(self.view._image)
        self.assertIsNone(self.view._photo)
        self.view.show_frame(self.header, b"broken")
        self.assertIsNone(self.view._image)

    def test_close_cancels_pending_resize(self):
        self.view.detach()
        self.view._resize(None)
        self.view.close()
        self.root.update()
        self.assertFalse(self.view.detached)
        self.assertFalse(self.docked)
        self.assertFalse(self.view.winfo_exists())
