"""Opt-in local frame API: forwards the live phone JPEGs the Hub already receives to local programs (FastM2S live).

Off by default (``phone_stream.frame_api`` in app_config.json). A TCP server on 127.0.0.1 (``frame_api_port``,
default 47800); the Hub offers each completed phone frame (JPEG without phone sensor data, no decoding or second video
pipeline) and never waits for a client: every client has a one-slot buffer, a newer frame replaces an unsent one.
Only the separate FastM2S Live server can opt in to an additional calibration object in its frame header.

Protocol (all integers big-endian):
  server -> client: messages = 4-byte header length H, 4-byte payload length P, H bytes UTF-8 JSON header, P bytes.
    frame:  {"v": 1, "type": "frame", "phone": name, "source_ip": ip (USB / TCP streams: the stream key), "frame_id": int, "timestamp_ms": int,
             "width": int, "height": int, "rotation": 0-3 (quarter turns), "received_ms": Hub wall clock}, payload = JPEG
    phones: {"v": 1, "type": "phones", "phones": [{"name": name, "source_ip": ip, "fps": float}, ...]}, P = 0,
            once per second (phones that sent a frame in the last 5 s)
  client -> server: newline-terminated JSON lines, {"subscribe": "<phone name or ip>"} or {"subscribe": "all"};
    no frames are sent before the first subscribe.
"""
from __future__ import annotations

import collections
import json
import socket
import struct
import threading
import time
from typing import Callable, Optional

DEFAULT_FRAME_API_PORT = 47800
_LENGTHS = struct.Struct(">II")
_STATUS_S = 1.0
_PHONE_TIMEOUT_S = 5.0


def encode_message(header: dict, payload: bytes = b"") -> bytes:
    data = json.dumps(header, separators=(",", ":")).encode("utf-8")
    return _LENGTHS.pack(len(data), len(payload)) + data + payload


class _Client:
    def __init__(self, sock: socket.socket, addr):
        self.sock, self.addr = sock, addr
        self.subscription: Optional[str] = None
        self.frame: Optional[bytes] = None        # newest unsent frame message (one slot)
        self.status: Optional[bytes] = None       # newest unsent phones message
        self.dropped = 0
        self.alive = True
        self.cond = threading.Condition()

    def wants(self, phone: str, source_ip: str) -> bool:
        sub = self.subscription
        return sub is not None and (sub == "all" or sub == phone or sub == source_ip)


class FrameApiServer:
    def __init__(self, port: int = DEFAULT_FRAME_API_PORT, log: Callable[[str], None] = print,
                 host: str = "127.0.0.1", *, sensor_calibration: bool = False):
        self.log = log
        self.sensor_calibration = sensor_calibration
        self._clients: list[_Client] = []
        self._lock = threading.Lock()
        self._phones: dict[tuple[str, str], collections.deque] = {}
        self._running = True
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, int(port)))
        self.sock.listen(4)
        self.sock.settimeout(1.0)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept_loop, name="frame-api-accept", daemon=True).start()
        threading.Thread(target=self._status_loop, name="frame-api-status", daemon=True).start()
        self.log(f"Frame API listening on {host}:{self.port}")

    # ------------------------------------------------------------------ Hub side (called by the UDP receiver thread)
    def offer(self, phone: str, source_ip: str, jpeg: bytes, meta: dict) -> None:
        """A completed phone frame. Never blocks (a slow client only loses frames)."""
        now = time.time()
        with self._lock:
            times = self._phones.setdefault((phone, source_ip), collections.deque(maxlen=120))
            times.append(now)
            clients = [c for c in self._clients if c.wants(phone, source_ip)]
        if not clients:
            return
        header = {
            "v": 1, "type": "frame", "phone": phone, "source_ip": source_ip,
            "frame_id": int(meta.get("frame_id", 0)), "timestamp_ms": int(meta.get("timestamp_ms", 0)),
            "width": int(meta.get("width", 0)), "height": int(meta.get("height", 0)),
            "rotation": int(meta.get("rotation_quarter_turns", 0)), "received_ms": int(now * 1000),
        }
        if self.sensor_calibration and "calibration" in meta:
            header["calibration"] = meta["calibration"]
        message = encode_message(header, jpeg)
        for client in clients:
            with client.cond:
                if client.frame is not None:
                    client.dropped += 1
                client.frame = message
                client.cond.notify()

    def phones(self) -> list[dict]:
        now = time.time()
        out = []
        with self._lock:
            for (name, ip), times in list(self._phones.items()):
                if not times or now - times[-1] > _PHONE_TIMEOUT_S:
                    continue
                recent = [t for t in times if now - t <= 2.0]
                fps = (len(recent) - 1) / (recent[-1] - recent[0]) if len(recent) > 1 and recent[-1] > recent[0] else 0.0
                out.append({"name": name, "source_ip": ip, "fps": round(fps, 1)})
        return out

    def close(self) -> None:
        self._running = False
        try:
            self.sock.close()
        except OSError:
            pass
        with self._lock:
            clients, self._clients = self._clients, []
        for client in clients:
            self._drop(client)

    # ------------------------------------------------------------------ internals
    def _accept_loop(self) -> None:
        while self._running:
            try:
                sock, addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            client = _Client(sock, addr)
            with self._lock:
                self._clients.append(client)
            self.log(f"Frame API: client {addr[0]}:{addr[1]} connected")
            threading.Thread(target=self._read_loop, args=(client,), name="frame-api-read", daemon=True).start()
            threading.Thread(target=self._send_loop, args=(client,), name="frame-api-send", daemon=True).start()

    def _read_loop(self, client: _Client) -> None:
        buffer = b""
        try:
            while client.alive:
                data = client.sock.recv(4096)
                if not data:
                    break
                buffer += data
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    try:
                        sub = json.loads(line.decode("utf-8")).get("subscribe")
                    except (ValueError, AttributeError):
                        continue
                    if isinstance(sub, str) and sub:
                        client.subscription = sub
                        self.log(f"Frame API: client {client.addr[0]}:{client.addr[1]} subscribed to '{sub}'")
                if len(buffer) > 65536:
                    break
        except OSError:
            pass
        self._drop(client)

    def _send_loop(self, client: _Client) -> None:
        try:
            while client.alive:
                with client.cond:
                    while client.alive and client.frame is None and client.status is None:
                        client.cond.wait(timeout=1.0)
                    messages = [m for m in (client.status, client.frame) if m is not None]
                    client.status = client.frame = None
                for message in messages:
                    client.sock.sendall(message)
        except OSError:
            pass
        self._drop(client)

    def _status_loop(self) -> None:
        while self._running:
            time.sleep(_STATUS_S)
            message = encode_message({"v": 1, "type": "phones", "phones": self.phones()})
            with self._lock:
                clients = list(self._clients)
            for client in clients:
                with client.cond:
                    client.status = message
                    client.cond.notify()

    def _drop(self, client: _Client) -> None:
        with client.cond:
            if not client.alive:
                return
            client.alive = False
            client.cond.notify_all()
        with self._lock:
            if client in self._clients:
                self._clients.remove(client)
        try:
            client.sock.close()
        except OSError:
            pass
        self.log(f"Frame API: client {client.addr[0]}:{client.addr[1]} disconnected"
                 + (f" ({client.dropped} frames skipped while it was busy)" if client.dropped else ""))
