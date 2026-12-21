"""FastM2S discovery, framed pipe and cancellation tests without GPU dependencies."""
from __future__ import annotations

import io
import json
import os
import socket
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import fastm2s_client as fm  # noqa: E402


class InstallationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.cache = self.work / "cache"
        self.local = self.work / "local"
        env = patch.dict(os.environ, {"FASTM2S_CACHE": str(self.cache),
                                      "LOCALAPPDATA": str(self.local), "FASTM2S_ROOT": ""})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("FASTM2S_RESOURCES", None)
        self.engines = self.cache / "engines"
        self.engines.mkdir(parents=True)
        for name in ("engines_live.json", "yolo11m-pose_b1.engine", "sam3d_body_full_b1.engine",
                     "sam3d_body_full_b1.engine.json"):
            (self.engines / name).write_bytes(b"engine")

    def _install(self, version="3.8.1", direct=False):
        root = self.work / f"FastMesh2Sim ({version})"
        home = self.local / f"FastM2S-{version}"
        site = home / "venv/Lib/site-packages"
        site.mkdir(parents=True)
        (home / "venv/Scripts").mkdir()
        (home / "venv/Scripts/python.exe").touch()
        (root / "src/fastm2s/live").mkdir(parents=True)
        (root / "src/fastm2s/live/session.py").touch()
        (root / "src/fastm2s/__init__.py").write_text(f'__version__ = "{version}"')
        (root / "fastm2s.bat").touch()
        (root / ".install").write_text(f"native {home}\n", encoding="utf-8")
        (root / "resources").mkdir()
        (root / "resources/model").write_bytes(b"test")
        (root / "resources/manifest.json").write_text('{"files":[{"path":"model","size":4}]}')
        if direct:
            target = site / f"fastm2s-{version}.dist-info/direct_url.json"
            target.parent.mkdir()
            target.write_text(json.dumps({"url": root.as_uri(), "dir_info": {"editable": True}}))
        else:
            (site / f"__editable__.fastm2s-{version}.pth").write_text(str(root / "src"), encoding="utf-8")
        return root

    def test_explicit_folder_and_bat(self):
        root = self._install()
        selected = fm.find_installation(str(root / "fastm2s.bat"))
        self.assertEqual(selected, fm.find_installation(str(root)))
        self.assertEqual((selected.root, selected.version, selected.issue), (root, "3.8.1", ""))
        self.assertTrue(selected.python.is_file())

    def test_prefers_highest_ready_version_and_recognizes_stale_environment(self):
        newer = self._install("3.10.1", direct=True)
        older = self._install("3.8.1")
        self.assertIn(newer, list(fm._candidates()))
        with patch.object(fm, "_candidates", return_value=[older, newer]):
            self.assertEqual(fm.find_installation().root, newer)
            (newer / ".install").write_bytes((older / ".install").read_bytes())
            self.assertEqual(fm.find_installation().root, older)
            self.assertIn("does not point", fm.find_installation(str(newer)).issue)

    def test_incomplete_installation_vs_missing_engines(self):
        root = self._install()
        os.environ["FASTM2S_ROOT"] = str(root)
        (self.engines / "engines_live.json").unlink()
        self.assertTrue(fm.find_installation().can_setup)
        (root / "resources/model").write_bytes(b"bad")
        self.assertFalse(fm.find_installation().can_setup)
        self.assertIn("incomplete model", fm.find_installation().issue)
        (root / ".install").write_text("wsl Ubuntu")
        self.assertIn("native Windows", fm.find_installation().issue)
        (root / ".install").unlink()
        self.assertIn("install.bat", fm.find_installation().issue)

    def test_empty(self):
        with patch.object(fm, "_candidates", return_value=[]):
            self.assertIsNone(fm.find_installation())


class WorkerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.inst = fm.Installation(self.work, Path(sys.executable), "test")
        self.script = self.work / "stub.py"
        self.client = fm.WorkerClient()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.client.stop()
        self.wait(lambda: not self.client.running)

    def wait(self, condition, timeout=10):
        end = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > end:
                self.fail("FastM2S worker timed out")
            time.sleep(0.02)

    def start(self, code):
        self.script.write_text(code, encoding="utf-8")
        with patch.object(fm, "_WORKER", self.script):
            self.client.start(self.inst, 47800, "phone & name")

    def test_protocol_rejects_bad_frames(self):
        for data in (b"partial", struct.pack(">II", 70000, 0), struct.pack(">II", 2, 1 << 30),
                     struct.pack(">II", 16, 1) + b'{"type":"frame"}'):
            with self.assertRaises(ValueError):
                list(fm._messages(io.BytesIO(data)))

    def test_controls_keep_only_latest_frame_and_clean_shutdown(self):
        self.start("""
import sys, json, struct
def emit(header, image=b''):
    raw = json.dumps(header).encode()
    sys.stdout.buffer.write(struct.pack('>II',len(raw),len(image)) + raw + image)
for i in range(50):
    emit(dict(type='frame', index=i), b'jpeg')
for line in sys.stdin:
    msg = json.loads(line)
    if msg['cmd']=='stop': break
    emit(dict(type='status', message=msg['cmd'], phone=sys.argv[-1]))
""")
        with self.assertRaises(RuntimeError):
            self.client.start(self.inst, 47800, "phone")
        self.client.send("camera")
        self.wait(lambda: bool(self.client._events))
        events = self.client.poll()
        self.assertEqual(events[0][0]["message"], "camera")
        self.assertEqual(events[0][0]["phone"], "phone & name")
        self.assertEqual(events[1:], [({"type": "frame", "index": 49}, b"jpeg")])
        self.assertEqual(self.client.poll(), [])
        self.shutdown()
        self.assertEqual(self.client.poll()[-1][0]["type"], "stopped")

    def test_crash_reports_stderr_and_can_restart(self):
        self.start("raise RuntimeError('missing engine')")
        self.wait(lambda: not self.client.running)
        header, _ = self.client.poll()[-1]
        self.assertEqual(header["type"], "error")
        self.assertIn("missing engine", header["message"])
        self.start("import sys; sys.stdin.readline()")
        self.shutdown()

    def test_setup_progress_and_completion(self):
        original = fm.subprocess.Popen
        self.script.write_text("print('Preparing live engines')")
        def setup_stub(cmd, **kwargs):
            self.assertEqual(cmd[-4:], ["-m", "fastm2s", "setup", "--live"])
            return original([sys.executable, "-I", "-u", str(self.script)], **kwargs)

        with patch.object(fm.subprocess, "Popen", side_effect=setup_stub):
            self.client.setup(self.inst)
            self.wait(lambda: not self.client.running)
        self.assertEqual([h["type"] for h, data in self.client.poll()], ["status", "ready"])

    def test_forced_stop_releases_child_process(self):
        # The child holds a loopback socket as a probe for leaked IK workers.
        self.start("""
import subprocess, sys, time
subprocess.Popen([sys.executable,'-c', '''
import socket, time
s=socket.socket()
s.bind(('127.0.0.1',0))
s.listen()
with open('port','w') as f: f.write(str(s.getsockname()[1]))
time.sleep(20)
'''])
time.sleep(20)
""")
        path = self.work / "port"
        self.wait(lambda: path.is_file() and path.stat().st_size)
        port = int(path.read_text())
        self.shutdown()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))


if __name__ == "__main__":
    unittest.main()
