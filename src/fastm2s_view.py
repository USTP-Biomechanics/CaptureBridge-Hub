"""Event-driven display of FastM2S results, shared by the Hub and its detached window."""
from __future__ import annotations

import io
import math
import tkinter as tk
from collections import deque
from tkinter import ttk

BACKGROUND = "#08111a"
PANEL = "#112131"
TEXT = "#f3f7fc"
MUTED = "#a9bdce"
ACCENT = "#56dec0"
AMBER = "#ffca76"
RIGHT = "#ff9588"
LEFT = "#76baff"
HISTORY_SECONDS = 5
JOINTS = {
    "hip_flexion": "Hip flexion",
    "knee_angle": "Knee flexion",
    "ankle_angle": "Ankle angle",
    "pelvis_tilt": "Pelvis tilt",
}
PHASES = {
    "lock": "Looking for full body",
    "calib": "Calibrating",
    "gap": "Keep full body in view",
    "waiting": "Waiting for frames",
    "live": "Live",
}


def _reading(angles, joint, side):
    key = joint if joint == "pelvis_tilt" else f"{joint}_{side}"
    value = (angles or {}).get(key)
    return value if isinstance(value, (int, float)) and math.isfinite(value) else None


def _degrees(value):
    return "—" if value is None else f"{value:.0f}°"


def _text(canvas, x, y, label, size=13, color=TEXT, anchor="w", bold=False, **kwargs):
    canvas.create_text(
        x, y, text=label, fill=color, anchor=anchor,
        font=("Segoe UI", -int(size), "bold" if bold else "normal"), **kwargs,
    )


def _layout(width, height, charts, feedback):
    """Video area and optional panel (x, y, width, height), below the status strip."""
    if not (charts or feedback):
        return (width, height), None
    if width >= 480 and height >= 210:
        panel = min(460, max(215, int(width * 0.32)))
        return (width - panel, height), (width - panel, 0, panel, height)
    if width >= 280 and height >= 190:
        panel = min(180, max(95, int(height * 0.36)))
        return (width, height - panel), (0, height - panel, width, panel)
    return (width, height), None


class LiveView(tk.Frame):
    """Docks one stream without opening a second decoder, solver or display loop."""

    def __init__(self, parent, on_attach, on_subject, on_camera, on_stop):
        super().__init__(parent, bg=BACKGROUND)
        self._on_attach = on_attach
        self._actions = (("New subject", on_subject), ("Recalibrate", on_camera), ("Stop live", on_stop))
        self._detached = None
        self._closed = False
        self._redraw_id = None
        self._embedded = self._canvas(self)
        self._active = self._embedded
        self._header = {}
        self._history = deque(maxlen=HISTORY_SECONDS * 240)
        self._image = self._photo = None
        self._message = "Waiting for FastM2S"
        self.configure_view()

    @property
    def detached(self):
        return self._detached is not None

    def _canvas(self, parent):
        canvas = tk.Canvas(parent, width=1, height=1, highlightthickness=0, bg=BACKGROUND)
        canvas.pack(fill="both", expand=True)
        canvas.bind("<Configure>", self._resize)
        return canvas

    def _resize(self, event):
        if not self._closed and self._redraw_id is None:
            self._redraw_id = self.after_idle(self._redraw)

    def _redraw(self):
        self._redraw_id = None
        if self.detached:
            self._placeholder(self._embedded, "FastM2S is in a separate window")
        self._render()

    @staticmethod
    def _placeholder(canvas, message):
        canvas.delete("all")
        w, h = canvas.winfo_width(), canvas.winfo_height()
        _text(canvas, w / 2, h / 2, message, 15, MUTED, "center", width=max(1, w - 24), justify="center")

    def configure_view(self, angles=True, performance=True, mirror=False, feedback=False,
                       joint="knee_angle", side="r", target_min=30, target_max=60):
        self._angles, self._performance = angles, performance
        self._mirror, self._feedback = mirror, feedback
        self._joint, self._side = joint, side
        self._low, self._high = sorted((target_min, target_max))
        self._render()

    def reset_history(self):
        self._history.clear()
        self._header.pop("angles", None)

    def show_status(self, text):
        self._message = text
        self._header = {}
        self._image = self._photo = None
        self.reset_history()
        self._render()

    def show_frame(self, header, jpeg_bytes):
        if self._closed:
            return
        from PIL import Image

        try:
            with Image.open(io.BytesIO(jpeg_bytes), formats=("JPEG",)) as image:
                self._image = image.convert("RGB")
        except (OSError, ValueError):
            self.show_status("Could not decode the FastM2S preview")
            return

        now = header["time"]
        if self._history and (now < self._history[-1][0] or header["state"] == "calib"):
            self.reset_history()
        if self._history and now == self._history[-1][0]:
            self._history.pop()
        self._header = dict(header)
        if header["state"] != "live":
            self._header["angles"] = None
        self._history.append((now, self._header.get("angles")))
        while self._history and now - self._history[0][0] > HISTORY_SECONDS:
            self._history.popleft()
        self._render()

    def detach(self, fullscreen=False):
        if self._closed:
            return
        if self.detached:
            self._detached.lift()
            if fullscreen:
                self._set_fullscreen(True)
            return
        window = self._detached = tk.Toplevel(self)
        window.title("FastM2S Live  •  CaptureBridge Hub")
        window.geometry("1120x700")
        window.minsize(500, 300)
        window.protocol("WM_DELETE_WINDOW", self.attach)
        window.bind("<F11>", lambda _: self._set_fullscreen(not window.attributes("-fullscreen")))
        window.bind("<Escape>", lambda _: self._set_fullscreen(False))
        self._bar = ttk.Frame(window, padding=6)
        self._bar.pack(fill="x")
        ttk.Button(self._bar, text="Dock", command=self.attach).pack(side="left")
        ttk.Button(self._bar, text="Fullscreen  F11", command=lambda: self._set_fullscreen(True)).pack(
            side="left", padx=4
        )
        for name, command in reversed(self._actions):
            ttk.Button(self._bar, text=name, command=command).pack(side="right", padx=2)
        self._active = self._canvas(window)
        self._placeholder(self._embedded, "FastM2S is in a separate window")
        if fullscreen:
            self._set_fullscreen(True)
        self._render()

    def _set_fullscreen(self, active):
        self._detached.attributes("-fullscreen", active)
        if active:
            self._bar.pack_forget()
        else:
            self._bar.pack(fill="x", before=self._active)

    def attach(self):
        if self.detached:
            self._detached.destroy()
            self._detached = None
            self._active = self._embedded
            self._render()
            self._on_attach()

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._redraw_id is not None:
            self.after_cancel(self._redraw_id)
        if self.detached:
            self._detached.destroy()
            self._detached = None
        self._image = self._photo = None
        self.reset_history()
        self.destroy()

    def _render(self):
        if self._closed:
            return
        canvas = self._active
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width < 2 or height < 2:
            return
        if self._image is None:
            self._placeholder(canvas, self._message)
            return

        from PIL import Image, ImageTk

        canvas.delete("all")
        strip = min(34, height // 6)
        (w, h), panel = _layout(width, height - strip, self._angles, self._feedback)
        frame = self._image
        scale = min(w / frame.width, h / frame.height)
        size = max(1, round(frame.width * scale)), max(1, round(frame.height * scale))
        if size != frame.size:
            frame = frame.resize(size, Image.Resampling.BILINEAR)
        if self._mirror:
            frame = frame.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        self._photo = ImageTk.PhotoImage(frame, master=canvas)
        canvas.create_image(w / 2, strip + h / 2, image=self._photo)
        self._draw_status(canvas, width, strip)
        if panel:
            x, y, pw, ph = panel
            canvas.create_rectangle(x, y + strip, width, height, width=0, fill=PANEL)
            if self._feedback:
                self._draw_feedback(canvas, x, y + strip, pw, ph)
            else:
                self._draw_angles(canvas, x, y + strip, pw, ph)

    def _draw_status(self, canvas, width, strip):
        header = self._header
        state = header["state"]
        color = ACCENT if state == "live" else AMBER
        mid = strip / 2
        canvas.create_oval(12, mid - 4, 20, mid + 4, fill=color, width=0)
        label = PHASES.get(state, state)
        if width >= 510:
            mode = {"original": "Original", "skeleton": "Skeleton", "opensim": "OpenSim",
                    "mesh": "Mesh", "both": "Mesh + OpenSim"}.get(header.get("mode"), "")
            label += f"   /   {mode}" if mode else ""
        _text(canvas, 29, mid, label, 13, TEXT, bold=True)
        if self._performance and width >= 245:
            metrics = f"{header['fps']:.1f} fps"
            if width >= 400:
                metrics += f"     Delay {header['latency']} frames"
            if width >= 590:
                metrics += f"     {header['skipped']} skipped"
            _text(canvas, width - 12, mid, metrics, 12, MUTED, "e")

    def _draw_feedback(self, canvas, x, y, w, h):
        joint = self._joint
        value = _reading(self._header.get("angles"), joint, self._side)
        label = JOINTS[joint]
        if joint != "pelvis_tilt":
            label = ("Right " if self._side == "r" else "Left ") + label.lower()
        good = value is not None and self._low <= value <= self._high
        color = MUTED if value is None else ACCENT if good else AMBER
        status = "Waiting for pose" if value is None else "In range" if good else "Outside range"
        mid = x + w / 2
        block = min(h, w * 1.15)
        top = y + (h - block) / 2
        small = min(20, max(12, int(block * 0.065)))
        _text(canvas, mid, top + block * 0.10, label, small, TEXT, "center", True)
        number = "—" if value is None else f"{value:.1f}°"
        _text(canvas, mid, top + block * 0.40, number, min(block * 0.27, w * 0.22), color, "center", True)
        _text(canvas, mid, top + block * 0.70, status, small, color, "center", True)
        _text(canvas, mid, top + block * 0.88, f"Target  {self._low:g}° – {self._high:g}°",
              small, MUTED, "center")

    def _draw_angles(self, canvas, x, y, w, h):
        columns = 1 if x else 2
        if h >= 300:
            _text(canvas, x + 12, y + 17, "JOINT ANGLES", 12, MUTED, bold=True)
            _text(canvas, x + w - 12, y + 17, "Last 5 s", 12, MUTED, "e")
            y, h = y + 34, h - 34
        cw, ch = w / columns, h / (4 / columns)
        for i, (joint, label) in enumerate(JOINTS.items()):
            left, top = x + i % columns * cw, y + i // columns * ch
            sides = [("", ACCENT)] if joint == "pelvis_tilt" else [("r", RIGHT), ("l", LEFT)]
            _text(canvas, left + 9, top + 14, label, 12, TEXT, bold=True)
            compact = cw < 190
            for k, (side, color) in enumerate(sides):
                value = _reading(self._header.get("angles"), joint, side)
                ox = left + 9 + k * 65 if compact else left + cw - 9 - (len(sides) - k - 1) * 55
                _text(canvas, ox, top + (33 if compact else 14), f"{side.upper()} {_degrees(value)}".strip(),
                      12, color, "w" if compact else "e", True)
            if ch >= (72 if compact else 48):
                self._trace(canvas, joint, sides, left + 10, top + (46 if compact else 28),
                            left + cw - 10, top + ch - 9)
            canvas.create_line(left, top + ch, left + cw, top + ch, fill="#293d4e")

    def _trace(self, canvas, joint, sides, x1, y1, x2, y2):
        """One vertical scale per joint, with a break at missing or delayed measurements."""
        lines = [(color, [(t, _reading(a, joint, side)) for t, a in self._history]) for side, color in sides]
        values = [value for _, series in lines for _, value in series if value is not None]
        if not values:
            return
        low, high = min(values) - 5, max(values) + 5
        now = self._header["time"]
        for n in range(1, HISTORY_SECONDS):
            x = x1 + n * (x2 - x1) / HISTORY_SECONDS
            canvas.create_line(x, y1, x, y2, fill="#23374a")
        for color, series in lines:
            points = []
            previous = None
            for t, value in series:
                if value is None or (previous is not None and t - previous > 0.3):
                    if len(points) >= 4:
                        canvas.create_line(points, fill=color, width=2)
                    points = []
                if value is not None:
                    points.extend((x2 - (now - t) * (x2 - x1) / HISTORY_SECONDS,
                                   y2 - (value - low) * (y2 - y1) / (high - low)))
                previous = t
            if len(points) >= 4:
                canvas.create_line(points, fill=color, width=2)
