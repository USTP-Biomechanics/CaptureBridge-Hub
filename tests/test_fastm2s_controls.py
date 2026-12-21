"""Exercise the Hub phone pane and local server without loading GPU libraries."""
import io
import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest.mock import Mock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fastm2s_client import Installation
from fastm2s_controls import AnglePicker, _angle_options
from fastm2s_view import COORDINATES, DEFAULT_ANGLES, JOINTS
from phone_stream import PhoneStreamConfig, PhoneStreamPane


def widgets(parent):
    for child in parent.winfo_children():
        yield child
        yield from widgets(child)


class ControlsTests(unittest.TestCase):
    def setUp(self):
        try:
            root = self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable ({exc})")
        self.addCleanup(root.destroy)
        root.geometry("720x640+20000+20000")
        self.phones = [dict(key=k, name="Phone", addr=(k, 0)) for k in ("one", "two")]
        self.stop_stream = Mock()
        self.worker = Mock(running=False)
        self.worker.poll.return_value = []
        self.install = Installation(Path("test"), Path("test/python.exe"), "3.8.1")
        self.preferences = Path(self.enterContext(tempfile.TemporaryDirectory())) / "angles.json"
        self.enterContext(patch("fastm2s_controls._angle_file", return_value=self.preferences))
        self.enterContext(patch("fastm2s_controls._load_selection", return_value="test"))
        self.detect = self.enterContext(patch("fastm2s_controls.find_installation", return_value=self.install))
        self.enterContext(patch("fastm2s_controls.WorkerClient", return_value=self.worker))
        self.enterContext(patch("phone_stream.UdpPhoneStreamReceiver"))
        self.pane = PhoneStreamPane(
            root, root, PhoneStreamConfig(frame_api=True, frame_api_port=0),
            lambda: self.phones, lambda c: c["name"], Mock(), self.stop_stream, Mock(),
        )
        self.addCleanup(self.pane.close)
        self.pane.frame.pack(fill="both", expand=True)
        self.controls = self.pane.fastm2s
        self.wait_scan()
        self.assertTrue(self.controls.action.instate(["disabled"]))
        for phone in self.phones:
            key = phone["key"]
            self.pane.client_vars[key].set(True)
            self.pane._on_toggle_client(key)
        self.controls.phone.current(1)

    def wait_scan(self):
        deadline = time.monotonic() + 2
        while self.controls._busy == "scan" and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.005)
        self.assertEqual(self.controls._busy, "")

    def start(self):
        controls = self.controls
        controls.action.invoke()
        self.worker.start.assert_called_once_with(self.install, controls.server.port, "two", sensor_calibration=True)
        buf = io.BytesIO()
        Image.new("RGB", (160, 90)).save(buf, "JPEG")
        controls._handle(dict(type="frame", state="live", time=1, mode="opensim",
                              angles={}, fps=20, latency=2, skipped=0), buf.getvalue())
        self.root.update()
        self.assertTrue(self.pane.panels["two"].analysis_active)
        self.assertFalse(self.pane.panels["one"].analysis_active)

    def test_selected_stream_only_and_independent_api(self):
        self.start()
        controls = self.controls
        server = controls.server
        self.assertNotEqual(server.port, self.pane.frame_api.port)
        self.assertFalse(controls.offer("one", b"", {}))
        self.assertTrue(controls.offer("two", b"", {}))
        self.assertEqual([item["name"] for item in server.phones()], ["two"])
        controls.action.invoke()
        self.assertEqual(server.sock.fileno(), -1)
        self.assertNotEqual(self.pane.frame_api.sock.fileno(), -1)
        self.assertFalse(self.pane.panels["two"].analysis_active)
        self.stop_stream.assert_not_called()

    def button(self, title):
        return next(w for w in widgets(self.controls._dialog)
                    if isinstance(w, (ttk.Checkbutton, ttk.Button)) and w.cget("text") == title)

    def test_graph_choices_apply_live_cancel_and_restore(self):
        self.start()
        controls = self.controls
        view = controls.view
        controls.settings()
        self.root.update()
        picker = next(w for w in widgets(controls._dialog) if isinstance(w, AnglePicker))
        self.assertEqual(picker.selected(), DEFAULT_ANGLES)
        self.button("Select all").invoke()
        self.assertEqual(picker.selected(), COORDINATES)
        self.button("Clear").invoke()
        for key in ("elbow_flex_l", "lumbar_rotation", "mtp_angle_r"):
            next(w for w in widgets(picker) if w.winfo_name() == key).invoke()
        selected = picker.selected()
        self.button("Apply").invoke()
        self.assertEqual(_angle_options()["selected"], selected)
        self.assertEqual([k for k, _ in view._plots], ["mtp_angle", "lumbar_rotation", "elbow_flex"])
        controls.settings()
        self.button("Defaults").invoke()
        self.button("Cancel").invoke()
        self.assertEqual(controls.options["selected"], selected)
        self.assertEqual(_angle_options()["selected"], selected)
        self.assertIs(controls.view, view)
        self.worker.start.assert_called_once()

    def test_feedback_picker_central_and_bilateral(self):
        self.controls.settings()
        self.root.update()
        joint, side = [w for w in widgets(self.controls._dialog) if isinstance(w, ttk.Combobox)]
        self.assertEqual(list(joint["values"]), list(JOINTS.values()))
        joint.set(JOINTS["lumbar_bending"])
        joint.event_generate("<<ComboboxSelected>>")
        self.assertTrue(side.instate(["disabled"]))
        self.assertEqual(side.get(), "")
        joint.set(JOINTS["arm_add"])
        joint.event_generate("<<ComboboxSelected>>")
        self.assertTrue(side.instate(["readonly"]))
        side.set("Left")
        self.button("Apply").invoke()
        self.assertEqual(_angle_options()["joint"], "arm_add")
        self.assertEqual(_angle_options()["side"], "l")

    def test_read_only_known_angles_and_handle_corrupt_preferences(self):
        self.preferences.write_text('{"selected":["pelvis_tx","elbow_flex_l","fake"]}')
        self.assertEqual(_angle_options()["selected"], ("elbow_flex_l",))
        self.preferences.write_text("invalid")
        self.assertEqual(_angle_options()["selected"], DEFAULT_ANGLES)

    def test_disconnect_closes_detached_view(self):
        self.start()
        self.controls._toggle_dock()
        self.pane.update_clients(self.phones[:1])
        self.worker.stop.assert_called_once()
        self.assertIsNone(self.controls.view)
        self.assertIsNone(self.controls.server)
        self.assertEqual(self.controls._selected_key(), "one")

    def test_lag_test_stops_analysis_until_preview_resumes(self):
        self.start()
        self.pane.set_display_suspended(True)
        self.assertIsNone(self.controls.active_key)
        self.assertTrue(self.controls.action.instate(["disabled"]))
        self.pane.set_display_suspended(False)
        self.assertTrue(self.controls.action.instate(["!disabled"]))
        self.assertIsNone(self.controls.active_key)

    def test_worker_failure_restores_raw_preview(self):
        self.start()
        self.controls._handle(dict(type="error", message="No GPU"), b"")
        self.assertIn("No GPU", self.controls._notice.get())
        self.assertIsNone(self.controls.server)
        self.assertFalse(self.pane.panels["two"].analysis_active)
        self.assertTrue(self.controls.action.instate(["!disabled"]))

    def test_declining_changed_installation_opens_no_server(self):
        self.controls._preferred = ""
        with patch("fastm2s_controls.messagebox.askokcancel", return_value=False):
            self.controls.action.invoke()
        self.worker.start.assert_not_called()
        self.assertIsNone(self.controls.server)

    def test_missing_installation_and_engine_setup(self):
        self.detect.return_value = None
        self.controls.scan()
        self.wait_scan()
        self.controls.action.invoke()
        self.assertIsNotNone(self.controls._dialog)
        self.worker.start.assert_not_called()
        self.detect.return_value = Installation(Path("test"), Path("python"), "3.8.1", "Missing engines", True)
        self.controls.scan()
        self.wait_scan()
        self.controls.action.invoke()
        self.worker.setup.assert_called_once_with(self.detect.return_value)
        self.assertIsNone(self.controls.server)
