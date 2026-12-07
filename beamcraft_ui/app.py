# BeamCraft - main window
# Copyright (c) 2026  Tarfu Air - GPL-3.0-or-later

import copy
import os
import queue
import sys
import threading
import time
import traceback
import tkinter as tk
from pathlib import Path as FilePath
from tkinter import filedialog, messagebox, ttk

import numpy as np

try:   # drag & drop of files from the file explorer (optional)
    from tkinterdnd2 import TkinterDnD, DND_FILES
except Exception:
    TkinterDnD = None
    DND_FILES = None

try:
    from PIL import Image, ImageTk
except ImportError:
    Image = ImageTk = None

from beamcraft_core import (APP_NAME, APP_VERSION, load_svg, build_job, write_gcode, View,
                            load_settings, save_settings, load_bitmap, BITMAP_EXT)
from beamcraft_core.geometry import prim_points, burn_polylines
from beamcraft_core.machine import GrblConnection
from beamcraft_core.settings import config_path
from beamcraft_core.simulate import estimate_job_time

from .theme import APP, apply_theme, Toast, Tooltip, pill, set_pill
from .page_design import DesignPage
from .page_machine import MachinePage
from .page_settings import SettingsPage
from .page_about import AboutPage

PAGES = (("design", "Files"), ("machine", "Machine"), ("settings", "Settings"), ("about", "About"))


def resource_dir():
    """Folder of the bundled resources (works with PyInstaller)."""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def ring_depths(rings):
    """Nesting depth of each ring inside the others (for drawing holes)."""
    from beamcraft_core.offset import point_in_ring
    n = len(rings)
    if n <= 1:
        return [0] * n
    return [sum(1 for j, q in enumerate(rings) if j != i and len(q) >= 3 and point_in_ring(r[0], q))
            for i, r in enumerate(rings)]


class Design:
    """One file placed on the work area."""
    _next = 1

    def __init__(self, doc, path, view=None):
        self.id = Design._next
        Design._next += 1
        self.doc = doc
        self.path = path
        self.view = view or View()

    @property
    def name(self):
        return os.path.basename(self.path)


class BeamCraftApp:
    def __init__(self):
        self.dnd_ok = False
        if TkinterDnD is not None:
            try:
                self.root = TkinterDnD.Tk()
                self.dnd_ok = True
            except Exception:
                self.root = tk.Tk()
        else:
            self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.geometry("1366x820")
        self.root.minsize(1100, 660)
        try:
            self.root.iconbitmap(os.path.join(resource_dir(), "icone.ico"))
        except Exception:
            pass
        apply_theme(self.root)
        self.root.rowconfigure(1, weight=1)
        self.root.columnconfigure(0, weight=1)

        # state
        self.settings, self.ui_state = load_settings()
        self.designs = []          # Design objects, in output order
        self.active_id = None      # design selected on the work area
        self.job = None
        self.job_cache = None
        self.job_time = 0.0
        self.warnings = []
        self._build_token = 0
        self._results = queue.Queue()
        self.preview_dark = self.ui_state.get("preview_dark", True)
        self.show_travel = tk.BooleanVar(value=self.ui_state.get("show_travel", True))
        self.grbl = GrblConnection()

        self.toast = Toast(self.root)
        self.root.report_callback_exception = self._on_tk_error
        self._icons = {}
        self._load_icons()
        self._build_header()
        self._build_pages()
        self._build_status()
        self._bind_keys()
        self.show_page(self.ui_state.get("page", "design") if self.ui_state.get("page") != "about" else "design")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(30, self._poll)
        from . import theme as _th
        if "fallback" in _th.THEME_NAME:
            self.root.after(800, lambda: self.toast.show(
                "The bundled Sun Valley theme could not be loaded: simplified dark theme used.", "warn", 6000))

    def run(self):
        self.root.mainloop()

    # ------------------------------------------------------------- build ---
    def _load_icons(self):
        if Image is None:
            return
        base = resource_dir()
        for key, name, size in (("flip_h", "flipH.png", (16, 16)), ("flip_v", "flipV.png", (16, 16)),
                                ("rot_cw", "rotateCW.png", (16, 16)), ("rot_ccw", "rotateCCW.png", (16, 16)),
                                ("home", "home.png", (22, 22)), ("aim", "aim.png", (16, 16)),
                                ("pause", "pause.png", (14, 14)), ("play", "play.png", (14, 14)),
                                ("stop", "stop.png", (14, 14))):
            try:
                img = Image.open(os.path.join(base, name)).convert("RGBA").resize(size, Image.LANCZOS)
                self._icons[key] = ImageTk.PhotoImage(img)
            except Exception:
                pass
        # dark variant of the aim icon, readable on the blue "selected" toggle
        try:
            img = Image.open(os.path.join(base, "aim.png")).convert("RGBA").resize((16, 16), Image.LANCZOS)
            r, g, b, a = img.split()
            dark = Image.merge("RGBA", (r.point(lambda v: 12), g.point(lambda v: 14), b.point(lambda v: 18), a))
            self._icons["aim_on"] = ImageTk.PhotoImage(dark)
        except Exception:
            pass
        try:
            logo = Image.open(os.path.join(base, "logo_wht.png")).convert("RGBA")
            h = 30
            w = int(logo.width * h / logo.height)
            self._icons["logo"] = ImageTk.PhotoImage(logo.resize((w, h), Image.LANCZOS))
            self._icons["logo_big"] = ImageTk.PhotoImage(logo.resize((int(logo.width * 90 / logo.height), 90),
                                                                     Image.LANCZOS))
        except Exception:
            pass

    def aim_image(self):
        """Image option for the Aim toggle buttons (dark icon when selected)."""
        if "aim" not in self._icons:
            return ""
        if "aim_on" in self._icons:
            return (self._icons["aim"], "selected", self._icons["aim_on"])
        return self._icons["aim"]

    def _build_header(self):
        hdr = ttk.Frame(self.root, style="Header.TFrame", padding=(14, 8, 14, 6))
        hdr.grid(row=0, column=0, sticky="ew")
        hdr.columnconfigure(2, weight=1)
        if "logo" in self._icons:
            ttk.Label(hdr, image=self._icons["logo"]).grid(row=0, column=0, padx=(0, 18))
        else:
            ttk.Label(hdr, text=APP_NAME, style="Title.TLabel").grid(row=0, column=0, padx=(0, 18))
        nav = ttk.Frame(hdr)
        nav.grid(row=0, column=1, sticky="w")
        self.page_var = tk.StringVar(value="design")
        for i, (key, label) in enumerate(PAGES):
            ttk.Radiobutton(nav, text=label, value=key, variable=self.page_var, style="Nav.Toggle.TButton",
                            command=lambda k=key: self.show_page(k)).grid(row=0, column=i, padx=3)
        right = ttk.Frame(hdr)
        right.grid(row=0, column=3, sticky="e")
        self.header_state = tk.StringVar(value="Disconnected")
        self.header_pill = pill(right, self.header_state, width=12)
        self.header_pill.grid(row=0, column=0, padx=(0, 8))
        self.header_pill.bind("<Button-1>", lambda e: self.show_page("machine"))
        Tooltip(self.header_pill, "Laser state - click to open the Machine page")
        tk.Frame(self.root, bg=APP["border"], height=1).grid(row=0, column=0, sticky="sew")

    def _build_pages(self):
        host = ttk.Frame(self.root)
        host.grid(row=1, column=0, sticky="nsew")
        host.rowconfigure(0, weight=1)
        host.columnconfigure(0, weight=1)
        self.pages = {
            "design": DesignPage(host, self),
            "machine": MachinePage(host, self),
            "settings": SettingsPage(host, self),
            "about": AboutPage(host, self),
        }
        for p in self.pages.values():
            p.grid(row=0, column=0, sticky="nsew")

    def _build_status(self):
        bar = ttk.Frame(self.root, style="Status.TFrame", padding=(14, 4))
        bar.grid(row=2, column=0, sticky="ew")
        tk.Frame(self.root, bg=APP["border"], height=1).grid(row=2, column=0, sticky="new")
        bar.columnconfigure(2, weight=1)
        self.file_var = tk.StringVar(value="No file - Ctrl+O to import an SVG or an image, "
                                          "or drop files on the work area")
        self.info_var = tk.StringVar(value="")
        self.busy_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.file_var, style="Status.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(bar, textvariable=self.info_var, style="Status.TLabel").grid(row=0, column=1, sticky="w",
                                                                              padx=16)
        ttk.Label(bar, textvariable=self.busy_var, style="Status.TLabel",
                  foreground=APP["accent"]).grid(row=0, column=2, sticky="e", padx=8)
        self.warn_btn = ttk.Button(bar, text="", style="Small.TButton", command=self.show_warnings)
        ttk.Label(bar, text=f"{APP_NAME} {APP_VERSION}", style="Status.TLabel").grid(row=0, column=4,
                                                                                    sticky="e", padx=(8, 0))

    def _bind_keys(self):
        r = self.root
        r.bind_all("<Control-o>", lambda e: self.open_file())
        r.bind_all("<Control-g>", lambda e: self.export_gcode())
        r.bind_all("<F5>", lambda e: self.reload())
        r.bind_all("<Escape>", lambda e: self.pointer_off())
        r.bind_all("<Delete>", self._on_delete_key)
        r.bind_all("<KP_Delete>", self._on_delete_key)
        for i, (key, _l) in enumerate(PAGES, start=1):
            r.bind_all(f"<Control-Key-{i}>", lambda e, k=key: self.show_page(k))

    def _on_delete_key(self, e):
        # Delete removes the selected design, except while typing in a field
        if isinstance(e.widget, (tk.Entry, ttk.Entry, ttk.Combobox, tk.Text)):
            return
        if self.page_var.get() == "design":
            self.remove_active()

    # ------------------------------------------------------------- pages ---
    def show_page(self, key):
        if key not in self.pages:
            key = "design"
        self.page_var.set(key)
        page = self.pages[key]
        page.tkraise()
        if hasattr(page, "on_show"):
            page.on_show()
        self.ui_state["page"] = key

    # -------------------------------------------------------------- files ---
    # ------------------------------------------------------------ designs ---
    @property
    def active(self):
        for d in self.designs:
            if d.id == self.active_id:
                return d
        return self.designs[-1] if self.designs else None

    @property
    def active_index(self):
        a = self.active
        return self.designs.index(a) if a is not None else -1

    # compatibility helpers (active design)
    @property
    def doc(self):
        a = self.active
        return a.doc if a else None

    @property
    def view(self):
        a = self.active
        return a.view if a else View()

    @property
    def svg_path(self):
        a = self.active
        return a.path if a else None

    def docs(self):
        return [d.doc for d in self.designs]

    def select_design(self, design_id):
        if design_id != self.active_id and any(d.id == design_id for d in self.designs):
            self.active_id = design_id
            self._update_file_label()
            for p in self.pages.values():
                if hasattr(p, "on_select"):
                    p.on_select()

    def _update_file_label(self):
        n = len(self.designs)
        if n == 0:
            self.file_var.set("No file - Ctrl+O to import an SVG or an image, or drop files on the work area")
        elif n == 1:
            self.file_var.set(self.designs[0].name)
        else:
            a = self.active
            self.file_var.set(f"{n} designs  ·  selected: {a.name if a else '-'}")

    # -------------------------------------------------------------- files ---
    def open_file(self):
        exts = " ".join("*" + e for e in BITMAP_EXT)
        paths = filedialog.askopenfilenames(
            parent=self.root, title="Import SVG files or images (several allowed)",
            initialdir=self.ui_state.get("last_svg_dir") or None,
            filetypes=[("SVG and images", "*.svg " + exts), ("SVG", "*.svg"), ("Images", exts),
                       ("All files", "*.*")])
        if paths:
            self.ui_state["last_svg_dir"] = os.path.dirname(paths[0])
            self.add_paths(list(paths))

    @staticmethod
    def supported(path):
        return path.lower().endswith((".svg",) + BITMAP_EXT)

    def _load(self, path):
        s = self.settings
        if path.lower().endswith(BITMAP_EXT):
            return load_bitmap(path, dpi=s.dpi)
        return load_svg(path, dpi=s.dpi, force_dpi=s.force_dpi, tol=min(0.005, s.tolerance / 4.0))

    def add_paths(self, paths, at=None):
        """Imports files onto the work area. at: work-area point for the first design."""
        paths = [p for p in paths if os.path.isfile(p)]
        bad = [os.path.basename(p) for p in paths if not self.supported(p)]
        paths = [p for p in paths if self.supported(p)]
        if bad:
            self.toast.show("Not supported (SVG or image only): " + ", ".join(bad[:4]), "warn")
        if not paths:
            return
        self.busy_var.set("● Loading…")
        self.root.update_idletasks()
        first = not self.designs
        added = None
        for i, path in enumerate(paths):
            try:
                doc = self._load(path)
            except Exception as e:
                messagebox.showerror("Error", f"Impossible to read {os.path.basename(path)}:\n{e}")
                continue
            if not doc.shapes and not doc.images:
                self.toast.show(f"{os.path.basename(path)}: no usable path or image.", "warn")
                continue
            d = Design(doc, path, self._free_spot(doc, at if i == 0 else None))
            self.designs.append(d)
            added = d
        self.busy_var.set("")
        if added is None:
            return
        self.active_id = added.id
        self.pointer_off()
        self._update_file_label()
        self.rebuild_job(fit=first)

    # ------------------------------------------------------- drag & drop ---
    def enable_drop(self, ws):
        """Files dropped on a work-area canvas are imported where they are dropped."""
        if not self.dnd_ok:
            return
        try:
            ws.drop_target_register(DND_FILES)
        except Exception:
            return
        ws.dnd_bind("<<DropEnter>>", lambda e: self._drop_hint(ws, True, e))
        ws.dnd_bind("<<DropPosition>>", lambda e: e.action)
        ws.dnd_bind("<<DropLeave>>", lambda e: self._drop_hint(ws, False, e))
        ws.dnd_bind("<<Drop>>", lambda e: self._on_drop(ws, e))

    def _drop_hint(self, ws, on, e):
        ws.delete("dropzone")
        if on:
            w, h = ws.winfo_width(), ws.winfo_height()
            ws.create_rectangle(6, 6, w - 6, h - 6, outline=APP["accent"], width=3, dash=(8, 4), tags="dropzone")
            ws.create_text(w / 2, h / 2, text="Drop to import", fill=APP["accent"],
                           font=("TkDefaultFont", 16, "bold"), tags="dropzone")
        return getattr(e, "action", "copy")

    def drop_files(self, ws, files, x=None, y=None):
        at = ws.vp.to_world(x, y) if x is not None and y is not None else None
        self.show_page("design")
        self.add_paths(list(files), at=at)

    def _on_drop(self, ws, e):
        ws.delete("dropzone")
        files = self.root.tk.splitlist(e.data)
        try:
            x, y = e.x_root - ws.winfo_rootx(), e.y_root - ws.winfo_rooty()
        except Exception:
            x = y = None
        self.drop_files(ws, files, x, y)
        return getattr(e, "action", "copy")

    def _free_spot(self, doc, at=None):
        """Placement of a new design: where it was dropped (kept inside the
        work area when it fits), or next to the others."""
        from beamcraft_core.toolpath import content_bounds
        x0, y0, x1, y1 = content_bounds(doc)
        w, h = x1 - x0, y1 - y0
        if at is not None:
            W, H = self.settings.bed_width, self.settings.bed_height

            def clamp(v, size, total):
                return total / 2 if size >= total else min(max(v, size / 2), total - size / 2)
            wx = w + (2 * (self.settings.layer("image").overscan + 0.5) if doc.images else 0.0)
            return View(x=round(clamp(at.real, wx, W), 2), y=round(clamp(at.imag, h, H), 2))
        if not self.designs:
            # page position, moved in if a raster's overscan would leave the work area
            v = View()
            if doc.images:
                from beamcraft_core.toolpath import placement
                m = self.settings.layer("image").overscan + 0.5
                _M, c, box = placement(doc, v)
                dx = max(0.0, m - min(q.real for q in box))
                if dx > 0:
                    v.x, v.y = round(c.real + dx, 2), round(c.imag, 2)
            return v
        W, H = self.settings.bed_width, self.settings.bed_height
        from beamcraft_core.toolpath import placement
        right = 0.0
        for d in self.designs:          # exact boxes, even for designs not computed yet
            _M, _c, box = placement(d.doc, d.view)
            right = max(right, max(c.real for c in box))
        x = right + 5.0 + w / 2
        if x + w / 2 > W:
            return View(x=round(W / 2, 2), y=round(H / 2, 2))
        return View(x=round(x, 2), y=round(h / 2 + 5.0, 2))

    def open_path(self, path, keep_view=False):
        """Kept for scripts and the command line: imports one file."""
        self.add_paths([path])

    def reload(self):
        """Reloads every design from its file (after editing it), placements kept."""
        if not self.designs:
            return
        for d in self.designs:
            try:
                d.doc = self._load(d.path)
            except Exception as e:
                self.toast.show(f"{d.name}: {e}", "err")
        self.rebuild_job()

    def remove_active(self):
        a = self.active
        if a is None:
            return
        self.designs.remove(a)
        self.active_id = self.designs[-1].id if self.designs else None
        self._update_file_label()
        self.toast.show(f"{a.name} removed from the work area", "info", ms=1800)
        if not self.designs:
            self._clear_job()
        else:
            self.rebuild_job()

    def clear_all(self):
        if not self.designs:
            return
        if len(self.designs) > 1 and not messagebox.askyesno(
                "Clear", f"Remove the {len(self.designs)} designs from the work area?"):
            return
        self.designs = []
        self.active_id = None
        self._update_file_label()
        self._clear_job()

    def _clear_job(self):
        self._build_token += 1
        self.job = None
        self.job_cache = None
        self.warnings = []
        self.info_var.set("")
        self.warn_btn.grid_remove()
        self.pointer_off()
        for p in self.pages.values():
            if hasattr(p, "on_job"):
                p.on_job(False)

    # ---------------------------------------------------------------- job ---
    def rebuild_job(self, fit=False):
        """Builds the job in a background thread: the UI stays responsive."""
        if not self.designs:
            self._clear_job()
            return
        self._build_token += 1
        token = self._build_token
        items = [(d.doc, copy.deepcopy(d.view)) for d in self.designs]
        ids = [d.id for d in self.designs]
        settings = copy.deepcopy(self.settings)
        self.busy_var.set("● Computing…")

        def work():
            try:
                job = build_job(items, settings)
                caches = self._make_caches(None, job, None, settings)
                t, _sim = estimate_job_time(job, settings, max_prims=150_000)
                self._results.put(("job", token, (job, caches, t, settings, fit, ids)))
            except Exception as e:  # pragma: no cover - shown to the user
                self._results.put(("job_error", token, e))

        threading.Thread(target=work, daemon=True).start()

    def _make_caches(self, doc, job, view, s):
        layers, travel = [], []
        pos = job.ref
        for L in job.layers:
            if L.kind == "raster":
                if L.paths:
                    travel.append((pos, L.paths[0][0]))
                    pos = prim_points(*L.paths[-1])[-1]
                continue
            polys = []
            for st, pr in L.paths:
                travel.append((pos, st))
                polys.extend(np.array(p) for p in burn_polylines(st, pr, 8))
                pos = prim_points(st, pr)[-1]
            layers.append((L.name, polys))
        if s.return_to_origin:
            travel.append((pos, job.ref))
        return None, (layers, travel, job.bounds)

    def _apply_job(self, job, caches, t, settings, fit, ids=()):
        # layers discovered by the worker are remembered in the real settings
        for k, L in settings.layers.items():
            self.settings.layers.setdefault(k, L)
        self.job = job
        _unused, self.job_cache = caches
        by_id = {d.id: d for d in self.designs}
        for i, did in enumerate(ids):
            d = by_id.get(did)
            if d is not None and (d.view.x is None or d.view.y is None) and i < len(job.centers):
                d.view.x, d.view.y = round(job.centers[i].real, 2), round(job.centers[i].imag, 2)
        self.job_time = t
        self.warnings = job.warnings
        self.busy_var.set("")
        t = int(round(t))
        b = job.bounds
        self.info_var.set(f"{b[2] - b[0]:.1f} × {b[3] - b[1]:.1f} mm   ·   {job.n_paths} paths   ·   "
                          f"≈ {t // 3600}h{(t % 3600) // 60:02d}m{t % 60:02d}s"
                          + (f"   ·   {self.doc.size_source}" if len(self.designs) == 1 else ""))
        if self.warnings:
            self.warn_btn.configure(text=f"⚠ {len(self.warnings)}")
            self.warn_btn.grid(row=0, column=3, sticky="e", padx=4)
        else:
            self.warn_btn.grid_remove()
        for p in self.pages.values():
            if hasattr(p, "on_job"):
                p.on_job(fit)

    def show_warnings(self):
        if self.warnings:
            messagebox.showwarning("Warnings", "\n\n".join(self.warnings))

    # ------------------------------------------------------------- export ---
    def has_output(self):
        return self.job is not None and any(L.paths for L in self.job.layers)

    def gcode_lines(self, marks=None):
        src = " + ".join(d.name for d in self.designs)
        return write_gcode(self.job, self.settings, src, APP_VERSION, marks=marks)

    def export_gcode(self):
        if not self.has_output():
            self.toast.show("Nothing to engrave or cut: open a file first.", "warn")
            return
        first = self.designs[0].path
        initial = FilePath(first).with_suffix(".gcode").name
        if self.job.overflow:
            self.toast.show("Warning: this job goes outside the work area.", "err", ms=5000)
        path = filedialog.asksaveasfilename(
            parent=self.root, title="Save G-code", defaultextension=".gcode",
            initialdir=self.ui_state.get("last_gcode_dir") or os.path.dirname(first),
            initialfile=initial, filetypes=[("G-code", "*.gcode *.nc *.gc"), ("All files", "*.*")])
        if not path:
            return
        self.ui_state["last_gcode_dir"] = os.path.dirname(path)
        lines = self.gcode_lines()
        try:
            FilePath(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception as e:
            messagebox.showerror("Error", f"Impossible to write the G-code file:\n{e}")
            return
        self.save()
        self.toast.show(f"G-code saved: {os.path.basename(path)}  ({len(lines)} lines)", "ok")

    # ---------------------------------------------------------- placement ---
    def rotate(self, deg):
        self.view.rotation = ((self.view.rotation or 0.0) + deg) % 360
        self.rebuild_job()

    def flip(self, h):
        if h:
            self.view.flip_h = not self.view.flip_h
        else:
            self.view.flip_v = not self.view.flip_v
        self.rebuild_job()

    def center_job(self):
        if self.active is None:
            return
        self.set_placement(x=self.settings.bed_width / 2, y=self.settings.bed_height / 2)

    def set_placement(self, **kw):
        if self.active is None:
            return
        for k, v in kw.items():
            if k == "rotation":
                v = v % 360.0
            setattr(self.view, k, v)
        self.pages["design"].show_placement()
        self.rebuild_job()

    def preview_placement(self, **kw):
        """Live values while dragging on the work area."""
        self.pages["design"].show_placement(**kw)

    # ------------------------------------------------------------ pointer ---
    def aim_at(self, gpos, wpos):
        """gpos: G-code / work coordinates, wpos: work-area point (for display)."""
        if not self.grbl.connected:
            self.toast.show("Connect to the laser (Machine page) to aim at a point.", "warn")
            return
        s = self.settings
        from beamcraft_core.settings import POINTER_MAX_PCT
        pct = min(s.pointer_power_pct, POINTER_MAX_PCT)
        try:
            self.grbl.pointer_at(gpos.real, gpos.imag, s.max_power * pct / 100.0,
                                 feed=self.pages["machine"].feed(), timeout=s.pointer_timeout)
        except Exception as e:
            self.toast.show(str(e), "err")
            return
        self._aim_world = wpos
        for p in self._workspaces():
            p.set_pointer(False)
            p.target_marker(wpos)

    def pointer_off(self):
        if self.grbl.connected and self.grbl.pointer_active:
            self.grbl.pointer_off()

    # ------------------------------------------------------------ errors ---
    def _on_tk_error(self, exc, val, tb):
        """Unexpected error in a button / event handler: logged and shown,
        the application keeps running."""
        log_exception(exc, val, tb)
        try:
            self.toast.show(f"Unexpected error: {val}\nDetails in {log_path()}", "err", ms=8000)
        except Exception:
            pass

    def _workspaces(self):
        return [self.pages["design"].ws, self.pages["machine"].view]

    def set_preview_dark(self, dark):
        self.preview_dark = dark
        self.ui_state["preview_dark"] = dark
        for p in self.pages.values():
            if hasattr(p, "set_dark"):
                p.set_dark(dark)

    # ------------------------------------------------------------ polling ---
    def _poll(self):
        try:
            while True:
                kind, token, payload = self._results.get_nowait()
                if token != self._build_token:
                    continue        # a newer computation is running
                if kind == "job":
                    self._apply_job(*payload)
                else:
                    self.busy_var.set("")
                    messagebox.showerror("Error", f"Computation failed:\n{payload}")
        except queue.Empty:
            pass
        try:
            for _ in range(500):
                kind, payload = self.grbl.events.get_nowait()
                self.pages["machine"].on_event(kind, payload)
                if kind == "status" and payload.get("WPos"):
                    wp = payload["WPos"]
                    for w in self._workspaces():
                        w.set_head(complex(wp[0], wp[1]))
                elif kind == "pointer-error":
                    self._aim_world = None
                    for w in self._workspaces():
                        w.set_pointer(False)
                        w.target_marker(None)
                    self.toast.show(payload, "err", ms=6000)
                elif kind == "pointer":
                    for w in self._workspaces():
                        w.set_pointer(payload, getattr(self, "_aim_world", None))
                        w.target_marker(None)
                    if payload:
                        self.toast.show("Aiming dot ON (low power) - Esc or Aim off to stop.", "warn", ms=2500)
                elif kind == "disconnected":
                    for w in self._workspaces():
                        w.set_head(None)
                        w.set_pointer(False)
                if kind == "status":
                    st = payload.get("state", "?")
                    if st != self.header_state.get():
                        self.header_state.set(st)
                        set_pill(self.header_pill, st)
                elif kind == "disconnected":
                    self.header_state.set("Disconnected")
                    set_pill(self.header_pill, "Disconnected")
        except queue.Empty:
            pass
        self.root.after(30, self._poll)

    # -------------------------------------------------------------- close ---
    def save(self):
        self.ui_state["show_travel"] = bool(self.show_travel.get())
        for p in self.pages.values():
            if hasattr(p, "store_ui"):
                p.store_ui(self.ui_state)
        save_settings(self.settings, self.ui_state)

    def on_close(self):
        try:
            if self.grbl.connected:
                self.grbl.disconnect("application closed")
        finally:
            self.save()
            self.root.destroy()


def log_path():
    return config_path().parent / "beamcraft.log"


def log_exception(exc, val, tb):
    try:
        p = log_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and p.stat().st_size > 1_000_000:
            p.write_text("", encoding="utf-8")
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} {APP_NAME} {APP_VERSION}\n")
            f.write("".join(traceback.format_exception(exc, val, tb)))
    except Exception:
        pass
    try:
        traceback.print_exception(exc, val, tb)
    except Exception:
        pass


def _install_crash_log():
    """The windowed .exe has no console (sys.stderr is None): every uncaught
    error, in the main thread or in a worker thread, goes to beamcraft.log."""
    if sys.stderr is None or sys.stdout is None:
        try:
            p = log_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            f = open(p, "a", encoding="utf-8", buffering=1)
            if sys.stderr is None:
                sys.stderr = f
            if sys.stdout is None:
                sys.stdout = f
        except Exception:
            pass
    sys.excepthook = log_exception
    threading.excepthook = lambda a: log_exception(a.exc_type, a.exc_value, a.exc_traceback)


def main():
    _install_crash_log()
    app = BeamCraftApp()
    probe = os.environ.get("BEAMCRAFT_STARTUP_PROBE")
    if probe:      # diagnostics: time at which the window is ready (tools/startup_time.py)
        def _ready():
            with open(probe, "w") as f:
                f.write(repr(time.time()))
        app.root.after_idle(lambda: app.root.after(1, _ready))
    files = [f for f in sys.argv[1:] if os.path.isfile(f)]
    if files:
        app.root.after(200, lambda: app.add_paths(files))
    app.run()
