"""Optional FastM2S Live controls for the selected phone's preview panel."""
from __future__ import annotations

import math
import os
import queue
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from fastm2s_client import WorkerClient, find_installation
from fastm2s_view import JOINTS, LiveView
from frame_api import FrameApiServer


MODES = {"OpenSim": "opensim", "Skeleton": "skeleton", "Mesh": "mesh",
         "Mesh + bones": "both", "Original": "original"}
INSTALL_URL = "https://github.com/marksimonlehner/FastMesh2Sim#install"
PHASES = {"lock": "Finding subject", "calib": "Calibrating", "gap": "Tracking lost",
          "waiting": "Waiting for pose", "live": "Tracking"}


def _selection_file():
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "CaptureBridge-Hub" / "fastm2s.txt"


def _load_selection():
    try:
        return _selection_file().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


class LiveControls(ttk.Frame):
    """Tk owns the controls and display. Only the child process loads GPU libraries."""

    def __init__(self, parent, panels, log):
        super().__init__(parent)
        self.panels, self.log = panels, log
        self.worker = WorkerClient()
        self.view = self.server = self.active_key = None
        self.installation = None
        self._keys = []
        self._scans = queue.SimpleQueue()
        self._scan_id = 0
        self._busy = ""
        self._suspended = False
        self._preferred = _load_selection()
        self._closed = False
        self._last_frame = None
        self._dialog = None
        self._notice = tk.StringVar(self)
        self._details = tk.StringVar(self)
        self._mode = tk.StringVar(self, "OpenSim")
        self.options = dict(angles=True, performance=True, mirror=False, feedback=False,
                            joint="knee_angle", side="r", target_min=30, target_max=60)

        self.columnconfigure(1, weight=1)
        self.action = ttk.Button(self, text="Start FastM2S Live", command=self._action)
        self.action.grid(row=0, column=0, padx=(0, 6), sticky="ew")
        self.phone = ttk.Combobox(self, width=12, state="readonly")
        self.phone.grid(row=0, column=1, sticky="ew")
        ttk.Button(self, text="Settings", command=self.settings).grid(row=0, column=2, padx=(6, 0))
        ttk.Label(self, textvariable=self._notice, width=1, anchor="w").grid(
            row=1, column=0, columnspan=3, sticky="ew", pady=(2, 0))

        self.tools = ttk.Frame(self)
        self.tools.columnconfigure(0, weight=1)
        mode = ttk.Combobox(self.tools, width=11, values=list(MODES), state="readonly", textvariable=self._mode)
        mode.grid(row=0, column=0, sticky="ew")
        mode.bind("<<ComboboxSelected>>", lambda _: self._apply_mode())
        self.dock_button = ttk.Button(self.tools, text="Detach", command=self._toggle_dock)
        self.dock_button.grid(row=0, column=1, padx=(4, 0))
        ttk.Button(self.tools, text="Fullscreen", command=lambda: self._toggle_dock(True)).grid(
            row=0, column=2, padx=(4, 0))
        for col, (text, cmd) in enumerate((("New subject", "subject"), ("Recalibrate", "camera")), 3):
            ttk.Button(self.tools, text=text, command=lambda c=cmd: self.reset(c)).grid(
                row=0, column=col, padx=(4, 0))
        self.scan(self._preferred)
        self._timer = self.after(30, self._poll)

    def scan(self, preferred=""):
        if self._busy and self._busy != "scan":
            return
        self._busy = "scan"
        self._scan_id += 1
        scan_id = self._scan_id
        self._notice.set("Checking FastM2S…")
        self._details.set("Checking installation…")
        self._buttons()

        def check():
            try:
                self._scans.put((scan_id, find_installation(preferred), ""))
            except Exception as exc:
                self._scans.put((scan_id, None, str(exc)))

        threading.Thread(target=check, daemon=True).start()

    def set_streams(self, streams):
        previous = self._selected_key()
        self._keys = [key for key, _ in streams]
        if self.active_key is not None and self.active_key not in self._keys:
            self.stop_live()
        labels = [label for _, label in streams]
        if len(set(labels)) != len(labels):
            labels = [f"{i + 1} · {label}" for i, label in enumerate(labels)]
        self.phone.configure(values=labels)
        if streams:
            self.phone.current(self._keys.index(previous) if previous in self._keys else 0)
        else:
            self.phone.set("Select a stream above")
        self._buttons()

    def _selected_key(self):
        i = self.phone.current()
        return self._keys[i] if 0 <= i < len(self._keys) else None

    def _buttons(self):
        inst = self.installation
        self.phone.configure(state="readonly" if self._keys and not self._busy else "disabled")
        if self._busy in ("live", "setup"):
            label, enabled = ("Stop live" if self._busy == "live" else "Cancel setup"), True
        elif self._busy:
            label, enabled = ("Checking…" if self._busy == "scan" else "Stopping…"), False
        elif inst is None or inst.issue:
            label = "Install FastM2S" if inst is None else "Complete setup"
            enabled = True
        else:
            label, enabled = "Start FastM2S Live", bool(self._keys) and not self._suspended
        self.action.configure(text=label, state="normal" if enabled else "disabled")

    def set_suspended(self, suspended):
        self._suspended = suspended
        if suspended:
            self.stop_live()
        self._buttons()

    def _ready(self):
        inst = self.installation
        if inst is None:
            self._notice.set("Optional analysis · FastM2S not found")
            return
        self._notice.set(f"FastM2S {inst.version} · {inst.issue or 'Ready'}")

    def _action(self):
        if self._busy:
            self.stop()
            return
        inst = self.installation
        if inst is None or (inst.issue and not inst.can_setup):
            self.settings()
            return
        if str(inst.root) != self._preferred:
            if not messagebox.askokcancel(
                "Use this FastM2S installation?",
                f"Run FastM2S {inst.version} from this folder?\n\n{inst.root}\n\n"
                f"Python\n{inst.python}\n\nDuring Live, local programs can read the selected preview. "
                "Only use a trusted installation. The Hub will remember your choice.",
                parent=self,
            ):
                return
            self._preferred = str(inst.root)
            try:
                path = _selection_file()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(self._preferred, encoding="utf-8")
            except OSError as exc:
                self.log(f"Could not save FastM2S selection ({exc})")
        try:
            if inst.can_setup:
                self.worker.setup(inst)
                self._busy = "setup"
                self._notice.set("Preparing live engines…")
            else:
                self._start_live()
        except Exception as exc:
            self.stop()
            self._error(str(exc))
        self._buttons()

    def _start_live(self):
        if self._suspended:
            return
        key = self._selected_key()
        if key is None or key not in self.panels:
            self._notice.set("Select a phone under Streams first.")
            return
        # A separate, session-only loopback endpoint serves exactly one selected
        # stream. The user's standalone API setting and subscribers stay intact.
        self.server = FrameApiServer(port=0, log=self.log)
        self.active_key = key
        self._busy = "live"
        self._notice.set("Starting FastM2S…")
        self.worker.start(self.installation, self.server.port, str(key))
        self._apply_mode()

    def offer(self, key, jpeg, meta):
        if self.server is None or key != self.active_key:
            return False
        try:
            self.server.offer(str(key), str(key), jpeg, meta)
        except Exception as exc:
            self.stop_live()
            self._error(f"Could not forward preview ({exc})")
            return False
        # Continue showing raw video during model loading.
        return self.view is not None

    def _show(self, header, jpeg):
        if self.view is None:
            panel = self.panels[self.active_key]
            self.view = LiveView(panel.frame, self._docked, lambda: self.reset("subject"),
                                 lambda: self.reset("camera"), self.stop_live)
            panel.set_analysis_active(True)
            self.view.grid(row=0, column=0, rowspan=2, sticky="nsew")
            self.view.configure_view(**self.options)
            self.tools.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(3, 0))
        self._last_frame = time.monotonic()
        self.view.show_frame(header, jpeg)
        status = f"FastM2S {self.installation.version} · {PHASES.get(header['state'], 'Live')}"
        if self._notice.get() != status:
            self._notice.set(status)

    def _apply_mode(self):
        if self._busy == "live":
            self.worker.send("mode", mode=MODES[self._mode.get()])

    def _toggle_dock(self, fullscreen=False):
        if self.view.detached and not fullscreen:
            self.view.attach()
        else:
            self.view.detach(fullscreen=fullscreen)
            self.dock_button.configure(text="Dock")

    def _docked(self):
        self.dock_button.configure(text="Detach")

    def reset(self, command):
        if self.view is not None and self.worker.send(command):
            self.view.show_status("Recalibrating…" if command == "camera" else "Looking for a new subject…")

    def _release(self):
        if self.server is not None:
            self.server.close()
            self.server = None
        if self.view is not None:
            self.view.close()
            self.view = None
            panel = self.panels.get(self.active_key)
            if panel is not None:
                panel.set_analysis_active(False)
        self.tools.grid_remove()
        self._docked()
        self.active_key = self._last_frame = None

    def stop_live(self):
        if self._busy == "live":
            self.stop()

    def stop(self):
        self.worker.stop()
        self._release()
        self._busy = "stopping" if self.worker.running else ""
        self._notice.set("Stopping FastM2S…")
        self._buttons()

    def close(self):
        self._closed = True
        self.after_cancel(self._timer)
        self.stop()
        if self._dialog is not None:
            self._dialog.destroy()

    def _error(self, text):
        self.log(f"FastM2S · {text}")
        self._notice.set("FastM2S · " + text.splitlines()[-1][:120] if text else "FastM2S failed")
        self._details.set(text)

    def _handle(self, header, jpeg):
        kind = header["type"]
        if kind in ("ready", "stopped", "error"):
            self._release()
            self._busy = ""
            self._buttons()
            if kind == "ready":
                self.scan(str(self.installation.root))
            elif kind == "error":
                self._error(header["message"])
            else:
                self._ready()
        elif kind == "status" and self._busy in ("live", "setup"):
            self._notice.set(header["message"][:120])
        elif kind == "frame" and self._busy == "live":
            self._show(header, jpeg)

    def _poll(self):
        try:
            while not self._scans.empty():
                scan_id, inst, error = self._scans.get()
                if scan_id != self._scan_id:
                    continue
                self.installation, self._busy = inst, ""
                self._details.set((inst.issue or "Ready") if inst else "Choose your FastMesh2Sim folder.")
                self._ready()
                self._buttons()
                if error:
                    self._error(error)
            for header, jpeg in self.worker.poll():
                self._handle(header, jpeg)
            if self._last_frame and time.monotonic() - self._last_frame > 1:
                self._last_frame = None
                self._notice.set("Waiting for FastM2S frames…")
                self.view.show_status("Waiting for frames…")
        except Exception as exc:
            self.stop()
            self._error(str(exc))
        finally:
            if not self._closed:
                self._timer = self.after(12 if self._busy == "live" else 200, self._poll)

    def settings(self):
        if self._dialog is not None:
            self._dialog.lift()
            return
        win = self._dialog = tk.Toplevel(self)
        win.title("FastM2S Live settings")
        win.transient(self.winfo_toplevel())
        win.resizable(False, False)
        body = ttk.Frame(win, padding=16)
        body.pack(fill="both", expand=True)

        def close():
            self._dialog = None
            win.destroy()

        def locate():
            folder = filedialog.askdirectory(parent=win, title="Select the folder containing fastm2s.bat")
            if folder:
                self.scan(folder)
                close()

        win.protocol("WM_DELETE_WINDOW", close)
        win.bind("<Escape>", lambda _: close())
        inst = self.installation
        heading = "FastM2S " + inst.version if inst else "FastM2S installation"
        ttk.Label(body, text=heading, font=("Segoe UI", 11, "bold")).pack(anchor="w")
        if inst:
            ttk.Label(body, text=str(inst.root), wraplength=420).pack(anchor="w", pady=3)
        ttk.Label(body, textvariable=self._details, wraplength=420).pack(anchor="w")
        if inst is None or inst.issue:
            ttk.Label(body, wraplength=420, text=(
                "Click Complete setup to build the live engines." if inst and inst.can_setup else
                "Use your approved SAM files or Hugging Face login. Run install.bat in the extracted FastMesh2Sim "
                "folder, then choose that folder here. Repository access is required."
            )).pack(anchor="w", pady=6)
        row = ttk.Frame(body)
        row.pack(fill="x", pady=(6, 14))
        state = "disabled" if self._busy else "normal"
        ttk.Button(row, text="Choose folder…", command=locate, state=state).pack(side="left")
        ttk.Button(row, text="Detect again", command=lambda: (self.scan(), close()), state=state).pack(side="left", padx=5)
        ttk.Button(row, text="Install guide", command=lambda: webbrowser.open(INSTALL_URL)).pack(side="right")

        display = ttk.LabelFrame(body, text="Display", padding=10)
        display.pack(fill="x")
        flags = {}
        for i, (key, name) in enumerate((("angles", "Angle graphs"), ("performance", "Performance"),
                                         ("mirror", "Mirror video"), ("feedback", "Participant feedback"))):
            var = flags[key] = tk.BooleanVar(win, self.options[key])
            ttk.Checkbutton(display, text=name, variable=var).grid(row=i // 2, column=i % 2, sticky="w", padx=6, pady=3)
        feedback = ttk.LabelFrame(body, text="Participant feedback", padding=10)
        feedback.pack(fill="x", pady=10)
        joint = ttk.Combobox(feedback, state="readonly", values=list(JOINTS.values()), width=18)
        joint.set(JOINTS[self.options["joint"]])
        joint.grid(row=0, column=0, columnspan=2, sticky="ew")
        side = ttk.Combobox(feedback, state="readonly", values=["Right", "Left"], width=9)
        side.set("Right" if self.options["side"] == "r" else "Left")
        side.grid(row=0, column=2, columnspan=2, sticky="ew", padx=(8, 0))
        side.configure(state="disabled" if self.options["joint"] == "pelvis_tilt" else "readonly")
        joint.bind("<<ComboboxSelected>>", lambda _: side.configure(
            state="disabled" if joint.get() == JOINTS["pelvis_tilt"] else "readonly"))
        entries = []
        for col, key, name in ((0, "target_min", "Min (°)"), (2, "target_max", "Max (°)")):
            ttk.Label(feedback, text=name).grid(row=1, column=col, padx=6, pady=8)
            entry = ttk.Entry(feedback, width=8)
            entry.insert(0, str(self.options[key]))
            entry.grid(row=1, column=col + 1)
            entries.append(entry)
        ttk.Label(feedback, text="Feedback replaces the graphs. Mirroring keeps anatomical sides.",
                  wraplength=390).grid(row=2, column=0, columnspan=4, sticky="w")

        def apply():
            try:
                low, high = (float(e.get().replace(",", ".")) for e in entries)
                if not (math.isfinite(low) and math.isfinite(high) and low < high):
                    raise ValueError
            except ValueError:
                messagebox.showerror("Target range", "Enter two numbers with the minimum below the maximum.", parent=win)
                return
            self.options.update({key: var.get() for key, var in flags.items()},
                                joint=list(JOINTS)[joint.current()], side=side.get()[0].lower(),
                                target_min=low, target_max=high)
            if self.view is not None:
                self.view.configure_view(**self.options)
            close()

        ttk.Button(body, text="Apply", command=apply).pack(side="right")
        ttk.Button(body, text="Cancel", command=close).pack(side="right", padx=6)
