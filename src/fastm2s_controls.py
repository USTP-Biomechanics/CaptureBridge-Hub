"""Optional FastM2S Live controls for the selected phone's preview panel."""
from __future__ import annotations

import json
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
from fastm2s_view import CENTRAL, COORDINATES, DEFAULT_ANGLES, GROUPS, JOINTS, LiveView
from frame_api import FrameApiServer


MODES = {"OpenSim": "opensim", "Skeleton": "skeleton", "Mesh": "mesh",
         "Mesh + bones": "both", "Original": "original"}
INSTALL_URL = "https://github.com/marksimonlehner/FastMesh2Sim#install"
PHASES = {"moving": "Camera moving", "lock": "Finding subject", "calib": "Calibrating", "gap": "Tracking lost",
          "waiting": "Waiting for pose", "live": "Tracking"}


def _selection_file():
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "CaptureBridge-Hub" / "fastm2s.txt"


def _load_selection():
    try:
        return _selection_file().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def _angle_file():
    return _selection_file().with_name("fastm2s-angles.json")


def _angle_options():
    defaults = dict(selected=DEFAULT_ANGLES, angles=True, joint="knee_angle", side="r",
                    target_min=30, target_max=60)
    try:
        raw = json.loads(_angle_file().read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return defaults
        keys = raw.get("selected")
        if isinstance(keys, list):
            selected = tuple(k for k in COORDINATES if k in keys)
            if selected or not keys:
                defaults.update(selected=selected, angles=raw.get("angles") is not False)
        if raw.get("joint") in tuple(JOINTS) and raw.get("side") in ("r", "l"):
            low, high = float(raw["target_min"]), float(raw["target_max"])
            if math.isfinite(low) and math.isfinite(high) and low < high:
                defaults.update(joint=raw["joint"], side=raw["side"], target_min=low, target_max=high)
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        pass
    return defaults


class AnglePicker(ttk.Frame):
    """Local draft of graph choices. Only Apply changes the live display."""

    def __init__(self, parent, selected):
        super().__init__(parent)
        self.choices = {}
        self.count = tk.StringVar(self)
        buttons = ttk.Frame(self)
        buttons.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 8))
        for label, keys in (("Select all", COORDINATES), ("Clear", ()), ("Defaults", DEFAULT_ANGLES)):
            ttk.Button(buttons, text=label, command=lambda keys=keys: self.select(keys)).pack(side="left", padx=3)
        ttk.Label(buttons, textvariable=self.count).pack(side="right", padx=5)
        for column, (title, group) in enumerate(GROUPS.items()):
            section = ttk.LabelFrame(self, text=title, padding=8)
            section.grid(row=1, column=column, sticky="nsew", padx=3)
            if group is not CENTRAL:
                for col, label in enumerate(("Right", "Left"), 1):
                    ttk.Label(section, text=label).grid(row=0, column=col, padx=4)
            for row, (joint, label) in enumerate(group.items(), 1):
                if group is CENTRAL:
                    self._check(section, joint, label).grid(row=row, column=0, sticky="w", pady=3)
                else:
                    ttk.Label(section, text=label).grid(row=row, column=0, sticky="w", pady=3)
                    for col, side in enumerate(("r", "l"), 1):
                        self._check(section, f"{joint}_{side}", "").grid(row=row, column=col, pady=3)
        self.select(selected)

    def _check(self, parent, key, label):
        var = self.choices[key] = tk.BooleanVar(self)
        return ttk.Checkbutton(parent, name=key, text=label, variable=var, command=self._update_count)

    def select(self, keys):
        for key, var in self.choices.items():
            var.set(key in keys)
        self._update_count()

    def selected(self):
        return tuple(key for key, var in self.choices.items() if var.get())

    def _update_count(self):
        self.count.set(f"{len(self.selected())} of {len(self.choices)} selected")


class LiveControls(ttk.Frame):
    """Tk owns the controls and display. Only the child process loads GPU libraries."""

    def __init__(self, parent, panels, log, *, sensor_calibration=True):
        super().__init__(parent)
        self.sensor_calibration = sensor_calibration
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
        self.options = dict(performance=True, mirror=False, feedback=False, **_angle_options())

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
                f"Python\n{inst.python}\n\nDuring Live, local programs can read the selected preview "
                "and any camera and motion data sent with it. "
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
        self.server = FrameApiServer(port=0, log=self.log, sensor_calibration=self.sensor_calibration)
        self.active_key = key
        self._busy = "live"
        self._notice.set("Starting FastM2S…")
        self.worker.start(self.installation, self.server.port, str(key), sensor_calibration=self.sensor_calibration)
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
        if header.get("camera"):
            status += " · " + header["camera"]
        if header.get("fit") and header["state"] in ("live", "calib"):
            status += " · Fit " + header["fit"]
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
        tabs = ttk.Notebook(body)
        tabs.pack(fill="both", expand=True, pady=(0, 12))
        graphs = ttk.Frame(tabs, padding=12)
        display_tab = ttk.Frame(tabs, padding=12)
        setup = ttk.Frame(tabs, padding=12)
        tabs.add(graphs, text="OpenSim angles")
        tabs.add(display_tab, text="Display and feedback")
        tabs.add(setup, text="Installation")
        inst = self.installation
        heading = "FastM2S " + inst.version if inst else "FastM2S installation"
        ttk.Label(setup, text=heading, font=("Segoe UI", 11, "bold")).pack(anchor="w")
        if inst:
            ttk.Label(setup, text=str(inst.root), wraplength=480).pack(anchor="w", pady=3)
        ttk.Label(setup, textvariable=self._details, wraplength=480).pack(anchor="w")
        if inst is None or inst.issue:
            tabs.select(setup)
            ttk.Label(setup, wraplength=480, text=(
                "Click Complete setup to build the live engines." if inst and inst.can_setup else
                "Use your approved SAM files or Hugging Face login. Run install.bat in the extracted FastMesh2Sim "
                "folder, then choose that folder here. Repository access is required."
            )).pack(anchor="w", pady=6)
        row = ttk.Frame(setup)
        row.pack(fill="x", pady=(6, 14))
        state = "disabled" if self._busy else "normal"
        ttk.Button(row, text="Choose folder…", command=locate, state=state).pack(side="left")
        ttk.Button(row, text="Detect again", command=lambda: (self.scan(), close()), state=state).pack(side="left", padx=5)
        ttk.Button(row, text="Install guide", command=lambda: webbrowser.open(INSTALL_URL)).pack(side="right")

        flags = {key: tk.BooleanVar(win, self.options[key])
                 for key in ("angles", "performance", "mirror", "feedback")}
        ttk.Checkbutton(graphs, text="Show angle graphs", variable=flags["angles"]).pack(anchor="w", pady=(0, 8))
        picker = AnglePicker(graphs, self.options["selected"])
        picker.pack(fill="x")
        ttk.Label(graphs, text="Paired angles share a graph. Use Prev, Next or the mouse wheel to browse.",
                  wraplength=560).pack(anchor="w", pady=(12, 4))
        feedback_note = ttk.Label(graphs, foreground="#945500")
        feedback_note.pack(anchor="w")

        def explain_feedback():
            feedback_note.configure(text="Turn off participant feedback under Display and feedback to see graphs."
                                    if flags["feedback"].get() else "")

        explain_feedback()
        display = ttk.LabelFrame(display_tab, text="Display", padding=10)
        display.pack(fill="x")
        for i, (key, name) in enumerate((("performance", "Performance"), ("mirror", "Mirror video"))):
            ttk.Checkbutton(display, text=name, variable=flags[key]).grid(row=0, column=i, sticky="w", padx=6, pady=3)
        feedback = ttk.LabelFrame(display_tab, text="Participant feedback", padding=10)
        feedback.pack(fill="x", pady=10)
        ttk.Checkbutton(feedback, text="Show participant feedback", variable=flags["feedback"],
                        command=explain_feedback).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 8))
        joint = ttk.Combobox(feedback, state="readonly", values=list(JOINTS.values()), width=24)
        joint.set(JOINTS[self.options["joint"]])
        joint.grid(row=1, column=0, columnspan=2, sticky="ew")
        side = ttk.Combobox(feedback, state="readonly", values=["Right", "Left"], width=9)
        side.set("Right" if self.options["side"] == "r" else "Left")
        side.grid(row=1, column=2, columnspan=2, sticky="ew", padx=(8, 0))

        def update_side(event=None):
            central = list(JOINTS)[joint.current()] in CENTRAL
            side.configure(state="disabled" if central else "readonly")
            if central:
                side.set("")
            elif not side.get():
                side.set("Right" if self.options["side"] == "r" else "Left")

        joint.bind("<<ComboboxSelected>>", update_side)
        update_side()
        entries = []
        for col, key, name in ((0, "target_min", "Min (°)"), (2, "target_max", "Max (°)")):
            ttk.Label(feedback, text=name).grid(row=2, column=col, padx=6, pady=8)
            entry = ttk.Entry(feedback, width=8)
            entry.insert(0, str(self.options[key]))
            entry.grid(row=2, column=col + 1)
            entries.append(entry)
        ttk.Label(feedback, text="Feedback replaces the graphs. Mirroring keeps anatomical sides.",
                  wraplength=390).grid(row=3, column=0, columnspan=4, sticky="w")

        def apply():
            try:
                low, high = (float(e.get().replace(",", ".")) for e in entries)
                if not (math.isfinite(low) and math.isfinite(high) and low < high):
                    raise ValueError
            except ValueError:
                messagebox.showerror("Target range", "Enter two numbers with the minimum below the maximum.", parent=win)
                return
            selected = picker.selected()
            preferences = dict(selected=selected, angles=flags["angles"].get(),
                               joint=list(JOINTS)[joint.current()], side=side.get()[:1].lower() or self.options["side"],
                               target_min=low, target_max=high)
            self.options.update({key: var.get() for key, var in flags.items()})
            self.options.update(preferences)
            try:
                path = _angle_file()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(preferences), encoding="utf-8")
            except OSError as exc:
                self.log(f"Could not save FastM2S angle settings ({exc})")
            if self.view is not None:
                self.view.configure_view(**self.options)
            close()

        ttk.Button(body, text="Apply", command=apply).pack(side="right")
        ttk.Button(body, text="Cancel", command=close).pack(side="right", padx=6)
