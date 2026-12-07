"""Frame API (src/frame_api.py): subscribe, receive phone frames + status, a slow client never blocks the Hub,
and the real UDP receiver feeding it (the window's hook)."""
from __future__ import annotations

import json
import socket
import struct
import sys
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tools"))

from frame_api import FrameApiServer  # noqa: E402
from phone_stream import UdpPhoneStreamReceiver  # noqa: E402

from fake_phone_stream import send_frame  # noqa: E402

LENGTHS = struct.Struct(">II")


def _read_exact(sock, n):
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    return data


def _read_message(sock):
    h, p = LENGTHS.unpack(_read_exact(sock, LENGTHS.size))
    return json.loads(_read_exact(sock, h)), _read_exact(sock, p)


def _connect(server, subscribe=None):
    sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
    if subscribe:
        sock.sendall((json.dumps({"subscribe": subscribe}) + "\n").encode())
    time.sleep(0.2)
    return sock


def _next_frame(sock, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        header, payload = _read_message(sock)
        if header["type"] == "frame":
            return header, payload
    raise TimeoutError


class FrameApiTest(unittest.TestCase):
    def setUp(self):
        self.server = FrameApiServer(0, log=lambda *_: None)

    def tearDown(self):
        self.server.close()

    def test_subscribed_client_gets_frames_and_status(self):
        sock = _connect(self.server, "phoneA")
        meta = dict(frame_id=7, width=4, height=2, timestamp_ms=123, rotation_quarter_turns=1)
        self.server.offer("phoneB", "10.0.0.2", b"other", meta)          # not subscribed
        self.server.offer("phoneA", "10.0.0.1", b"jpegbytes", meta)
        header, payload = _next_frame(sock)
        self.assertEqual(payload, b"jpegbytes")
        self.assertEqual((header["phone"], header["frame_id"], header["rotation"]), ("phoneA", 7, 1))
        end = time.time() + 3
        while time.time() < end:
            header, _ = _read_message(sock)
            if header["type"] == "phones":
                break
        self.assertEqual({p["name"] for p in header["phones"]}, {"phoneA", "phoneB"})
        sock.close()

    def test_no_frames_before_subscribe_and_by_ip(self):
        sock = _connect(self.server)
        self.server.offer("phoneA", "10.0.0.1", b"x", {})
        sock.settimeout(0.5)
        with self.assertRaises(socket.timeout):
            while True:
                header, _ = _read_message(sock)
                if header["type"] == "frame":
                    break
        sock.settimeout(5)
        sock.sendall(b'{"subscribe": "10.0.0.1"}\n')
        time.sleep(0.2)
        self.server.offer("phoneA", "10.0.0.1", b"y", {})
        self.assertEqual(_next_frame(sock)[1], b"y")
        sock.close()

    def test_slow_client_never_blocks_offer(self):
        sock = _connect(self.server, "all")                     # never reads
        big = b"\0" * 400_000
        t0 = time.perf_counter()
        for k in range(300):                                    # ~120 MB offered, far more than the socket buffers
            self.server.offer("phoneA", "10.0.0.1", big, {"frame_id": k})
        self.assertLess(time.perf_counter() - t0, 2.0)
        sock.settimeout(5)
        last = -1
        try:
            sock.settimeout(1.0)
            while True:
                header, _ = _read_message(sock)
                if header["type"] == "frame":
                    last = header["frame_id"]
        except (socket.timeout, TimeoutError):
            pass
        self.assertEqual(last, 299)                             # the newest frame arrives; older ones were skipped
        sock.close()

    def test_udp_receiver_hook(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        receiver = UdpPhoneStreamReceiver(port, 1 << 20,
                                          on_frame=lambda ip, jpeg, meta: self.server.offer(ip, ip, jpeg, meta),
                                          log_callback=lambda *_: None)
        try:
            sock = _connect(self.server, "all")
            jpeg = bytes(range(256)) * 20                        # 5 chunks
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                send_frame(udp, ("127.0.0.1", port), 42, jpeg, 640, 480, 999, rotation=3)
            header, payload = _next_frame(sock)
            self.assertEqual(payload, jpeg)
            self.assertEqual((header["frame_id"], header["width"], header["rotation"], header["source_ip"]),
                             (42, 640, 3, "127.0.0.1"))
            sock.close()
        finally:
            receiver.close()

    def test_tcp_usb_stream_uses_the_stream_key(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        receiver = UdpPhoneStreamReceiver(port, 1 << 20,
                                          on_frame=lambda src, jpeg, meta: self.server.offer(src, src, jpeg, meta),
                                          log_callback=lambda *_: None)
        try:
            sock = _connect(self.server, "phone-key-1")
            jpeg = b"usbframe" * 300
            header = struct.Struct("!4sBBIHHHHIQ").pack(b"FL3D", 1, 0, 5, 0, 1, 320, 240, len(jpeg), 77)
            with socket.create_connection(("127.0.0.1", port), timeout=5) as tcp:
                tcp.sendall(b"STREAM phone-key-1\n")
                packet = header + jpeg
                tcp.sendall(struct.pack("!I", len(packet)) + packet)
                header_out, payload = _next_frame(sock)
            self.assertEqual(payload, jpeg)
            self.assertEqual((header_out["phone"], header_out["frame_id"]), ("phone-key-1", 5))
            sock.close()
        finally:
            receiver.close()


class PhoneNameTest(unittest.TestCase):
    def test_name_by_stream_key_or_ip(self):
        from phone_stream import PhoneStreamPane

        stub = type("Pane", (), {})()
        stub.clients_by_key = {"k1": {"key": "k1", "name": "Galaxy S25", "addr": ("10.0.0.7", 5000)},
                               "k2": {"key": "k2", "addr": ("10.0.0.8", 5000)}}
        name = PhoneStreamPane._frame_api_phone_name
        self.assertEqual(name(stub, "k1"), "Galaxy S25")
        self.assertEqual(name(stub, "10.0.0.7"), "Galaxy S25")
        self.assertEqual(name(stub, "10.0.0.8"), "10.0.0.8")
        self.assertEqual(name(stub, "unknown"), "unknown")


if __name__ == "__main__":
    unittest.main()
