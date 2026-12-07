"""Send a video to the Hub's live preview port as a phone would (FastLive3DBody UDP JPEG protocol), for testing the
phone stream preview and the frame API without a phone.

    python tools/fake_phone_stream.py walk.mp4 [--host 127.0.0.1] [--port 6101] [--fps 30] [--loop] [--max-dim 1280]

Each frame: JPEG (quality 70), split into chunks of 1200 bytes, header ``!4sBBIHHHHIQ`` (magic FL3D, version 1, flags
= rotation quarter turns, frame id, chunk index / count, width, height, JPEG size, timestamp ms).
The Hub preview only shows frames from connected phones; the frame API forwards every source (name = its IP).
"""
from __future__ import annotations

import argparse
import socket
import struct
import time

import cv2

HEADER = struct.Struct("!4sBBIHHHHIQ")
CHUNK = 1200


def send_frame(sock, addr, frame_id: int, jpeg: bytes, width: int, height: int, timestamp_ms: int, rotation: int = 0):
    chunks = [jpeg[i:i + CHUNK] for i in range(0, len(jpeg), CHUNK)] or [b""]
    for index, chunk in enumerate(chunks):
        header = HEADER.pack(b"FL3D", 1, rotation & 0x03, frame_id, index, len(chunks), width, height, len(jpeg),
                             timestamp_ms)
        sock.sendto(header + chunk, addr)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("video")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=6101)
    ap.add_argument("--fps", type=float, default=0.0, help="send rate (default: the video's frame rate, max 30)")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--max-dim", type=int, default=1280)
    ap.add_argument("--frames", type=int, default=0, help="stop after N frames (0 = whole video)")
    args = ap.parse_args(argv)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
    addr = (args.host, args.port)
    cap = cv2.VideoCapture(args.video)
    fps = args.fps or min(cap.get(cv2.CAP_PROP_FPS) or 30.0, 30.0)
    step = max(1, round((cap.get(cv2.CAP_PROP_FPS) or fps) / fps))
    frame_id, index, t0 = 0, 0, time.perf_counter()
    while True:
        ok, bgr = cap.read()
        if not ok:
            if args.loop:
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                continue
            break
        index += 1
        if (index - 1) % step:
            continue
        h, w = bgr.shape[:2]
        scale = min(1.0, args.max_dim / max(h, w)) if args.max_dim else 1.0
        if scale < 1.0:
            bgr = cv2.resize(bgr, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
        ok, jpeg = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, 70])
        due = t0 + frame_id / fps
        time.sleep(max(0.0, due - time.perf_counter()))
        send_frame(sock, addr, frame_id, jpeg.tobytes(), bgr.shape[1], bgr.shape[0], int(time.time() * 1000))
        frame_id += 1
        if args.frames and frame_id >= args.frames:
            break
    print(f"sent {frame_id} frames to {args.host}:{args.port} at {fps:.1f} fps")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
