"""The worker protocol and frame pairing can be tested without FastM2S or a GPU."""
import io
import json
import queue
import struct
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fastm2s_worker import _History, _MeshPreview, _commands, _draw_mesh, _send  # noqa: E402


def _result(index, **info):
    return SimpleNamespace(index=index, state="live", angles=None if info else {"pelvis_tilt": 1.0}, info=info)


class WorkerTests(unittest.TestCase):
    def test_fragmented_commands_and_shutdown(self):
        for end in (b'{"cmd":"stop"}\n', b''):
            commands = queue.SimpleQueue()
            stopped = threading.Event()
            chunks = [b'{"cmd":"mo', b'de","mode":"both"}\n{"cmd":"subject"}\n', end]
            with patch("os.set_blocking"), patch("os.read", side_effect=chunks):
                _commands(commands, stopped)
            self.assertTrue(stopped.is_set())
            self.assertEqual(commands.get_nowait(), {"cmd": "mode", "mode": "both"})
            self.assertEqual(commands.get_nowait(), {"cmd": "subject"})
            self.assertTrue(commands.empty())

    def test_progress_and_jpeg_framing(self):
        stream = io.BytesIO()
        jpeg = b"\xff\xd8\r\n\xff\xd9"
        _send(stream, {"type": "status", "message": "Loading..."})
        _send(stream, {"type": "frame", "index": 30}, jpeg)
        stream.seek(0)
        for kind, body in (("status", b""), ("frame", jpeg)):
            h, p = struct.unpack(">II", stream.read(8))
            self.assertEqual(json.loads(stream.read(h))["type"], kind)
            self.assertEqual(stream.read(p), body)
        self.assertEqual(stream.read(), b"")

    def test_delayed_solve_includes_the_same_image_and_mesh(self):
        history = _History(20)
        history.select(2, 0.1, "frame2", "mesh2", [_result(2, filling=True)])
        pair = history.select(4, 0.2, "frame4", "mesh4", [_result(2)])
        self.assertEqual(pair[:4], (2, 0.1, "frame2", "mesh2"))
        self.assertEqual(pair[-1], "live")
        self.assertIsNone(history.select(5, 0.25, "frame5", None, [_result(5, ik_pending=True)]))
        pair = history.select(16, 0.8, "frame16", None, [_result(5)])
        self.assertEqual(pair[2], "frame16")
        self.assertIsNone(pair[-2])
        self.assertEqual(pair[-1], "waiting")

    def test_tracking_gap_invalidates_late_results(self):
        history = _History(30)
        history.select(1, 0.01, "tracked", None, [_result(1)])
        self.assertEqual(history.select(2, 0.04, "lost", None, [_result(2, gap=True)])[-1], "gap")
        pair = history.select(3, 0.07, "new", None, [_result(1)])
        self.assertEqual(pair[2], "new")
        self.assertIsNone(pair[-2])

    def test_slow_phone_keeps_matching_solve_but_expires_stale_result(self):
        history = _History(5)
        history.select(2, 0.4, "matched", None, [_result(2, filling=True)])
        self.assertEqual(history.select(4, 0.8, "latest", None, [_result(2)])[2], "matched")
        self.assertEqual(history.select(6, 1.2, "fresh", None, [_result(2)])[2], "fresh")

    def test_front_and_back_of_closed_mesh_do_not_cancel(self):
        camera = SimpleNamespace(focal=40.0, cx=50, cy=50)
        vertices = np.float32([[-1, -1, 2], [0, 1, 2], [1, -1, 2], [0, 0, 4]])
        faces = np.array([[0, 1, 2], [1, 0, 3], [2, 1, 3], [0, 2, 3]])
        image = np.zeros((100, 100, 3), np.uint8)
        _draw_mesh(image, vertices, faces, camera, scale=1)
        self.assertTrue(image[42:48, 47:53].all())
        self.assertFalse(image[:20].any())

    def test_mesh_reuses_inference_and_ignores_calibration(self):
        calls = []

        def infer(images, boxes, K):
            calls.append(images)
            return [dict(pred_vertices=np.array([[1, 2, 3]]), pred_cam_t=np.array([0, 0, len(calls)]))]

        tap = _MeshPreview(SimpleNamespace(infer_frames=infer, batch_frames=1))
        tap.image = object()
        tap.infer_frames([tap.image], None, None)
        tap.infer_frames([object()], None, None)
        self.assertEqual(len(calls), 2)
        np.testing.assert_array_equal(tap.vertices, [[1, 2, 4]])
