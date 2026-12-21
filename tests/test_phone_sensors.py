"""Verify phone calibration data over both preview transports and both local APIs."""
import io
import json
import socket
import struct
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from frame_api import FrameApiServer
from phone_stream import PhoneStreamConfig, PhoneStreamPane, UdpPhoneStreamReceiver


META = dict(width=320, height=240, rotation_quarter_turns=1, frame_id=4, timestamp_ms=123)
DATA = dict(v=1, width=320, height=240, rotation=1, ts_ns=234567891234, camera="0",
            k=[250.0, 250.0, 159.5, 119.5], k_source="calibrated",
            up=[-1.0, 0.0, 0.0], gyro=0.1, accel=0.3, age_ms=5.1)


def tagged(jpeg, data):
    payload = b"CBIM1" + (data if isinstance(data, bytes) else json.dumps(data).encode())
    return jpeg[:2] + b"\xff\xef" + struct.pack(">H", 2 + len(payload)) + payload + jpeg[2:]


def next_frame(stream):
    for _ in range(5):
        h, p = struct.unpack(">II", stream.read(8))
        header, payload = json.loads(stream.read(h)), stream.read(p)
        if header["type"] == "frame":
            return header, payload
    raise TimeoutError("No matching frame arrived")


class PhoneSensorsTests(unittest.TestCase):
    def setUp(self):
        buf = io.BytesIO()
        Image.new("RGB", (320, 240), "blue").save(buf, "JPEG")
        self.jpeg = buf.getvalue()
        self.pane = PhoneStreamPane.__new__(PhoneStreamPane)
        self.pane.config = PhoneStreamConfig()
        self.pane.clients_by_key = {}
        self.pane.frame_api = Mock()
        self.pane._on_frame = Mock()
        self.pane.log = Mock()

    def test_start_request_defaults_and_opt_out(self):
        sources = [{}, *(json.loads(path.read_text())["phone_stream"] for path in
                         (ROOT / "app_config.json", ROOT / "packaging/minimal_app_config.json"))]
        for source in sources:
            config = PhoneStreamConfig.from_mapping(source)
            for protocol in ("udp", "tcp"):
                payload = json.loads(config.build_start_payload("127.0.0.1", protocol, "phone"))
                self.assertIs(payload["sensorCalibration"], True)
                self.assertEqual(payload["maxFps"], 30)
                self.assertEqual(payload["protocol"], protocol)
        for disabled in (False, "false", None):
            config = PhoneStreamConfig.from_mapping(dict(max_fps=20, sensor_calibration=disabled))
            payload = json.loads(config.build_start_payload("127.0.0.1"))
            self.assertNotIn("sensorCalibration", payload)
            self.assertEqual(payload["maxFps"], 20)

    def receive(self, data):
        self.pane._on_receiver_frame("phone", tagged(self.jpeg, data), META)
        self.pane.frame_api.offer.assert_called_with("phone", "phone", self.jpeg, META)
        _, jpeg, meta = self.pane._on_frame.call_args.args
        self.assertEqual(jpeg, self.jpeg)
        return meta.get("calibration")

    def test_legacy_and_disabled(self):
        for jpeg in (self.jpeg, tagged(self.jpeg, DATA).replace(b"CBIM1", b"OTHER")):
            self.pane._on_receiver_frame("phone", jpeg, META)
            self.pane._on_frame.assert_called_with("phone", jpeg, META)
        self.pane.config.sensor_calibration = False
        self.assertIsNone(self.receive(DATA))

    def test_valid_fields_survive_independently(self):
        self.assertEqual(self.receive(dict(DATA, unknown="discard")), DATA)
        for k in ([0, 250, 159, 119], [250, 250, 321, 119], [float("inf")] * 4, [True] * 4):
            sample = self.receive(dict(DATA, k=k))
            self.assertNotIn("k", sample)
            self.assertEqual(sample["up"], DATA["up"])
        for motion in (dict(age_ms=41), dict(up=[0, 0, 0]), dict(up=[0, float("nan"), 1])):
            sample = self.receive({**DATA, **motion})
            self.assertNotIn("up", sample)
            self.assertEqual(sample["k"], DATA["k"])

    def test_invalid_metadata_preserves_jpeg_without_sensors(self):
        for invalid in (b"{", b"\xff", b"[" * 1024, b" " * 2049, [1], dict(DATA, v=True),
                        dict(DATA, width=123), dict(DATA, rotation=0), dict(DATA, ts_ns=0)):
            self.assertIsNone(self.receive(invalid))

    def test_ambiguous_marker_boundaries_never_forwarded(self):
        for jpeg in (tagged(self.jpeg, DATA)[:20], tagged(tagged(self.jpeg, DATA), DATA)):
            self.pane._on_receiver_frame("phone", jpeg, META)
        self.pane._on_frame.assert_not_called()
        self.pane.frame_api.offer.assert_not_called()

    def subscribe(self, **options):
        subscribed = threading.Event()
        server = FrameApiServer(0, log=lambda s: subscribed.set() if "subscribed to" in s else None, **options)
        self.addCleanup(server.close)
        client = self.enterContext(socket.create_connection(("127.0.0.1", server.port), timeout=3))
        client.sendall(b'{"subscribe":"all"}\n')
        self.assertTrue(subscribed.wait(3))
        return server, self.enterContext(client.makefile("rb"))

    def test_tcp_and_udp_strip_before_standalone_api_and_pass_to_live(self):
        self.pane.frame_api, public = self.subscribe()
        live, worker = self.subscribe(sensor_calibration=True)
        self.pane._on_frame = lambda key, jpeg, meta: live.offer(key, key, jpeg, meta)
        rx = UdpPhoneStreamReceiver(0, 1 << 20, self.pane._on_receiver_frame, self.pane.log)
        self.addCleanup(rx.close)
        tagged_frame = tagged(self.jpeg, DATA)
        chunks = [tagged_frame[:80], tagged_frame[80:]]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp, socket.create_connection(
                ("127.0.0.1", rx.tcp_sock.getsockname()[1]), timeout=3) as tcp:
            tcp.sendall(b"STREAM phone-key\n")
            for source in ("phone-key", "127.0.0.1"):
                for i, chunk in enumerate(chunks):
                    packet = struct.pack("!4sBBIHHHHIQ", b"FL3D", 1, 1, 4, i, 2, 320, 240, len(tagged_frame), 123) + chunk
                    if source == "phone-key":
                        tcp.sendall(struct.pack("!I", len(packet)) + packet)
                    else:
                        udp.sendto(packet, ("127.0.0.1", rx.sock.getsockname()[1]))
                header, payload = next_frame(public)
                self.assertNotIn("calibration", header)
                self.assertEqual(payload, self.jpeg)
                header, payload = next_frame(worker)
                self.assertEqual(header["phone"], source)
                self.assertEqual(header["frame_id"], META["frame_id"])
                self.assertEqual(header["calibration"], DATA)
                self.assertEqual(payload, self.jpeg)
