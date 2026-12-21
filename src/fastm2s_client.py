"""Find a native FastM2S installation and run its worker outside the Hub process.

Discovery only reads metadata. The user chooses/trusts the installation in the UI.
No FastM2S, CUDA or OpenSim imports belong in the Hub's Python environment.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import signal
import struct
import subprocess
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname


@dataclass(frozen=True)
class Installation:
    root: Path
    python: Path
    version: str
    issue: str = ""
    can_setup: bool = False


def _editable_roots(home: Path):
    """Match the native installer's venv to its actual editable source checkout."""
    packages = home / "venv/Lib/site-packages"
    for path in packages.glob("*fastm2s*.pth"):
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if line.endswith("src") and Path(line).is_absolute():
                yield Path(line).parent.resolve()
    for path in packages.glob("fastm2s-*.dist-info/direct_url.json"):
        info = json.loads(path.read_text(encoding="utf-8"))
        url = urlsplit(info.get("url", ""))
        if url.scheme == "file" and not url.netloc and info.get("dir_info", {}).get("editable"):
            yield Path(url2pathname(url.path)).resolve()


def _inspect(root: Path) -> Installation:
    python = Path()
    version = "unknown"

    def incomplete(reason):
        return Installation(root, python, version, "Run install.bat in this folder. " + reason)

    try:
        package = root / "src/fastm2s"
        match = re.search(r"""__version__\s*=\s*['"]([^'"]+)""",
                          (package / "__init__.py").read_text(encoding="utf-8"))
        if match:
            version = match.group(1)
        if not (root / ".install").is_file():
            return incomplete("Missing .install")
        marker = (root / ".install").read_bytes()
        try:
            line = marker.decode("utf-8-sig")
        except UnicodeDecodeError:
            # install.bat writes redirected echo using the Windows console code page.
            if os.name != "nt":
                raise
            line = marker.decode("oem")
        mode, _, location = line.strip().partition(" ")
        if mode.lower() != "native" or not Path(location).is_absolute():
            return incomplete("Hub integration requires a native Windows installation.")
        home = Path(location)
        python = home / "venv/Scripts/python.exe"
        if not python.is_file():
            return incomplete("Missing Python environment")
        if set(_editable_roots(home)) != {root}:
            return incomplete("The Python environment does not point to this copy.")
        if not (package / "live/session.py").is_file():
            return incomplete("FastM2S Live is unavailable in this version.")
        resources = Path(os.environ.get("FASTM2S_RESOURCES", root / "resources"))
        manifest = json.loads((resources / "manifest.json").read_text(encoding="utf-8"))
        for item in manifest["files"]:
            path = resources / item["path"]
            if not path.is_file() or path.stat().st_size != item["size"]:
                return incomplete(f"Missing or incomplete {item['path']}")
        engines = Path(os.environ.get("FASTM2S_CACHE", Path.home() / ".cache/fastm2s")) / "engines"
        required = ("engines_live.json", "sam3d_body_full_b1.engine", "sam3d_body_full_b1.engine.json",
                    "yolo11m-pose_b1.engine")
        if any(not (engines / name).is_file() or not (engines / name).stat().st_size for name in required):
            return Installation(root, python, version, "Live engines need setup", can_setup=True)
        return Installation(root, python, version)
    except (OSError, ValueError, RuntimeError, TypeError, AttributeError, KeyError) as exc:
        return incomplete(str(exc))


def _candidates():
    launcher = shutil.which("fastm2s.bat")
    if launcher:
        yield Path(launcher).parent
    if local := os.environ.get("LOCALAPPDATA"):
        for home in Path(local).glob("[Ff]ast[Mm]2[Ss]*"):
            try:
                yield from _editable_roots(home)
            except (OSError, ValueError, RuntimeError, TypeError, AttributeError):
                continue
    yield Path.home() / "FastMesh2Sim"
    yield Path.home() / "Projects/FastMesh2Sim"
    yield Path(__file__).resolve().parent.parent.parent / "FastMesh2Sim"
    yield Path(Path.home().anchor) / "FastMesh2Sim"


def find_installation(preferred: str = "") -> Installation | None:
    """An explicit selection stays selected, including if it needs repair."""
    preferred = preferred or os.environ.get("FASTM2S_ROOT")
    if preferred:
        path = Path(os.path.expandvars(str(preferred).strip().strip('"'))).expanduser().resolve()
        return _inspect(path.parent if path.name.lower() == "fastm2s.bat" else path)
    choices = {}
    for path in _candidates():
        try:
            root = path.resolve()
            if root in choices or not (root / "fastm2s.bat").is_file():
                continue
            install = _inspect(root)
            modified = (root / ".install").stat().st_mtime if (root / ".install").is_file() else 0
            version = tuple(int(v) for v in re.findall(r"\d+", install.version)[:3])
            choices[root] = (install, (not install.issue, install.can_setup, version, modified))
        except (OSError, ValueError, RuntimeError):
            continue
    return max(choices.values(), key=lambda pair: pair[1])[0] if choices else None


_LENGTHS = struct.Struct(">II")
_WORKER = Path(__file__).with_name("fastm2s_worker.py").resolve()


def _messages(stream):
    while prefix := stream.read(_LENGTHS.size):
        if len(prefix) != _LENGTHS.size:
            raise ValueError("Incomplete FastM2S header")
        h, p = _LENGTHS.unpack(prefix)
        if not 0 < h <= 65536 or p > 32 * 1024 * 1024:
            raise ValueError("Bad FastM2S message length")
        header = json.loads(stream.read(h))
        if not isinstance(header, dict) or header.get("type") not in ("status", "error", "frame"):
            raise ValueError("Unknown FastM2S message")
        jpeg = stream.read(p)
        if len(jpeg) != p or bool(p) != (header["type"] == "frame"):
            raise ValueError("Invalid FastM2S image payload")
        yield header, jpeg


def _windows_job(process):
    """Closing this job also releases the GPU worker's Python and IK children."""
    import ctypes
    from ctypes import wintypes

    class Limits(ctypes.Structure):
        _fields_ = [
            ("timings", ctypes.c_int64 * 2), ("flags", wintypes.DWORD),
            ("working_set", ctypes.c_size_t * 2), ("processes", wintypes.DWORD),
            ("affinity", ctypes.c_size_t), ("priorities", wintypes.DWORD * 2),
            ("io_counters", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    job = wintypes.HANDLE(kernel.CreateJobObjectW(None, None))
    if not job:
        return None
    limits = Limits()
    limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, wintypes.HANDLE(int(process._handle)))):
        return lambda: kernel.CloseHandle(job)
    kernel.CloseHandle(job)
    return None


def _end_tree(process, close_job):
    if close_job:
        close_job()
    elif os.name == "nt":
        # Nested jobs can be disabled by the parent process.
        if process.poll() is None:
            taskkill = Path(os.environ["SystemRoot"]) / "System32/taskkill.exe"
            subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"], timeout=5,
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


class WorkerClient:
    """The UI only requests operations and drains notifications, never waits on I/O."""

    def __init__(self):
        self._lock = threading.Lock()
        self._events = deque(maxlen=32)
        self._frame = None
        self._running = False
        self._cancel = threading.Event()
        self._commands = queue.Queue(maxsize=32)

    @property
    def running(self):
        return self._running

    def start(self, installation: Installation, port: int, phone: str, *, sensor_calibration=False):
        if installation.issue:
            raise ValueError(installation.issue)
        if not phone or not 1 <= port <= 65535:
            raise ValueError("Choose a phone and valid local port.")
        args = [str(_WORKER), "--port", str(port), "--phone", phone]
        if sensor_calibration:
            args.append("--sensor-calibration")
        self._launch(installation, args, setup=False)

    def setup(self, installation: Installation):
        if installation.issue and not installation.can_setup:
            raise ValueError(installation.issue)
        self._launch(installation, ["-m", "fastm2s", "setup", "--live"], setup=True)

    def _launch(self, installation, args, setup):
        with self._lock:
            if self._running:
                raise RuntimeError("FastM2S is already running")
            self._events.clear()
            self._frame = None
            self._running = True
            self._cancel.clear()
            self._commands = queue.Queue(maxsize=32)
        # Keep the supervisor alive during normal Hub shutdown until cleanup is complete.
        supervisor = threading.Thread(target=self._run, args=(installation, args, setup),
                                      name="FastM2S supervisor", daemon=False)
        try:
            supervisor.start()
        except RuntimeError:
            self._running = False
            raise

    def send(self, cmd: str, **kwargs):
        if not self.running or self._cancel.is_set():
            return False
        try:
            self._commands.put_nowait((json.dumps(dict(cmd=cmd, **kwargs)) + "\n").encode())
            return True
        except queue.Full:
            return False

    def stop(self):
        self._cancel.set()

    def poll(self):
        with self._lock:
            messages = list(self._events)
            self._events.clear()
            if self._frame is not None:
                messages.append(self._frame)
                self._frame = None
            return messages

    def _notify(self, header, jpeg=b""):
        with self._lock:
            if header["type"] == "frame":
                self._frame = (header, jpeg)
            else:
                self._events.append((header, jpeg))

    def _run(self, installation, args, setup):
        cmd = [str(installation.python), "-I", "-u", *args]
        try:
            with subprocess.Popen(cmd, cwd=installation.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT if setup else subprocess.PIPE,
                                  start_new_session=os.name != "nt",
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
                result = self._supervise(process, setup)
        except Exception as exc:
            result = {"type": "error", "message": f"FastM2S failed: {exc}"}
        with self._lock:
            self._frame = None
            self._events.append((result, b""))
            self._running = False

    def _supervise(self, process, setup):
        close_job = _windows_job(process) if os.name == "nt" else None
        stderr = deque(maxlen=5)
        errors = []
        commands = self._commands
        done = threading.Event()

        def logs():
            stream = process.stdout if setup else process.stderr
            for line in iter(lambda: stream.readline(4096), b""):
                detail = line.decode(errors="replace").strip()
                if detail:
                    stderr.append(detail)
                    if setup:
                        self._notify({"type": "status", "message": detail})

        def receive():
            try:
                for header, jpeg in _messages(process.stdout):
                    if header["type"] == "error":
                        errors.append(header.get("message", "FastM2S error"))
                        break
                    self._notify(header, jpeg)
            except (ValueError, OSError) as exc:
                errors.append(str(exc))
            finally:
                done.set()

        def write():
            try:
                while not done.is_set():
                    if self._cancel.is_set():
                        process.stdin.write(b'{"cmd":"stop"}\n')
                        process.stdin.flush()
                        return
                    try:
                        message = commands.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    process.stdin.write(message)
                    process.stdin.flush()
            except (OSError, ValueError):
                return

        pipes = []
        try:
            for target in ([logs] if setup else [logs, receive, write]):
                thread = threading.Thread(target=target, daemon=True)
                thread.start()
                pipes.append(thread)
            while process.poll() is None and not self._cancel.wait(0.1) and not done.is_set():
                pass
            if process.poll() is None and not setup:
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            done.set()
            try:
                _end_tree(process, close_job)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                for thread in pipes:
                    thread.join(timeout=1)
        if self._cancel.is_set():
            return {"type": "stopped", "message": "FastM2S stopped"}
        if setup and process.returncode == 0:
            return {"type": "ready", "message": "Live engines ready"}
        detail = errors[-1] if errors else "\n".join(stderr)
        return {"type": "error", "message": detail or f"FastM2S exited (code {process.returncode})"}
