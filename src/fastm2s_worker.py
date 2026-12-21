"""Hub sidecar, run with the selected FastM2S installation's Python.

The Hub sends commands as JSON lines on stdin. Stdout carries length-prefixed
JSON and a matching JPEG, or JSON alone for status and errors. The model and
OpenSim libraries stay out of the Hub process.
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import os
import queue
import struct
import tempfile
import threading
import time


MODES = ("original", "skeleton", "opensim", "mesh", "both")


def _result_pipe():
    # Reserve the original pipe before importing native libraries that print to fd 1.
    output = os.dup(1)
    os.dup2(2, 1)
    if os.name == "nt":
        import ctypes
        import msvcrt

        msvcrt.setmode(output, os.O_BINARY)
        ctypes.windll.kernel32.SetStdHandle(-11, ctypes.c_void_p(msvcrt.get_osfhandle(1)))
    return os.fdopen(output, "wb")


def _send(pipe, header, jpeg=b""):
    data = json.dumps(header, separators=(",", ":"), allow_nan=False).encode("utf-8")
    pipe.write(struct.pack(">II", len(data), len(jpeg)))
    pipe.write(data)
    pipe.write(jpeg)
    pipe.flush()


def _commands(commands, stopped):
    # A blocking CRT pipe read on Windows can hold the descriptor lock while
    # native libraries initialize. Python 3.12 supports nonblocking pipes.
    try:
        os.set_blocking(0, False)
        pending = b""
        while not stopped.is_set():
            try:
                data = os.read(0, 4096)
            except BlockingIOError:
                stopped.wait(0.03)
                continue
            if not data:
                return
            *lines, pending = (pending + data).split(b"\n")
            for line in lines:
                try:
                    command = json.loads(line)
                except ValueError:
                    continue
                if isinstance(command, dict):
                    if command.get("cmd") == "stop":
                        return
                    commands.put(command)
    except BrokenPipeError:
        pass
    finally:
        stopped.set()  # the Hub also owns the lifetime of the worker via EOF


class _MeshPreview:
    """Keep the live estimator's own camera-space mesh without a second inference."""

    def __init__(self, estimator):
        self.estimator = estimator
        self.batch_frames = estimator.batch_frames
        self.image = self.vertices = None

    def infer_frames(self, images, boxes, K):
        frames = self.estimator.infer_frames(images, boxes, K)
        # Background calibration calls the same estimator on other images.
        if len(images) == 1 and images[0] is self.image:
            self.vertices = frames[0]["pred_vertices"] + frames[0]["pred_cam_t"]
        return frames


class _History:
    """Pair delayed solves with their own video and mesh. Never reuse a previous lock."""

    def __init__(self, fps):
        self.limit = max(0.3, 3 / fps)
        self.recent = collections.OrderedDict()
        self.last = None

    def clear(self):
        self.recent.clear()
        self.last = None

    def select(self, index, stamp, image, vertices, results):
        self.recent[index] = (stamp, image, vertices)
        while len(self.recent) > 40 or stamp - next(iter(self.recent.values()))[0] > self.limit:
            self.recent.popitem(last=False)

        for result in reversed(results):
            if result.state != "live" or result.info.get("gap"):
                self.clear()
                state = "gap" if result.info.get("gap") else result.state
                return index, stamp, image, None, result, state
            if result.angles is not None and result.index in self.recent:
                t, frame, mesh = self.recent[result.index]
                self.last = t
                return result.index, t, frame, mesh, result, "live"

        # A normal pending solve should not cause a flicker between skeleton
        # and bones. Resume current video promptly when the solver stalls.
        if self.last is not None and stamp - self.last <= self.limit:
            return None
        current = next((r for r in results if r.index == index), None)
        return index, stamp, image, vertices, current, "waiting"


def _draw_mesh(view, vertices, faces, camera, scale):
    """Shade the outward faces only. Filling both sides together creates parity holes."""
    import cv2
    import numpy as np

    valid = np.isfinite(vertices).all(axis=1) & (vertices[:, 2] > 0.05)
    if not valid.all():
        faces = faces[valid[faces].all(axis=1)]
    a, b, c = vertices[faces].transpose(1, 0, 2)
    normals = np.cross(b - a, c - a)
    front = np.einsum("ij,ij->i", a, normals) < 0
    if not front.any():
        return
    normals = normals[front]
    light = np.array([-0.4, -0.5, -0.75], np.float32)
    shade = (normals @ light) / np.maximum(np.linalg.norm(normals, axis=1), 1e-10)
    levels = (np.clip(shade, 0, 1) * 5).round().astype(np.uint8)
    uv = np.zeros((len(vertices), 2), dtype=np.int32)
    xy = vertices[valid, :2] / vertices[valid, 2:3]
    uv[valid] = np.rint((xy * camera.focal + (camera.cx, camera.cy)) * scale)
    surface = faces[front]
    # Paint closer surfaces last, keeping even-odd polygon batches small.
    order = np.argsort(-vertices[surface, 2].mean(axis=1))
    triangles = uv[surface[order]]
    levels = levels[order]
    layer = view.copy()
    for start in range(0, len(order), 1500):
        batch = triangles[start:start + 1500]
        brightness = levels[start:start + 1500]
        for i in range(6):
            patches = batch[brightness == i]
            if len(patches):
                cv2.fillPoly(layer, list(patches), (95 + 32*i, 65 + 30*i, 25 + 13*i))
    cv2.addWeighted(layer, 0.65, view, 0.35, 0, dst=view)


def _render(image, result, vertices, faces, camera, triangles, mode):
    import cv2
    import numpy as np
    from fastm2s.live.window import COCO_EDGES, draw_bones

    h, w = image.shape[:2]
    scale = min(1.0, 1280 / max(w, h))
    view = cv2.resize(image, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
    if mode == "original":
        return view
    mesh = vertices is not None and mode in ("mesh", "both")
    bones = getattr(result, "bones", None)
    if mesh:
        _draw_mesh(view, vertices, faces, camera, scale)
    if bones is not None and mode in ("opensim", "both"):
        draw_bones(view, bones, triangles, camera, scale)
    elif not mesh and getattr(result, "keypoints", None) is not None:
        kp = result.keypoints
        for a, b in COCO_EDGES:
            if min(kp[a, 2], kp[b, 2]) > 0.3:
                p, q = np.rint(kp[[a, b], :2] * scale).astype(np.int32)
                cv2.line(view, p, q, (250, 245, 100), 2, cv2.LINE_AA)
    return view


def _receive(port, phone, ready, latest, stopped):
    """Read continuously, including while TensorRT is warming up."""
    try:
        from fastm2s.live.hub import HubSource

        source = HubSource(f"127.0.0.1:{port}", phone)
        ready.put(source.fps)
        for frame in source.frames():
            if stopped.is_set():
                return
            latest.append((*frame, getattr(source, "calibration", None)))
        raise ConnectionError("The Hub frame stream ended.")
    except Exception as exc:
        ready.put(exc)


def _run(args, pipe, stopped, commands):
    _send(pipe, {"type": "status", "message": "Checking FastM2S live engines..."})
    import cv2
    from fastm2s.console import silence_libraries
    from fastm2s.engines import check_live
    from fastm2s.live.session import LiveSession
    from fastm2s.resources import Resources

    silence_libraries()
    resources = Resources.default()
    yolo, body = check_live(resources)
    if stopped.is_set():
        return
    ready = queue.SimpleQueue()
    latest = collections.deque(maxlen=1)
    _send(pipe, {"type": "status", "message": "Waiting for phone frames..."})
    threading.Thread(target=_receive, args=(args.port, args.phone, ready, latest, stopped), daemon=True).start()
    while not stopped.is_set():
        try:
            fps = ready.get(timeout=0.1)
            if isinstance(fps, Exception):
                raise fps
            break
        except queue.Empty:
            pass
    else:
        return
    _send(pipe, {"type": "status", "message": "Loading FastM2S and OpenSim..."})
    with tempfile.TemporaryDirectory(prefix="capturebridge_live_", ignore_cleanup_errors=True) as work:
        sensors = args.sensor_calibration and hasattr(LiveSession, "push_phone")
        options = {"phone_calibration": True} if sensors else {}
        session = LiveSession(resources, yolo, body, fps, work=work, ik_process=True, background=True,
                              overlay=True, **options)
        try:
            if hasattr(session, "align_arms"):
                session.align_arms = True
            history = _History(fps)
            session.mesh = mesh = _MeshPreview(session.mesh)
            faces = session.chain.mhr.faces
            mode = args.mode
            previous = previous_size = None
            skipped = 0
            times = collections.deque(maxlen=40)
            last_input = time.monotonic()
            while not stopped.is_set():
                if not ready.empty():
                    raise ready.get()
                while not commands.empty():
                    command = commands.get()
                    cmd = command.get("cmd")
                    if cmd in ("camera", "subject"):
                        history.clear()
                        if cmd == "camera":
                            session.new_camera()
                        else:
                            session.new_subject()
                    elif cmd == "mode" and command.get("mode") in MODES:
                        mode = command["mode"]
                if not latest:
                    if time.monotonic() - last_input > 12:
                        raise TimeoutError("Phone frames stopped. Check the stream and restart FastM2S.")
                    stopped.wait(0.003)
                    continue
                index, stamp, image, calibration = latest.pop()
                last_input = time.monotonic()
                if previous is not None:
                    skipped += max(0, index - previous - 1)
                previous = index
                if previous_size is not None and previous_size != image.shape:
                    history.clear()
                    session.new_camera()
                previous_size = image.shape
                mesh.image = image if mode in ("mesh", "both") else None
                mesh.vertices = None
                if sensors:
                    results = session.push_phone(index, stamp, image, calibration)
                else:
                    results = session.push(index, stamp, image)
                times.append(time.monotonic())
                pair = history.select(index, stamp, image, mesh.vertices, results)
                if pair is None:
                    continue
                i, t, image, vertices, result, state = pair
                view = _render(image, result, vertices, faces, session.camera, session.bone_tris, mode)
                ok, jpeg = cv2.imencode(".jpg", view, [cv2.IMWRITE_JPEG_QUALITY, 90])
                if not ok:
                    raise RuntimeError("Could not encode FastM2S preview.")
                angles = getattr(result, "angles", None)
                if angles:
                    angles = {k: float(v) for k, v in angles.items() if math.isfinite(v)}
                rate = (len(times) - 1) / max(times[-1] - times[0], 1e-6)
                camera = session.phone.label if sensors else ("Visual · update FastM2S" if args.sensor_calibration else "")
                _send(pipe, dict(type="frame", state=state, index=i, time=t, mode=mode, angles=angles,
                                 camera=camera, fit=session.fit_status if sensors else "",
                                 fps=round(rate, 1), latency=index - i, skipped=skipped), jpeg)
        finally:
            session.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--phone", required=True)
    parser.add_argument("--mode", choices=MODES, default="opensim")
    parser.add_argument("--sensor-calibration", action="store_true")
    args = parser.parse_args()
    stopped = threading.Event()
    commands = queue.SimpleQueue()
    with _result_pipe() as pipe:
        threading.Thread(target=_commands, args=(commands, stopped), daemon=True).start()
        try:
            _run(args, pipe, stopped, commands)
        except BrokenPipeError:
            return 0
        except Exception as exc:
            _send(pipe, {"type": "error", "message": f"{type(exc).__name__}: {exc}"})
            return 1
        finally:
            stopped.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
