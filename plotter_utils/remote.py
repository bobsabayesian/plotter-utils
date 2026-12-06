import collections
import copy
import hmac
import io
import json
import os
import re
import secrets
import socket
import tempfile
import threading
import time
from dataclasses import fields
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import vpype

from .config import MachineProfile
from .compose import cards_outline_document, cards_registration_document, compose_cards
from .drawing import (bounding_box_document, document_to_png, document_to_svg_text, page_size_label, page_size_string,
                      registration_ticks_svg, rotate_document, svg_page_size_mm, write_svg)
from .gcode import document_to_gcode, estimate_plot
from .gcode_sender import GrblError, GrblStopped, connect, read_gcode
from .job import wait_with_cancel
from .leveling import build_z_map, down_z_at, grid_points, ladder_gcode, refine_z_map, z_map_summary
from .layers import extract_layer, layer_summaries, read_document
from .optimize import optimize_document, split_into_parts

__all__ = ["RemoteControl", "serve_remote", "qr_svg"]

# Servers started in this process. setdefault keeps the list across %autoreload, so a
# re-run cell can still find and stop the server it started last time.
_ACTIVE = globals().setdefault("_ACTIVE", [])

MAX_JOG_MM = 100
# Profile fields that say how to reach the machine; reloading saved settings never changes them
CONNECTION_FIELDS = {"name", "test_mode", "port", "baud", "agent_url", "agent_token"}
Z_RANGE = (0, 9)

def qr_svg(text, scale=6):
    """
    Returns a QR code for `text` as an SVG string (black on white with a quiet border,
    so it scans in dark mode too).
    """
    import io
    import segno
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=scale, border=4,
                                     dark="#000", light="#fff", xmldecl=False, svgns=True)
    return buf.getvalue().decode()

def _in_notebook():
    try:
        from IPython import get_ipython
        return get_ipython() is not None
    except ImportError:
        return False

class RemoteError(Exception):
    """Raised for requests the server refuses; the message is shown on the page."""

class RemoteControl:
    """
    A small web UI (for a tablet or phone) that drives the plotter: calibrate pen
    up/down, jog and set zero, draw registration marks, and plot one chosen file.

    Created by serve_remote(); the HTTP server runs on a background thread so the
    Jupyter cell returns immediately. All hardware access goes through one
    connection, one job at a time; only /api/stop is allowed while a job runs.
    """

    def __init__(self, profile, connection, file=None, optimize=True, tick_length="2mm",
                 allow_laser=False, save_path=None, token=None):
        self.profile = profile
        self.conn = connection
        self.file = file
        self.optimize = optimize
        self.tick_mm = vpype.convert_length(tick_length) / vpype.convert_length("1mm")
        self.allow_laser = allow_laser
        self.save_path = save_path

        self.token = _check_token(token) if token else secrets.token_urlsafe(8)
        self.lock = threading.Lock()  # held while a job or command is using the machine
        self.pen_z = profile.pen_up_z
        self.pos = None  # estimated (x, y) mm from zero; None until set_zero
        self.busy = None
        self.progress = (0, 0)
        self.message = "Ready."
        self.httpd = None
        self.rotation = 0  # degrees clockwise: 0, 90, 180, 270
        self.paper = self._paper_from_file()
        self.placements = []     # Placement list when a batch of cards is loaded (see set_batch)
        self._tmp = None         # temp folder holding the composed batch SVG
        self.art_mm = None       # (width, height) mm of the drawn paths, after rotation
        self.layers = []         # LayerSummary list for the loaded SVG
        self.layer_sel = "all"   # a layer id, or "all"
        self.layers_done = set()  # layer ids plotted since the file was loaded
        self._doc_cache = None   # (file key, parsed Document): parsing a big SVG takes seconds
        self._doc_lock = threading.Lock()
        self._previews = collections.OrderedDict()  # preview key -> PNG bytes, most recent last
        self._preview_lock = threading.Lock()
        self._prerender_gen = 0  # bumped to stop an outdated background prerender
        self._load_layers()
        self.requests = collections.deque(maxlen=50)  # recent (time, client ip, path, user agent)
        self.cancel = threading.Event()
        self.counting = False  # True during the start delay, before the machine has moved
        self.needs_unlock = False  # True after a STOP or alarm, until unlock() succeeds
        self._parts = None       # cached plot parts for the current selection (see _plot_parts)
        self._parts_lock = threading.Lock()
        self._parts_jobs = set()  # selection keys being worked out in the background
        self._parts_job_lock = threading.Lock()
        self._parts_failed = None  # the key whose parts could not be worked out
        self.part_sel = 0        # index of the part the Plot button draws
        self.parts_done = set()  # part indexes plotted for the current selection
        self.level = None  # the last tick-ladder grid drawn: {"xs", "ys", "ticks", "step", "check"}, awaiting readings
        self._level_base = None  # for a check: the map the ladders were drawn with
        self.saved_differs = self._saved_differences()
        if self.saved_differs:
            self.message = ("The saved settings file has different " + ", ".join(self.saved_differs) +
                            ". Press Reload saved settings (Advanced) to use it.")

    # ---- state -------------------------------------------------------------

    def state(self):
        p = self.profile
        return {
            "test_mode": p.test_mode, "busy": self.busy, "progress": self.progress,
            "message": self.message, "pen_z": self.pen_z, "pen_up_z": p.pen_up_z,
            "pen_down_z": p.pen_down_z, "pen_settle_s": p.pen_settle_s, "pos": self.pos, "zero_set": self.pos is not None,
            "file": self._file_label(),
            "batch": {"cards": len(self.placements), "names": [pl.name for pl in self.placements]} if self.placements else None,
            "has_preview": bool(self.file and self.file.lower().endswith(".svg")),
            "paper_size": page_size_label(*self.paper) if self.paper else p.paper_size,
            "paper_source": "file" if self.paper else "profile", "tick_mm": self.tick_mm,
            "layers": [{"id": l.id, "name": l.name, "pen": l.pen, "hex": l.hex_color, "paths": l.paths}
                       for l in self.layers],
            "layer": self.layer_sel, "rotation": self.rotation,
            "paper_mm": self.paper, "art_mm": self.art_mm,
            "z_range": Z_RANGE, "start_delay_s": self.profile.start_delay_s,
            "needs_unlock": self.needs_unlock, "layers_done": sorted(self.layers_done),
            "down_here": self._down_here(), "z_map": z_map_summary(p.z_map), "z_map_grid": p.z_map, "level": self.level,
            "level_area_mm": self._level_area(),
            **self._parts_state(),
            "max_paths_per_part": p.max_paths_per_part,
            "save_file": os.path.basename(self.save_path) if self.save_path else None,
            "saved_differs": self.saved_differs,
        }

    def _load_saved(self):
        """The profile in save_path, or None if there is no such file."""
        if not (self.save_path and os.path.exists(self.save_path)):
            return None
        try:
            return MachineProfile.load(self.save_path)
        except (OSError, ValueError, TypeError) as e:
            raise RemoteError(f"Could not read {os.path.basename(self.save_path)}: {e}")

    def _saved_differences(self):
        """Readable names of the settings that differ between save_path and the profile in use."""
        try:
            saved = self._load_saved()
        except RemoteError:
            return []
        if saved is None:
            return []
        names = {"z_map": "height map", "pen_down_z": "pen down height", "pen_up_z": "pen up height"}
        return [names.get(f.name, f.name.replace("_", " ")) for f in fields(saved)
                if f.name not in CONNECTION_FIELDS and getattr(saved, f.name) != getattr(self.profile, f.name)]

    def _save(self):
        """Writes the profile to save_path (if given); the file then matches what is in use."""
        if self.save_path:
            self.profile.save(self.save_path)
            self.saved_differs = []

    def reload_saved(self):
        """Replaces the profile's settings (pen heights, height map, feed, ...) with the ones in
        save_path. Connection settings (port, test mode, agent) are kept."""
        if self.busy:
            raise RemoteError(f"Busy: {self.busy} in progress")
        saved = self._load_saved()
        if saved is None:
            raise RemoteError("No saved settings file" + (f" at {self.save_path}" if self.save_path
                                                          else ": start serve_remote(..., save_path=...)"))
        changed = self._saved_differences()
        for f in fields(saved):
            if f.name not in CONNECTION_FIELDS:
                setattr(self.profile, f.name, getattr(saved, f.name))
        self.saved_differs = []
        name = os.path.basename(self.save_path)
        self.message = (f"Reloaded {name}: " + ", ".join(changed) + " updated." if changed
                        else f"Reloaded {name}: nothing had changed.")

    # ---- plot parts ----------------------------------------------------------

    def _plot_parts(self):
        """
        The current selection (layer or all, rotated, optimized) split into parts of at most
        profile.max_paths_per_part paths, with an estimate for each. Cached: optimizing a
        large file takes a while, and the page polls every second. Choosing another layer,
        file, rotation or part size starts over with no parts done. None for raw G-code.
        """
        if not (self.file and self.file.lower().endswith(".svg")):
            return None
        p = self.profile
        key = self._parts_key()
        with self._parts_lock:
            if self._parts is None or self._parts["key"] != key:
                try:
                    doc = self._view_document(self.layer_sel)
                except KeyError:
                    raise RemoteError("That layer is no longer in the file; set the file again")
                if self.optimize:
                    doc = optimize_document(doc)
                self._parts = {"key": key, "docs": split_into_parts(doc, p.max_paths_per_part),
                               "est_key": None, "est": None}
                self.part_sel, self.parts_done = 0, set()
            parts = self._parts
            est_key = self._est_key()
            if parts["est_key"] != est_key:
                parts["est"] = [estimate_plot(d, p) for d in parts["docs"]]
                parts["est_key"] = est_key
            return parts

    def _parts_key(self):
        return (self.file, self.layer_sel, self.rotation, self.optimize, self.profile.max_paths_per_part)

    def _est_key(self):
        return (self.profile.pen_settle_s, self.profile.draw_feed)

    def _prepare_parts(self, key):
        """Works out the parts for `key` on a background thread (once), so the state the page
        polls never waits for a large file to be optimized."""
        with self._parts_job_lock:
            if key in self._parts_jobs:
                return
            self._parts_jobs.add(key)

        def run():
            try:
                self._plot_parts()
            except Exception:  # e.g. the layer is gone: show no parts rather than retry every poll
                self._parts_failed = key
            finally:
                with self._parts_job_lock:
                    self._parts_jobs.discard(key)
        threading.Thread(target=run, daemon=True, name="plot-parts").start()

    def _parts_state(self):
        empty = {"parts": [], "part": 0, "plot_minutes": None, "parts_pending": False}
        if not (self.file and self.file.lower().endswith(".svg")):
            return empty
        key, parts = self._parts_key(), self._parts
        if parts is None or parts["key"] != key or parts["est_key"] != self._est_key():
            if self._parts_failed == key:
                return empty
            self._prepare_parts(key)
            return {**empty, "parts_pending": True}
        est = parts["est"]
        return {
            "parts": [{"paths": e["paths"], "minutes": round(e["seconds"] / 60, 1), "done": i in self.parts_done}
                      for i, e in enumerate(est)] if len(est) > 1 else [],
            "part": self.part_sel,
            "plot_minutes": round(sum(e["seconds"] for e in est) / 60, 1),
            "parts_pending": False,
        }

    def select_part(self, part):
        parts = self._plot_parts()
        n = len(parts["docs"]) if parts else 1
        part = int(part)
        if not 0 <= part < n:
            raise RemoteError(f"Part must be 1-{n}")
        self.part_sel = part
        self.message = f"Part {part + 1} of {n} selected."

    def set_max_paths(self, n):
        """Most paths per part (0 or None: never split). Saved with the profile."""
        n = int(n or 0)
        if n and not 100 <= n <= 1_000_000:
            raise RemoteError("Paths per part must be 100-1,000,000, or 0 for no splitting")
        self.profile.max_paths_per_part = n or None
        self._save()
        self.message = (f"Long plots are split into parts of at most {n:,} paths." if n
                        else "Plots are no longer split into parts.") + ("" if self.save_path else " (not saved to disk)")

    def _down_here(self):
        """Pen-down Z at the current position: pen_down_z plus the height map's offset there."""
        if self.pos is None:
            return self.profile.pen_down_z
        return down_z_at(self.profile, *self.pos)

    def _level_area(self):
        """Default leveling area (mm): the bed if known, else the profile's paper size."""
        if self.profile.bed_size_mm:
            return list(self.profile.bed_size_mm)
        try:
            w, h = vpype.convert_page_size(self.profile.paper_size)
            mm = vpype.convert_length("1mm")
            return [round(w / mm, 1), round(h / mm, 1)]
        except (ValueError, KeyError):
            return [200, 200]

    def _paper_from_file(self):
        """(width_mm, height_mm) of the loaded SVG's page as it will sit on the machine
        (after any rotation), or None (raw G-code, or no declared size)."""
        if self.file and self.file.lower().endswith(".svg"):
            size = svg_page_size_mm(self.file)
            if size and self.rotation in (90, 270):
                size = (size[1], size[0])
            return size
        return None

    def paper_string(self):
        """The paper size registration marks use: the file's, else profile.paper_size."""
        return page_size_string(*self.paper) if self.paper else self.profile.paper_size

    def set_file(self, path):
        if not os.path.exists(path):
            raise FileNotFoundError(path)
        self.file = path
        self.placements = []
        self.rotation = 0
        self.paper = self._paper_from_file()
        self.layers_done = set()
        self._parts = None  # the same path may hold new content
        self._parts_failed = None
        self._doc_cache = None
        self._load_layers()
        self.message = f"File set: {os.path.basename(path)}"

    def _file_label(self):
        if self.placements:
            w, h = self.paper
            return f"batch: {len(self.placements)} cards on a {w:.0f} x {h:.0f} mm sheet"
        return os.path.basename(self.file) if self.file else None

    def set_batch(self, items, sheet_mm=None, gap_mm=10, margin_mm=10, rotate=0):
        """
        Loads several SVGs as one tiled sheet. Layers are merged by pen, so each pen plots
        every card at once; the Outline and Registration buttons then work per card. `items`
        are paths, (path, copies) pairs or {"file", "copies", "rotate"} dicts (see
        compose_cards). sheet_mm defaults to profile.bed_size_mm. Replaces the loaded file.
        """
        if self.busy:
            raise RemoteError(f"Busy: {self.busy}")
        sheet_mm = sheet_mm or self.profile.bed_size_mm
        if not sheet_mm:
            raise ValueError("Give sheet_mm=(width, height) in mm, or set profile.bed_size_mm first")
        sheet, placements = compose_cards(items, sheet_mm, gap_mm, margin_mm, rotate, self.profile.pens)
        if self._tmp is None:
            self._tmp = tempfile.TemporaryDirectory(prefix="plotter_batch_")
        path = write_svg(sheet, os.path.join(self._tmp.name, "batch.svg"))
        self.set_file(path)  # resets rotation, reads layers and the sheet size
        self.placements = placements
        self.message = f"Loaded {len(placements)} cards. Sheet {sheet_mm[0]:g} x {sheet_mm[1]:g} mm."
        return placements

    def _sheet_px(self):
        mm = vpype.convert_length("1mm")
        return (self.paper[0] * mm, self.paper[1] * mm)

    def _load_layers(self):
        """Lists the SVG's layers for the picker. Several layers start on the first one,
        so a stray tap doesn't draw every color with one pen."""
        self.layers = []
        if self.file and self.file.lower().endswith(".svg"):
            self.layers = layer_summaries(self._source_document(), self.profile.pens)
        self.layer_sel = self.layers[0].id if len(self.layers) > 1 else "all"
        self._measure_art()
        self._prerender()

    def _measure_art(self):
        """Caches the size of the drawn paths (all layers, rotated), so polling the state stays cheap."""
        self.art_mm = None
        if self.file and self.file.lower().endswith(".svg"):
            bounds = self._view_document("all").bounds()
            if bounds is not None:
                mm = vpype.convert_length("1mm")
                self.art_mm = ((bounds[2] - bounds[0]) / mm, (bounds[3] - bounds[1]) / mm)

    def preview_svg(self, layer="all", part=None):
        """
        SVG bytes for the page preview: the whole file, or just one layer drawn at its
        place on the page. With `part` (an index), only that part of the current selection
        when the plot is split. Raises KeyError for an unknown layer or part.
        """
        if part is not None:
            parts = self._plot_parts() if layer == self.layer_sel else None
            if not parts or not 0 <= part < len(parts["docs"]):
                raise KeyError(part)
            doc = parts["docs"][part]
            buf = io.StringIO()
            vpype.write_svg(buf, doc, page_size=doc.page_size)
            return self._with_card_boxes(buf.getvalue().encode())
        if (layer == "all" or not self.layers) and self.rotation == 0:
            with open(self.file, "rb") as f:
                return self._with_card_boxes(f.read())
        doc = self._view_document(layer)
        buf = io.StringIO()
        vpype.write_svg(buf, doc, page_size=doc.page_size)
        return self._with_card_boxes(buf.getvalue().encode())

    PREVIEW_CACHE = 24  # PNG previews kept (each is tens to hundreds of KB)

    def preview_png(self, layer="all", part=None):
        """
        PNG bytes for the page preview, like preview_svg but drawn once on the Pi and cached:
        a browser shows an image of a 100,000-path file at once, where the SVG takes it seconds.
        Raises KeyError for an unknown layer or part.
        """
        boxes = tuple((p.x_mm, p.y_mm, p.width_mm, p.height_mm) for p in self.placements)
        if part is not None:
            parts = self._plot_parts() if layer == self.layer_sel else None
            if not parts or not 0 <= part < len(parts["docs"]):
                raise KeyError(part)
            key = (self._file_key(), parts["key"], part, boxes)
        else:
            key = (self._file_key(), layer, self.rotation, boxes)
        with self._preview_lock:
            if key in self._previews:
                self._previews.move_to_end(key)
                return self._previews[key]
            doc = parts["docs"][part] if part is not None else self._view_document(layer)
            png = document_to_png(doc, boxes_mm=boxes)
            self._previews[key] = png
            while len(self._previews) > self.PREVIEW_CACHE:
                self._previews.popitem(last=False)
            return png

    def _prerender(self):
        """Draws the previews for the whole file and each layer in the background, so a tap
        on a layer shows it at once. A newer call (another file or rotation) stops this one."""
        if not (self.file and self.file.lower().endswith(".svg")):
            return
        self._prerender_gen += 1
        gen = self._prerender_gen
        todo = ["all"] + [l.id for l in self.layers] if len(self.layers) > 1 else ["all"]

        def run():
            for layer in todo:
                if gen != self._prerender_gen:
                    return
                try:
                    self.preview_png(layer)
                except Exception:  # the file changed under us; the page will ask again
                    return
        threading.Thread(target=run, daemon=True, name="preview-prerender").start()

    def _with_card_boxes(self, svg):
        """For a batch, draws a dashed box around every card so the layout is visible in the preview."""
        if not self.placements:
            return svg
        mm = vpype.convert_length("1mm")
        rects = "".join(
            f'<rect x="{p.x_mm * mm:.2f}" y="{p.y_mm * mm:.2f}" width="{p.width_mm * mm:.2f}" '
            f'height="{p.height_mm * mm:.2f}" fill="none" stroke="#888" stroke-width="1.5" stroke-dasharray="8 6"/>'
            for p in self.placements)
        head, _, tail = svg.rpartition(b"</svg>")
        return head + f"<g>{rects}</g>".encode() + b"</svg>" + tail

    def _file_key(self):
        """Identifies the loaded file's content: a changed file gets a new key."""
        st = os.stat(self.file)
        return (self.file, st.st_mtime_ns, st.st_size)

    def _source_document(self):
        """The loaded SVG, parsed once and kept until the file changes. Callers must not modify
        it: _view_document hands out rotated copies."""
        key = self._file_key()
        with self._doc_lock:
            if self._doc_cache is None or self._doc_cache[0] != key:
                self._doc_cache = (key, read_document(self.file))
            return self._doc_cache[1]

    def _view_document(self, layer):
        """The loaded SVG as it will plot: just `layer` (or all), then rotated (always a copy).
        Raises KeyError for an unknown layer."""
        doc = self._source_document()
        if layer != "all" and self.layers:
            doc = extract_layer(doc, layer)
        return rotate_document(doc, self.rotation)

    def set_rotation(self, degrees):
        if self.busy:
            raise RemoteError(f"Busy: {self.busy}")
        if not (self.file and self.file.lower().endswith(".svg")):
            raise RemoteError("Rotation applies to SVG files only")
        if self.placements:
            raise RemoteError("Rotate cards individually: set_batch(..., rotate=90) or a per-item rotate")
        degrees = int(degrees)
        if degrees not in (0, 90, 180, 270):
            raise RemoteError("Rotation must be 0, 90, 180 or 270")
        self.rotation = degrees
        self.paper = self._paper_from_file()
        self._measure_art()
        self._prerender()
        self.message = f"Rotated {degrees}° clockwise." if degrees else "Not rotated."

    def select_layer(self, layer):
        if self.busy:
            raise RemoteError(f"Busy: {self.busy}")
        if layer == "all":
            self.layer_sel = "all"
        elif any(l.id == layer for l in self.layers):
            self.layer_sel = layer
        else:
            raise RemoteError("No such layer")
        self.message = "All layers (one pen)" if layer == "all" else \
            "Layer: {name}. Load the {pen} pen.".format(**next(vars(l) for l in self.layers if l.id == layer))

    def set_tick(self, mm):
        mm = float(mm)
        if not 0.5 <= mm <= 50:
            raise RemoteError("Tick size must be 0.5-50 mm")
        self.tick_mm = mm

    # ---- actions (each returns after updating self.message) ----------------

    def _claim(self, what):
        if not self.lock.acquire(blocking=False):
            raise RemoteError(f"Busy: {self.busy or 'another command'} in progress")
        self.busy = what

    def _release(self):
        self.busy = None
        self.lock.release()

    def _run(self, what, lines, buffered=False):
        """Claims the machine, sends lines, releases. Raises on failure."""
        self._claim(what)
        try:
            self.progress = (0, len(lines))
            self.conn.send_lines(lines, buffered=buffered, on_progress=lambda d, t: setattr(self, "progress", (d, t)))
        finally:
            self._release()

    def move_pen(self, z):
        lo, hi = Z_RANGE
        z = float(z)
        if not lo <= z <= hi:
            raise RemoteError(f"Z must be {lo}-{hi}")
        self._run("pen", ["G90", f"G00 Z{z:g}"])
        self.pen_z = z
        self.message = f"Pen at Z{z:g}"

    def save_pen_height(self, which):
        if which not in ("up", "down"):
            raise RemoteError("which must be 'up' or 'down'")
        z, note = self.pen_z, ""
        if which == "down" and self.profile.z_map and self.pos is not None:
            # The map adds its offset here; store the reference height it is added to
            z = round(self.pen_z - (self._down_here() - self.profile.pen_down_z), 3)
            note = f" (Z{self.pen_z:g} here, less this spot's map offset)"
        setattr(self.profile, f"pen_{which}_z", z)
        self._save()
        self.message = f"Pen {which} height = Z{z:g}{note}" + (" (saved)" if self.save_path else " (not saved to disk)")

    def set_settle(self, seconds):
        """Dwell after every pen move, so the pen has landed/lifted before XY motion continues."""
        seconds = float(seconds)
        if not 0 <= seconds <= 5:
            raise RemoteError("Settle time must be 0-5 s")
        self.profile.pen_settle_s = seconds
        self._save()
        self.message = f"Pen settle time = {seconds:g} s" + (" (saved)" if self.save_path else " (not saved to disk)")

    def draw_test_line(self, mm=10):
        """Lowers the pen, draws a short line along +X from here, raises it. For tuning
        pen-down height and settle time."""
        mm = float(mm)
        p = self.profile
        if self.pen_z != p.pen_up_z:
            raise RemoteError("Raise the pen first")
        if not 1 <= mm <= 50:
            raise RemoteError("Test line must be 1-50 mm")
        if self.pos is not None and p.bed_size_mm and self.pos[0] + mm > p.bed_size_mm[0]:
            raise RemoteError("The test line would leave the bed")
        dwell = [f"G04 P{p.pen_settle_s:g}"] if p.pen_settle_s else []
        self._run("test line", ["G90", f"G00 Z{self._down_here():g}", *dwell,
                                "G91", f"G01 X{mm:g} F{p.draw_feed:g}", "G90",
                                f"G00 Z{p.pen_up_z:g}", *dwell])
        if self.pos is not None:
            self.pos = (self.pos[0] + mm, self.pos[1])
        self.message = f"Drew a {mm:g} mm test line."

    def jog(self, dx, dy):
        dx, dy = float(dx), float(dy)
        if max(abs(dx), abs(dy)) > MAX_JOG_MM:
            raise RemoteError(f"Jog limited to {MAX_JOG_MM} mm")
        if self.pen_z != self.profile.pen_up_z:
            raise RemoteError("Raise the pen before moving")
        bed = self.profile.bed_size_mm
        if self.pos is not None and bed:
            nx, ny = self.pos[0] + dx, self.pos[1] + dy
            if not (0 <= nx <= bed[0] and 0 <= ny <= bed[1]):
                raise RemoteError(f"Would leave the bed {bed}")
        self._run("jog", ["G91", f"G01 X{dx:g} Y{dy:g} F{min(self.profile.draw_feed, 2000):g}", "G90"])
        if self.pos is not None:
            self.pos = (self.pos[0] + dx, self.pos[1] + dy)
        self.message = f"Jogged {dx:g}, {dy:g} mm"

    def unlock(self):
        """Clears the controller's alarm lock ($X), e.g. after STOP. Position is still unknown."""
        self._run("unlock", ["$X"])
        self.needs_unlock = False
        self.message = ("Unlocked. Raise the pen, jog to the paper's corner and set zero again."
                        if self.pos is None else "Unlocked.")

    def set_zero(self):
        self._run("zero", ["G92 X0 Y0"])
        self.pos = (0.0, 0.0)
        self.message = "Zero set here."

    def go_to_zero(self):
        """Moves the pen (raised) back to the X0 Y0 you set, along a straight line."""
        if self.pos is None:
            raise RemoteError("Set zero first; there is no zero point to return to")
        if self.pen_z != self.profile.pen_up_z:
            raise RemoteError("Raise the pen before moving")
        self._run("go to zero", ["G90", f"G01 X0 Y0 F{min(self.profile.draw_feed, 2000):g}"])
        self.pos = (0.0, 0.0)
        self.message = "Back at zero."

    def _require_ready(self):
        if self.pos is None:
            raise RemoteError("Set zero first (jog the pen to the paper's lower-left corner)")
        if self.pen_z != self.profile.pen_up_z:
            raise RemoteError("Raise the pen first")

    def start_outline(self, which="page", delay=None):
        """Draws a rectangle for the paper edge ("page") or the artwork's bounds ("art"), at the
        file's position and rotation, so you can mark where the paper goes (e.g. in dry erase)."""
        self._require_ready()
        if not (self.file and self.file.lower().endswith(".svg")):
            raise RemoteError("An outline needs an SVG file loaded")
        try:
            if which in ("cards", "card_art"):
                if not self.placements:
                    raise RemoteError("Per-card outlines need a batch: call set_batch([...])")
                box = cards_outline_document(self.placements, self._sheet_px(), which)
            else:
                box = bounding_box_document(self._view_document("all"), which)
        except ValueError as e:
            raise RemoteError(str(e))
        # Same route as any SVG, held in memory: no file is written
        doc = read_document(io.StringIO(document_to_svg_text(box)))
        mm = vpype.convert_length("1mm")
        x0, y0, x1, y1 = (v / mm for v in box.bounds())
        if which in ("cards", "card_art"):
            label = "card edge" if which == "cards" else "card artwork"
            size = f"{len(self.placements)} cards"
        else:
            label = ("sheet edge" if self.placements else "paper edge") if which == "page" else "artwork box"
            size = f"{x1 - x0:.1f} x {y1 - y0:.1f} mm ({(x1 - x0) / 25.4:.1f} x {(y1 - y0) / 25.4:.1f} in)"
        self._start_job(f"{label} outline", document_to_gcode(doc, self.profile), size, delay)

    # ---- leveling (see leveling.py) -----------------------------------------

    def start_level_ladder(self, cols=5, rows=4, width_mm=None, height_mm=None, ticks=5, step=0.1, delay=None,
                           check=False):
        """Draws a tick ladder at every point of a cols x rows grid over a width x height area
        from zero. Read the ladders and pass the counts to save_level().

        check=True checks the current height map instead: the ladders go on the map's own grid
        (cols, rows, width and height are ignored), each centred on the map's height there, so a
        right map reads 0 everywhere. save_level() then adds the readings to the map."""
        self._require_ready()
        ticks, step = int(ticks), float(step)
        base = copy.deepcopy(self.profile.z_map) if check else None
        if check and not base:
            raise RemoteError("There is no height map to check: draw the leveling ladders first")
        try:
            if check:
                xs, ys = list(base["xs"]), list(base["ys"])
            else:
                area = self._level_area()
                xs, ys = grid_points(float(width_mm or area[0]), float(height_mm or area[1]), cols, rows, ticks)
            lines = ladder_gcode(self.profile, xs, ys, ticks, step, Z_RANGE, z_map=base)
        except ValueError as e:
            raise RemoteError(str(e))
        level = {"xs": xs, "ys": ys, "ticks": ticks, "step": step, "check": bool(check)}

        def done():
            self.level, self._level_base = level, base
            self.pos = (0.0, 0.0)
            self.message += (" Read each ladder: where the map is right it reads 0." if check
                             else " Read each ladder and enter the counts.")
        name = "map check ladders" if check else "leveling ladders"
        self._start_job(name, lines, f"{len(xs)} x {len(ys)} points", delay, on_done=done)

    def save_level(self, readings):
        """Builds the height map from the ladder readings (rows bottom to top) and saves it."""
        if not self.level:
            raise RemoteError("Draw the leveling ladders first")
        check = self.level.get("check")
        try:
            readings = [[float(v) for v in row] for row in readings]
            if check:
                z_map = refine_z_map(self._level_base, readings, self.level["step"], self.profile)
            else:
                z_map = build_z_map(self.level["xs"], self.level["ys"], readings, self.level["step"], self.profile)
        except (TypeError, ValueError) as e:
            raise RemoteError(f"Readings: {e}")
        self.profile.z_map = z_map
        self._save()
        if check:  # these readings are now in the map: adding them again would double them
            self.level = self._level_base = None
        sm = z_map_summary(z_map)
        flat = [v for row in readings for v in row]
        spread = max(flat) - min(flat)
        if check and spread == 0:
            what = "Height map checks out: every point read the same, so the map is unchanged."
        elif check:
            what = (f"Height map refined: the readings spread over {spread:g} ticks. Offsets now "
                    f"{sm['min']:+.2f} to {sm['max']:+.2f} Z. Check again to confirm.")
        else:
            what = (f"Height map saved: {sm['cols']} x {sm['rows']} points, offsets {sm['min']:+.2f} to "
                    f"{sm['max']:+.2f} Z")
        self.message = what + ("" if self.save_path else " (not saved to disk)")

    def clear_level(self):
        self.profile.z_map = None
        if self.level and self.level.get("check"):  # those readings were relative to the map just cleared
            self.level = self._level_base = None
        self._save()
        self.message = "Height map cleared: the pen uses one down height everywhere."

    def start_registration(self, delay=None, tick_mm=None):
        self._require_ready()
        if tick_mm is not None:
            self.set_tick(tick_mm)
        # Same route as any SVG (SVG text -> Document -> G-code), but held in memory: no file is written
        if self.placements:  # a batch: ticks at the corners of every card's paper
            ticks = document_to_svg_text(cards_registration_document(self.placements, self._sheet_px(), self.tick_mm))
        else:
            ticks = registration_ticks_svg(self.paper_string(), f"{self.tick_mm:g}mm")
        doc = read_document(io.StringIO(ticks))
        self._start_job("registration marks", document_to_gcode(doc, self.profile), delay=delay)

    def start_plot(self, delay=None):
        self._require_ready()
        if not self.file:
            raise RemoteError("No file chosen")
        name = os.path.basename(self.file)
        advance = None
        if self.file.lower().endswith(".svg"):
            parts = self._plot_parts()
            docs, i = parts["docs"], self.part_sel
            if self.layer_sel != "all":
                layer = next(l for l in self.layers if l.id == self.layer_sel)
                name = f"{name} / {layer.name} ({layer.pen})"
                nxt = self._next_layer_after(layer.id)

                def advance(lid=layer.id, nxt=nxt):
                    self.layers_done.add(lid)
                    if nxt:
                        nxt()
            else:
                advance = lambda: self.layers_done.update(l.id for l in self.layers)
            if self.rotation:
                name += f" (rotated {self.rotation}°)"
            if len(docs) > 1:
                name += f", part {i + 1} of {len(docs)}"
                finish = advance

                def advance():
                    if self._parts is not parts:  # the selection changed while plotting
                        return
                    self.parts_done.add(i)
                    left = [k for k in range(len(docs)) if k not in self.parts_done]
                    if left:
                        self.part_sel = next((k for k in left if k > i), left[0])
                        self.message += f" Next: part {self.part_sel + 1} of {len(docs)}, same pen."
                    else:
                        finish()
            lines = document_to_gcode(docs[i], self.profile)
            note = f"about {parts['est'][i]['seconds'] / 60:.1f} min"
        else:
            lines = read_gcode(self.file)
            if not self.allow_laser and any(re.search(r"\bM0?[34]\b", l, re.I) for l in lines):
                raise RemoteError("File uses M3/M4 (laser/spindle); start serve_remote(allow_laser=True) to permit")
            note = f"{len(lines)} lines"
        self._start_job(name, lines, note, delay, on_done=advance)

    def _next_layer_after(self, layer_id):
        """A callback that moves the picker to the following layer once this one finishes."""
        ids = [l.id for l in self.layers]
        if layer_id not in ids or ids.index(layer_id) == len(ids) - 1:
            return None
        nxt = next(l for l in self.layers if l.id == ids[ids.index(layer_id) + 1])

        def advance():
            self.layer_sel = nxt.id
            self.message += f" Next layer: {nxt.name}. Swap to the {nxt.pen} pen."
        return advance

    def _start_job(self, name, lines, note="", delay=None, on_done=None):
        delay = self.profile.start_delay_s if delay is None else float(delay)
        if not 0 <= delay <= 600:
            raise RemoteError("Start delay must be 0-600 s")
        self._claim(name)  # claimed here so a second tap is rejected immediately
        self.progress = (0, len(lines))
        self.message = f"Plotting {name} {note}".strip()
        self.cancel.clear()

        def work():
            try:
                if delay > 0:
                    self.counting = True
                    ok = wait_with_cancel(delay, self.cancel, lambda n: setattr(
                        self, "message", f"{name} starts in {n} s. Press STOP to cancel."))
                    self.counting = False
                    if not ok:
                        self.message = f"Cancelled {name} before it started."
                        return
                    self.message = f"Plotting {name} {note}".strip()
                self.conn.send_lines(lines, buffered=False, on_progress=lambda d, t: setattr(self, "progress", (d, t)))
                self.pen_z = self.profile.pen_up_z
                self.message = f"Done: {name}."
                if on_done:
                    on_done()
            except GrblStopped:  # the STOP button: its own message is already set, so don't overwrite it
                self.pos, self.pen_z = None, self.profile.pen_up_z
            except Exception as e:  # a controller error or alarm
                self.pos, self.pen_z = None, self.profile.pen_up_z
                if _is_lock(e):
                    self.needs_unlock = True
                self.message = f"Plot failed: {e}. Position lost; set zero again."
            finally:
                self._release()

        threading.Thread(target=work, daemon=True).start()

    def stop(self):
        """Emergency stop. Allowed any time, even while a job holds the lock."""
        self.cancel.set()
        if self.counting:  # still in the start delay: the machine hasn't moved, so nothing is lost
            self.message = "Cancelled before the plot started."
            return
        self.pos = None
        self.needs_unlock = True  # a stop mid-move usually leaves GRBL in ALARM:3
        self.message = ("STOPPED. Position lost. If moves are refused, press Unlock; then raise the pen, "
                        "jog to the paper's corner and set zero again.")
        self.conn.stop()

    # ---- server ------------------------------------------------------------

    def start(self, host="0.0.0.0", port=8000):
        remote = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _log(self):
                ua = self.headers.get("User-Agent", "")
                remote.requests.append((time.strftime("%H:%M:%S"), self.client_address[0],
                                        urlparse(self.path).path, ua[:70]))

            def _send(self, code, body, ctype="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def _authorized(self):
                q = parse_qs(urlparse(self.path).query)
                given = self.headers.get("X-Token") or (q.get("token") or [""])[0]
                return hmac.compare_digest(given, remote.token)

            def do_GET(self):
                self._log()
                path = urlparse(self.path).path
                if not self._authorized():
                    return self._send(403, {"error": "bad token"})
                if path == "/":
                    return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
                if path == "/api/state":
                    return self._send(200, remote.state())
                if path == "/api/file.svg" and remote.file and remote.file.lower().endswith(".svg"):
                    q = parse_qs(urlparse(self.path).query)
                    layer = (q.get("layer") or ["all"])[0]
                    part = (q.get("part") or [None])[0]
                    try:
                        svg = remote.preview_svg("all" if layer == "all" else int(layer),
                                                 None if part is None else int(part))
                    except (KeyError, ValueError, RemoteError):
                        return self._send(404, {"error": "no such layer or part"})
                    return self._send(200, svg, "image/svg+xml")
                if path == "/api/preview.png" and remote.file and remote.file.lower().endswith(".svg"):
                    q = parse_qs(urlparse(self.path).query)
                    layer = (q.get("layer") or ["all"])[0]
                    part = (q.get("part") or [None])[0]
                    try:
                        png = remote.preview_png("all" if layer == "all" else int(layer),
                                                 None if part is None else int(part))
                    except (KeyError, ValueError, RemoteError):
                        return self._send(404, {"error": "no such layer or part"})
                    return self._send(200, png, "image/png")
                self._send(404, {"error": "not found"})

            def do_POST(self):
                self._log()
                if not self._authorized():
                    return self._send(403, {"error": "bad token"})
                path = urlparse(self.path).path
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                routes = {
                    "/api/pen": lambda: remote.move_pen(body["z"]),
                    "/api/save_height": lambda: remote.save_pen_height(body["which"]),
                    "/api/jog": lambda: remote.jog(body["dx"], body["dy"]),
                    "/api/settle": lambda: remote.set_settle(body["seconds"]),
                    "/api/test_line": lambda: remote.draw_test_line(body.get("mm", 10)),
                    "/api/unlock": remote.unlock,
                    "/api/zero": remote.set_zero,
                    "/api/goto_zero": remote.go_to_zero,
                    "/api/outline": lambda: remote.start_outline(body.get("which", "page"), body.get("delay")),
                    "/api/registration": lambda: remote.start_registration(body.get("delay"), body.get("tick_mm")),
                    "/api/layer": lambda: remote.select_layer(body["layer"]),
                    "/api/rotate": lambda: remote.set_rotation(body["degrees"]),
                    "/api/plot": lambda: remote.start_plot(body.get("delay")),
                    "/api/level_ladder": lambda: remote.start_level_ladder(
                        body.get("cols", 5), body.get("rows", 4), body.get("width_mm"), body.get("height_mm"),
                        body.get("ticks", 5), body.get("step", 0.1), body.get("delay"), bool(body.get("check"))),
                    "/api/level_save": lambda: remote.save_level(body["readings"]),
                    "/api/level_clear": remote.clear_level,
                    "/api/part": lambda: remote.select_part(body["part"]),
                    "/api/max_paths": lambda: remote.set_max_paths(body.get("n")),
                    "/api/reload_saved": remote.reload_saved,
                    "/api/stop": remote.stop,
                }
                if path not in routes:
                    return self._send(404, {"error": "not found"})
                try:
                    routes[path]()
                    self._send(200, remote.state())
                except (RemoteError, ValueError) as e:  # ValueError: bounds check in gcode generation
                    remote.message = str(e)
                    self._send(409, {"error": str(e)})
                except GrblError as e:  # the controller refused a command
                    if _is_lock(e):
                        remote.needs_unlock = True
                    text = str(e) + (" Press Unlock." if "error:9" in str(e) else "")
                    remote.message = text
                    self._send(409, {"error": text})
                except Exception as e:
                    remote.message = f"Error: {e}"
                    self._send(500, {"error": str(e)})

        self.httpd = ThreadingHTTPServer((host, port), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    @property
    def port(self):
        return self.httpd.server_address[1]

    def url(self):
        return f"http://{_lan_ip()}:{self.port}/?token={self.token}"

    def qr(self, by_name=False):
        """
        Shows the page link as a QR code in a notebook, so a tablet can scan it with
        its camera instead of you typing the link. Does nothing outside a notebook.
        """
        if not _in_notebook():
            return
        from IPython.display import SVG, display
        display(SVG(qr_svg(self.url_by_name() if by_name else self.url())))

    def seen(self, n=15, quiet_polls=True):
        """
        Prints the most recent requests that reached this server: time, client IP, path,
        browser. Use it to check whether a device (e.g. the iPad) is reaching the plotter
        at all. The page's once-a-second status polls are hidden unless quiet_polls=False.
        """
        rows = [r for r in self.requests if not (quiet_polls and r[2] == "/api/state")]
        if not rows:
            print("No requests have reached this server yet.")
        for t, ip, path, ua in rows[-n:]:
            print(f"{t}  {ip:<16} {path:<18} {ua}")

    def url_by_name(self):
        """Same link using <hostname>.local, which survives a changing IP (mDNS; works on Pi OS)."""
        name = socket.gethostname().split(".")[0]
        return f"http://{name}.local:{self.port}/?token={self.token}"

    def shutdown(self):
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()

def _is_lock(err):
    """True when a controller error means GRBL is alarmed/locked and needs $X."""
    text = str(err)
    return "ALARM" in text or "error:9" in text

def _lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packets sent; just picks the outbound interface
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()

def _check_token(token):
    """A fixed token goes into the page's URL, so it must be URL-safe and not trivially short."""
    token = str(token)
    if len(token) < 6 or not re.fullmatch(r"[A-Za-z0-9_.~-]+", token):
        raise ValueError("token must be at least 6 characters of letters, digits, '-', '_', '.' or '~' "
                         "(it is part of the page's URL)")
    return token

def serve_remote(profile, file=None, connection=None, host="0.0.0.0", port=8000, optimize=True,
                 tick_length="2mm", allow_laser=False, save_path=None, show_qr=True, token=None):
    """
    Starts the tablet control page on a background thread and returns the
    RemoteControl (call .shutdown() to stop it, .set_file(path) to change the file).

    With profile.test_mode on (the default) it uses a simulated connection, so you can
    try the whole page with no plotter. The URL contains a random token, which is the
    only access control: anyone on your network who has the link can move the machine,
    and traffic is plain HTTP. Use it on a trusted home network only.

    token  use this token instead of a new random one, so the link (and the tablet's
           bookmark) stays the same across restarts. At least 6 URL-safe characters;
           a fixed token is only as safe as it is hard to guess.
    """
    conn = connection if connection is not None else connect(profile)
    if profile.test_mode and not getattr(conn, "simulated", False):
        raise RuntimeError("profile.test_mode is on but a real connection was supplied")

    # Re-running the cell: stop the server from last time so its port is free again
    while _ACTIVE:
        _ACTIVE.pop().shutdown()

    remote = RemoteControl(profile, conn, file, optimize, tick_length, allow_laser, save_path, token)
    try:
        remote.start(host, port)
    except OSError as e:
        raise OSError(
            f"Port {port} is not available ({e.strerror}). Something outside this notebook is using it: "
            f"try serve_remote(..., port={port + 1}) or port=0 (pick any free port), "
            f"or find it with:  ss -ltnp | grep {port}"
        ) from e
    _ACTIVE.append(remote)
    print(f"Plotter remote ({'TEST MODE' if profile.test_mode else 'LIVE'}): {remote.url()}")
    print(f"  or by name:  {remote.url_by_name()}")
    if show_qr:
        remote.qr()  # scan with the tablet camera; a no-op outside a notebook
    print("  If the page just spins: open the link without ?token=... on the tablet; instant "
          "'bad token' text = network is fine, a spinner = the tablet can't reach this machine.")
    return remote

PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Plotter Remote</title>
<style>
:root{--bg:#f4f4f2;--card:#fff;--ink:#1c1c1e;--mute:#6b6b70;--line:#d9d9de;--accent:#0a64d8;--warn:#b25b00;--stop:#c8261c;--ok:#1a7f37}
@media (prefers-color-scheme:dark){:root{--bg:#111113;--card:#1c1c1f;--ink:#f2f2f4;--mute:#9a9aa2;--line:#34343a;--accent:#4c9bff;--warn:#f0a35a;--stop:#ff5a4f;--ok:#4cc26d}}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.4 -apple-system,system-ui,sans-serif;padding:0 16px 120px}
header{display:flex;gap:10px;align-items:center;padding:14px 0 6px}
h1{font-size:20px;margin:0;flex:1}
.badge{font-size:13px;font-weight:600;padding:3px 10px;border-radius:99px;border:1.5px solid}
.test{color:var(--warn)}.live{color:var(--ok)}
section{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;margin:12px 0}
h2{font-size:14px;letter-spacing:.04em;text-transform:uppercase;color:var(--mute);margin:0 0 10px}
button{font:inherit;min-height:48px;padding:0 16px;border-radius:11px;border:1px solid var(--line);background:var(--card);color:var(--ink)}
button:active{filter:brightness(.9)}button:disabled{opacity:.4}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
.row{display:flex;gap:10px;flex-wrap:wrap}.row>*{flex:1}
.kv{color:var(--mute);font-size:15px;margin:6px 0}.kv b{color:var(--ink)}
#msg{font-weight:600}#bar{height:8px;border-radius:4px;background:var(--line);overflow:hidden;margin-top:8px}
#bar i{display:block;height:100%;width:0;background:var(--accent);transition:width .3s}
.pad{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;max-width:300px;margin:8px auto}
.steps button{flex:1}.steps button.on{background:var(--accent);color:#fff;border-color:var(--accent)}
img{max-width:100%;border:1px solid var(--line);border-radius:8px;background:#fff;margin-top:8px}
#stop{position:fixed;left:16px;right:16px;bottom:max(16px,env(safe-area-inset-bottom));min-height:64px;font-size:20px;font-weight:700;background:var(--stop);border-color:var(--stop);color:#fff;z-index:9}
nav.tabs{display:flex;gap:6px;background:var(--line);padding:4px;border-radius:12px;margin:6px 0 2px}
nav.tabs button{flex:1;min-height:40px;border:0;background:transparent;font-weight:600;color:var(--mute);padding:0 6px;white-space:nowrap}
nav.tabs button.on{background:var(--card);color:var(--ink);box-shadow:0 1px 3px rgba(0,0,0,.15)}
.big button{min-height:64px;font-size:19px;font-weight:600}
.row button.on{background:var(--accent);color:#fff;border-color:var(--accent)}
#alarm,#differs{border-color:var(--warn)}#alarm h2,#differs h2{color:var(--warn)}
#unlockmain{width:100%;background:var(--warn);border-color:var(--warn);color:#fff;font-weight:600}
.layers{display:flex;flex-direction:column;gap:8px}
.layers button{display:flex;align-items:center;gap:12px;text-align:left;min-height:56px;padding:6px 12px}
.layers button.on{border:2px solid var(--accent)}
.layers .sw{flex:0 0 26px;height:26px;border-radius:50%;border:1px solid var(--line)}
.layers .nm{flex:1;line-height:1.25}.layers .nm small{display:block;color:var(--mute);font-size:14px}
.layers .ck{flex:0 0 auto;color:var(--ok);font-weight:700}
.znow{font-size:28px;font-weight:700;text-align:center;margin:4px 0 8px}
#notes:empty{display:none}#notes{color:var(--warn)}
#partbox{margin-top:10px}#parts{display:flex;flex-wrap:wrap;gap:8px}#parts button{flex:0 0 auto;min-width:64px}
#parts button.done{color:var(--ok)}#parts button.on{background:var(--accent);color:#fff;border-color:var(--accent)}
input.num{min-height:44px;font:inherit;text-align:center;border-radius:11px;border:1px solid var(--line);padding:0 6px;background:var(--card);color:var(--ink);width:100%}
.lvset{display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px 10px;margin:8px 0}.lvset label{font-size:14px;color:var(--mute);display:flex;flex-direction:column;justify-content:flex-end}
#readgrid,#mapview{display:grid;gap:6px;margin:8px 0}#readgrid span,#mapview span{font-size:12px;color:var(--mute);text-align:center;align-self:center}
#mapview .mc{min-height:44px;display:flex;align-items:center;justify-content:center;border:1px solid var(--line);border-radius:11px;font-size:15px;font-variant-numeric:tabular-nums;color:var(--ink)}
#lvmodes{margin-top:10px}
</style></head><body>
<header><h1>Plotter Remote</h1><span id="mode" class="badge"></span></header>
<nav class="tabs"><button data-t="main">Plot</button><button data-t="level">Height map</button><button data-t="adv">Advanced</button></nav>
<section><h2>Status</h2><div id="msg">…</div><div id="bar"><i></i></div>
<div class="kv">Position from zero: <b id="pos">not set</b></div></section>
<section id="differs" hidden><h2>Saved settings not loaded</h2>
<div class="kv" id="differstext"></div>
<button class="reload" style="width:100%">Reload saved settings</button></section>

<div data-tab="main">
<section id="alarm" hidden><h2>Machine locked</h2>
<div class="kv">After a STOP or alarm the controller refuses moves until it is unlocked. Check nothing is jammed first.</div>
<button id="unlockmain">Unlock machine</button></section>

<section><h2>Pen</h2>
<div class="row big"><button id="penup">Pen up</button><button id="pendown">Pen down</button></div>
<div class="kv">Now <b id="penz"></b> · up <b class="upz"></b> · down <b class="downz"></b>. Fine-tune heights on Advanced.</div></section>

<section><h2>Zero</h2>
<div class="row big"><button id="gozero">Go to zero</button><button id="zero" class="primary">Set zero here</button></div>
<div class="kv">Put the raised pen at the paper's lower-left corner, then set zero. The jog pad is on Advanced.</div></section>

<section><h2>Plot</h2>
<div class="kv">File: <b id="file">none</b></div>
<div class="layers" id="layers"></div>
<div class="kv" id="layerinfo"></div>
<div id="partbox" hidden><div class="kv">This plot is split into parts (same pen, same zero):</div>
<div id="parts"></div><div class="kv" id="partinfo"></div></div>
<img id="prev" alt="" hidden>
<div class="kv" id="notes"></div>
<button id="plot" class="primary" style="width:100%;margin-top:10px;min-height:64px;font-size:19px">Plot</button></section>
</div>

<div data-tab="level" hidden>
<section><h2>Height map</h2>
<div class="kv" id="zmapinfo"></div>
<div class="row steps" id="lvmodes"><button data-m="draw">Draw</button><button data-m="check">Check</button><button data-m="view">View</button></div>
<div class="kv" id="lvzero" hidden>Set zero at your marked origin first (Plot tab): the map is in zero's coordinates, so always zero at the same spot.</div></section>

<section data-lv="draw"><h2>Draw a new map</h2>
<div class="lvset">
<label>Columns<input id="lvcols" class="num" type="number" min="2" max="12" value="5" inputmode="numeric"></label>
<label>Rows<input id="lvrows" class="num" type="number" min="2" max="12" value="4" inputmode="numeric"></label>
<label>Ticks each side<input id="lvticks" class="num" type="number" min="2" max="10" value="5" inputmode="numeric"></label>
<label>Width (mm)<input id="lvw" class="num" type="number" min="20" inputmode="decimal"></label>
<label>Height (mm)<input id="lvh" class="num" type="number" min="20" inputmode="decimal"></label>
<label>Tick step (Z)<input id="lvstep" class="num" type="number" min="0.01" max="1" step="0.01" value="0.1" inputmode="decimal"></label></div>
<button id="ladder" class="primary" style="width:100%">Draw leveling ladders</button>
<div class="kv">Load a dry-erase pen. At each grid point this draws a row of ticks, each pressing a little harder than the one before (lightest on the left). The long tick is your saved DOWN height. Saving the readings replaces the current map.</div></section>

<section data-lv="check"><h2>Check the map</h2>
<div id="checkbox">
<div class="lvset">
<label>Ticks each side<input id="lvcticks" class="num" type="number" min="2" max="10" value="5" inputmode="numeric"></label>
<label>Tick step (Z)<input id="lvcstep" class="num" type="number" min="0.01" max="1" step="0.01" value="0.05" inputmode="decimal"></label></div>
<button id="checklevel" class="primary" style="width:100%">Draw check ladders</button>
<div class="kv">Draws a ladder at each of the map's points, with the long tick at the map's height there. If the map is right, every ladder reads 0. Any other reading is the error left at that point, and it is added to the map when you save. Repeat until they all read about the same.</div></div>
<div class="kv" id="nocheck">There is no height map to check yet. Draw one first.</div></section>

<section id="readbox" hidden><h2 id="readtitle">Readings</h2>
<div class="kv" id="readhelp">For each point, count from the long tick to the <b>first tick with a solid line</b>: right is +, left is −, the long tick itself is 0. The grid is laid out as you see the board (Y+ at the top).</div>
<div id="readgrid"></div>
<button id="savelevel" class="primary" style="width:100%">Save height map</button></section>

<section data-lv="view"><h2>Current map</h2>
<div id="mapview"></div>
<div class="kv" id="mapnote"></div>
<button id="clearlevel" style="width:100%;margin-top:10px">Clear height map</button></section>
</div>

<div data-tab="adv" hidden>
<section><h2>Saved settings</h2>
<div class="kv" id="saveinfo"></div>
<button class="reload" style="width:100%">Reload saved settings</button>
<div class="kv">Reads the pen heights, height map, settle time and other settings back from the file. The port and test mode stay as they are.</div></section>

<section><h2>Split long plots</h2>
<div class="row" style="align-items:center"><label for="maxpaths" style="flex:2">Most paths per part (0 = never split)</label>
<input id="maxpaths" class="num" type="number" min="0" step="500" inputmode="numeric" style="flex:1">
<button id="savemaxpaths" style="flex:0 0 90px">Save</button></div>
<div class="kv">After optimizing, a plot with more paths than this is cut into equal parts, each one region of the sheet. Plot them one after another without re-zeroing. 2,000–5,000 is a good range.</div></section>

<section><h2>Unlock</h2>
<button id="unlock" style="width:100%">Unlock machine (after a stop or alarm)</button></section>

<section><h2>Pen height</h2>
<div class="znow" id="penz2"></div>
<div class="kv" style="text-align:center">Up value <b class="upz"></b> · Down value <b class="downz"></b></div>
<div class="row steps" id="zsteps"><button data-z="0.05">0.05</button><button data-z="0.1">0.1</button><button data-z="0.25">0.25</button><button data-z="0.5" class="on">0.5</button><button data-z="1">1</button></div>
<div class="row big" style="margin-top:10px"><button id="zdn">− Lower</button><button id="zup">+ Raise</button></div>
<div class="row" style="margin-top:10px"><button id="saveup">Save this as UP</button><button id="savedown">Save this as DOWN</button></div>
<div class="kv">Nudge until the pen just touches (or clears) the paper, then save. Higher Z = higher pen.</div>
<div class="row" style="align-items:center;margin-top:12px"><label for="settle" style="flex:2">Pen settle time (s)</label>
<input id="settle" type="number" min="0" max="5" step="0.1" inputmode="decimal" style="flex:1;min-height:48px;font:inherit;text-align:center;border-radius:11px;border:1px solid var(--line);padding:0 8px;background:var(--card);color:var(--ink)">
<button id="savesettle" style="flex:0 0 90px">Save</button></div>
<button id="testline" style="width:100%;margin-top:10px">Draw 10 mm test line</button>
<div class="kv">Pause after each pen move, so the pen has landed before it moves. If marks come out as dots, raise it. The test line goes 10 mm along +X from where the pen is.</div></section>
<section><h2>Jog</h2>
<div class="row steps" id="steps"><button data-s="1">1 mm</button><button data-s="5">5 mm</button><button data-s="10" class="on">10 mm</button><button data-s="50">50 mm</button></div>
<div class="pad">
<span></span><button data-j="0,1">▲ Y+</button><span></span>
<button data-j="-1,0">◀ X−</button><span></span><button data-j="1,0">X+ ▶</button>
<span></span><button data-j="0,-1">▼ Y−</button><span></span></div>
<div class="kv">Pen must be up to move.</div></section>

<section><h2>Start delay</h2>
<div class="row" style="align-items:center"><label for="delay" style="flex:2">Wait before plotting (seconds)</label><input id="delay" type="number" min="0" max="600" step="1" inputmode="numeric" style="flex:1;min-height:48px;font:inherit;border-radius:11px;border:1px solid var(--line);padding:0 12px;background:var(--card);color:var(--ink)"></div>
<div class="kv">Applies to outline, registration marks and plotting. STOP cancels the countdown.</div></section>

<section><h2>Rotation</h2>
<div id="rotbox" hidden>
<div class="kv">Rotate (clockwise)</div>
<div class="row steps" id="rots"><button data-r="0">0°</button><button data-r="90">90°</button><button data-r="180">180°</button><button data-r="270">270°</button></div>
<div class="kv" id="rotinfo"></div></div>
<div class="kv" id="norot">Load an SVG file to rotate it.</div></section>

<section><h2>Outline (where the paper goes)</h2>
<div id="outlinebox" hidden>
<div class="row steps" id="outlinesel"></div>
<div class="kv" id="outlineinfo"></div>
<button id="outline" style="width:100%">Draw outline</button>
<div class="kv">Load a dry-erase pen, draw this on the whiteboard, then place the paper inside it.</div></div>
<div class="kv" id="nooutline">Load an SVG file to draw its outline.</div></section>

<section><h2>Registration marks</h2>
<div class="kv">Paper <b id="paper"></b> <span id="papersrc"></span></div>
<div class="row" style="align-items:center"><label for="tickmm" style="flex:2">Tick size (mm)</label>
<button id="tickdn" style="flex:0 0 56px">−</button>
<input id="tickmm" type="number" min="0.5" max="50" step="0.5" inputmode="decimal" style="flex:1;min-height:48px;font:inherit;text-align:center;border-radius:11px;border:1px solid var(--line);padding:0 8px;background:var(--card);color:var(--ink)">
<button id="tickup" style="flex:0 0 56px">+</button></div>
<button id="reg" style="width:100%;margin-top:10px">Draw registration marks</button></section>
</div>

<button id="stop">STOP</button>
<script>
const T=new URLSearchParams(location.search).get('token');
let step=10,zstep=0.5,S={},lvMode=null,mapSig='',delaySet=false,maxSet=false,partSig='',lvSet=false,lvSig='',tickSet=false,settleSet=false,outlineSel='page',outlineSig='',layerSig='',previewKey='',zq=Promise.resolve();
const $=id=>document.getElementById(id);
const setText=(sel,t)=>document.querySelectorAll(sel).forEach(e=>e.textContent=t);
function showTab(t){if(t!=='adv'&&t!=='level')t='main';localStorage.setItem('plotterTab',t);
  for(const d of document.querySelectorAll('[data-tab]'))d.hidden=d.dataset.tab!==t;
  for(const b of document.querySelectorAll('nav.tabs button'))b.classList.toggle('on',b.dataset.t===t)}
for(const b of document.querySelectorAll('nav.tabs button'))b.onclick=()=>{showTab(b.dataset.t);scrollTo(0,0)};
showTab(localStorage.getItem('plotterTab'));
async function api(path,body){
  const r=await fetch(path,{method:body===undefined?'GET':'POST',headers:{'X-Token':T,'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body)});
  const j=await r.json(); if(!r.ok){$('msg').textContent=j.error||'Error';throw new Error(j.error)} return j}
function render(s){S=s;
  $('differs').hidden=!(s.saved_differs&&s.saved_differs.length);
  $('differstext').textContent=s.saved_differs&&s.saved_differs.length?s.save_file+' has a different '+s.saved_differs.join(', ')+' than the settings in use. Reload it, or the next save will overwrite it.':'';
  $('saveinfo').textContent=s.save_file?'File: '+s.save_file:'No settings file: start serve_remote(..., save_path="machine.json") to keep settings.';
  $('mode').textContent=s.test_mode?'TEST MODE':'LIVE';$('mode').className='badge '+(s.test_mode?'test':'live');
  $('msg').textContent=(s.busy?'⏳ '+s.busy+' — ':'')+s.message;
  const [d,t]=s.progress;$('bar').firstElementChild.style.width=(s.busy&&t?100*d/t:0)+'%';
  $('pos').textContent=s.pos?s.pos[0].toFixed(1)+', '+s.pos[1].toFixed(1)+' mm (estimate)':'not set';
  $('alarm').hidden=!s.needs_unlock;
  $('penz').textContent='Z'+s.pen_z;$('penz2').textContent='Z'+s.pen_z;setText('.upz','Z'+s.pen_up_z);setText('.downz','Z'+s.pen_down_z);
  $('penup').classList.toggle('on',s.pen_z===s.pen_up_z);$('pendown').classList.toggle('on',s.pen_z===s.down_here);
  $('paper').textContent=s.paper_size;$('papersrc').textContent=s.batch?'(batch sheet; ticks go on every card)':s.paper_source==='file'?'(from the loaded file)':'(from profile; file has no page size)';if(!tickSet){$('tickmm').value=s.tick_mm;tickSet=true}
  if(!settleSet){$('settle').value=s.pen_settle_s;settleSet=true}
  $('file').textContent=s.file||'none';$('prev').hidden=!s.has_preview;
  $('rotbox').hidden=!s.has_preview;$('norot').hidden=!!s.has_preview;
  for(const b of document.querySelectorAll('#rots button'))b.classList.toggle('on',+b.dataset.r===s.rotation);
  $('rotinfo').textContent=s.rotation?'Drawing and registration marks are turned '+s.rotation+'° to match the paper.':'';
  const np=(s.parts||[]).length,part=np>1?'&part='+s.part:'';
  const pk=s.has_preview?s.file+'|'+s.layer+'|'+s.rotation+'|'+np+part:'';
  if(pk&&pk!==previewKey){previewKey=pk;$('prev').src='/api/preview.png?token='+T+'&layer='+encodeURIComponent(s.layer)+'&rot='+s.rotation+part+'&k='+Date.now()}
  for(const b of document.querySelectorAll('button:not(#stop):not(nav.tabs button):not(#lvmodes button)'))b.disabled=!!s.busy;
  const fmt=m=>m?m[0].toFixed(1)+' × '+m[1].toFixed(1)+' mm ('+(m[0]/25.4).toFixed(1)+' × '+(m[1]/25.4).toFixed(1)+' in)':'unknown';
  $('outlinebox').hidden=!s.has_preview;$('nooutline').hidden=!!s.has_preview;
  const OPTS=s.batch?[['cards','Each card'],['card_art','Card artwork'],['page','Sheet edge']]:[['page','Paper edge'],['art','Artwork box']];
  if(JSON.stringify(OPTS)!==outlineSig){outlineSig=JSON.stringify(OPTS);outlineSel=OPTS[0][0];const box=$('outlinesel');box.innerHTML='';
    OPTS.forEach(o=>{const b=document.createElement('button');b.dataset.o=o[0];b.textContent=o[1];b.onclick=()=>{outlineSel=o[0];render(S)};box.appendChild(b)})}
  for(const b of document.querySelectorAll('#outlinesel button'))b.classList.toggle('on',b.dataset.o===outlineSel);
  $('outlineinfo').textContent=outlineSel==='cards'?s.batch.cards+' cards: the edge of each card\'s paper':outlineSel==='card_art'?s.batch.cards+' cards: the box around each card\'s artwork':outlineSel==='page'?(s.batch?'Sheet: ':'Paper: ')+fmt(s.paper_mm):'Artwork: '+fmt(s.art_mm);
  if(!delaySet){$('delay').value=s.start_delay_s;delaySet=true}
  renderLayers(s);renderLevel(s);renderParts(s);
  if(!maxSet){$('maxpaths').value=s.max_paths_per_part||0;maxSet=true}
  const notes=[];if(s.rotation)notes.push('Rotated '+s.rotation+'° (set on Advanced).');
  const dl=+$('delay').value||0;if(dl>0)notes.push('Starts after a '+dl+' s delay (set on Advanced).');
  $('notes').textContent=notes.join(' ');
  $('plot').disabled=!!s.busy||!s.file||!!s.parts_pending}
const mins=m=>m>=90?(m/60).toFixed(1)+' h':Math.max(1,Math.round(m))+' min';
function renderParts(s){
  const P=s.parts||[];$('partbox').hidden=P.length<2;
  const sig=JSON.stringify(P.map(p=>p.done));
  if(sig+P.length!==partSig){partSig=sig+P.length;const box=$('parts');box.innerHTML='';
    P.forEach((p,i)=>{const b=document.createElement('button');b.dataset.i=i;b.textContent=(i+1)+(p.done?' ✓':'');
      b.classList.toggle('done',p.done);b.onclick=()=>act('/api/part',{part:i});box.appendChild(b)})}
  for(const b of $('parts').children){b.classList.toggle('on',+b.dataset.i===s.part);b.disabled=!!s.busy}
  const cur=P[s.part];
  $('partinfo').textContent=cur?'Part '+(s.part+1)+' of '+P.length+': '+cur.paths.toLocaleString()+' paths, about '+mins(cur.minutes)+'. All parts: about '+mins(s.plot_minutes)+'.':'';
  if(P.length>1)$('plot').textContent+=' · part '+(s.part+1)+' of '+P.length;
  else if(s.plot_minutes!=null&&s.file)$('plot').textContent+=' · about '+mins(s.plot_minutes);
  if(s.parts_pending)$('plot').textContent+=' · preparing…'}
function renderLevel(s){
  if(!lvSet){$('lvw').value=s.level_area_mm[0];$('lvh').value=s.level_area_mm[1];lvSet=true}
  const m=s.z_map,chk=!!(s.level&&s.level.check);
  if(!lvMode)lvMode=s.level?(chk?'check':'draw'):(m?'view':'draw');
  for(const b of document.querySelectorAll('#lvmodes button'))b.classList.toggle('on',b.dataset.m===lvMode);
  for(const d of document.querySelectorAll('[data-lv]'))d.hidden=d.dataset.lv!==lvMode;
  $('zmapinfo').innerHTML='';const b=document.createElement('b');
  b.textContent=m?'On: '+m.cols+' × '+m.rows+' points over '+m.width_mm.toFixed(0)+' × '+m.height_mm.toFixed(0)+' mm, offsets '+(m.min>=0?'+':'')+m.min.toFixed(2)+' to '+(m.max>=0?'+':'')+m.max.toFixed(2)+' Z':'Off: one down height everywhere.';
  $('zmapinfo').append('Height map: ',b);
  if(m&&s.pen_z===s.down_here&&s.pos)$('zmapinfo').append(' Pen down here is Z'+s.down_here+'.');
  $('lvzero').hidden=!!s.pos||lvMode==='view';
  $('checkbox').hidden=!m;$('nocheck').hidden=!!m;$('clearlevel').hidden=!m;
  $('readbox').hidden=!s.level||lvMode!==(chk?'check':'draw');
  $('readtitle').textContent=chk?'Check readings':'Readings';
  $('savelevel').textContent=chk?'Add readings to the height map':'Save height map';
  $('readhelp').firstChild.textContent=chk?'Checking the map. For each point, count from the long tick to the ':'For each point, count from the long tick to the ';
  const sig=JSON.stringify(s.level);
  if(s.level&&sig!==lvSig){lvSig=sig;const g=$('readgrid'),L=s.level;g.innerHTML='';
    g.style.gridTemplateColumns='auto repeat('+L.xs.length+',1fr)';
    for(let j=L.ys.length-1;j>=0;j--){const lab=document.createElement('span');lab.textContent='Y'+L.ys[j].toFixed(0);g.appendChild(lab);
      L.xs.forEach((x,i)=>{const inp=document.createElement('input');inp.className='num';inp.type='number';inp.step='1';
        inp.dataset.r=j;inp.dataset.c=i;inp.placeholder='?';inp.title='X'+x.toFixed(0)+' Y'+L.ys[j].toFixed(0);g.appendChild(inp)})}
    g.appendChild(document.createElement('span'));
    L.xs.forEach(x=>{const lab=document.createElement('span');lab.textContent='X'+x.toFixed(0);g.appendChild(lab)})}
  renderMap(s)}
function renderMap(s){
  const G=s.z_map_grid,press=s.pen_down_z>=s.pen_up_z?1:-1,box=$('mapview');
  const sig=JSON.stringify([G,press,s.pen_down_z]);if(sig===mapSig)return;mapSig=sig;box.innerHTML='';
  if(!G){box.style.gridTemplateColumns='';$('mapnote').textContent='No height map yet: the pen uses one DOWN height everywhere. Use Draw to make one.';return}
  const big=Math.max(1e-9,...G.offsets.flat().map(Math.abs));
  box.style.gridTemplateColumns='auto repeat('+G.xs.length+',1fr)';
  for(let j=G.ys.length-1;j>=0;j--){const lab=document.createElement('span');lab.textContent='Y'+G.ys[j].toFixed(0);box.appendChild(lab);
    G.xs.forEach((x,i)=>{const v=G.offsets[j][i],c=document.createElement('div');c.className='mc';
      c.textContent=(v>0?'+':v<0?'−':'')+Math.abs(v).toFixed(2);c.title='X'+x.toFixed(0)+' Y'+G.ys[j].toFixed(0)+': Z'+(s.pen_down_z+v).toFixed(2);
      const a=v?0.12+0.5*Math.abs(v)/big:0;if(a)c.style.background=v*press>0?'rgba(230,120,20,'+a+')':'rgba(40,120,230,'+a+')';
      box.appendChild(c)})}
  box.appendChild(document.createElement('span'));
  G.xs.forEach(x=>{const lab=document.createElement('span');lab.textContent='X'+x.toFixed(0);box.appendChild(lab)});
  $('mapnote').textContent='Z added to your DOWN height (Z'+s.pen_down_z+') at each point, laid out as you see the board (Y+ at the top). Orange: the pen goes deeper there (the surface is lower). Blue: it stays higher (the surface is higher). Between points the height is blended.'}
function renderLayers(s){
  const L=s.layers||[],done=new Set((s.layers_done||[]).map(String)),box=$('layers');
  const items=L.length>1?[{id:'all',name:'All layers',pen:'one pen',paths:L.reduce((a,l)=>a+l.paths,0)}].concat(L):L;
  const sig=JSON.stringify([items,[...done]]);
  if(sig!==layerSig){layerSig=sig;box.innerHTML='';
    items.forEach((l,i)=>{const b=document.createElement('button');b.dataset.id=l.id;
      const sw=document.createElement('span');sw.className='sw';sw.style.background=l.id==='all'?'linear-gradient(135deg,#e33,#fc3,#3c6,#36f)':(l.hex||'transparent');
      const nm=document.createElement('span');nm.className='nm';nm.textContent=(l.id==='all'?'':(L.indexOf(l)+1)+' · ')+l.name;
      const sm=document.createElement('small');sm.textContent=l.pen+' · '+l.paths+' paths';nm.appendChild(sm);
      const ck=document.createElement('span');ck.className='ck';ck.textContent=done.has(String(l.id))&&l.id!=='all'?'✓ done':'';
      b.append(sw,nm,ck);b.onclick=()=>act('/api/layer',{layer:l.id==='all'?'all':l.id});box.appendChild(b)})}
  for(const b of box.children){b.classList.toggle('on',b.dataset.id===String(s.layer));b.disabled=!!s.busy}
  const cur=L.find(l=>String(l.id)===String(s.layer));
  $('layerinfo').textContent=cur?'Load the '+cur.pen+' pen before plotting this layer.':(L.length>1?'Every layer is drawn with the one pen that is loaded.':'');
  $('plot').textContent=cur?'Plot layer: '+cur.name:(L.length>1?'Plot all layers':'Plot')}
const act=(path,body)=>api(path,body).then(render).catch(()=>{});
const clampZ=z=>{const [lo,hi]=S.z_range||[0,9];return Math.min(hi,Math.max(lo,Math.round(z*100)/100))};
const nudge=d=>{zq=zq.then(()=>act('/api/pen',{z:clampZ(S.pen_z+d*zstep)}))};
$('zup').onclick=()=>nudge(1);$('zdn').onclick=()=>nudge(-1);
for(const b of document.querySelectorAll('#zsteps button'))b.onclick=()=>{zstep=+b.dataset.z;for(const o of document.querySelectorAll('#zsteps button'))o.classList.toggle('on',o===b)};
$('penup').onclick=()=>act('/api/pen',{z:S.pen_up_z});
$('pendown').onclick=()=>act('/api/pen',{z:S.down_here});
$('saveup').onclick=()=>act('/api/save_height',{which:'up'});
$('savedown').onclick=()=>act('/api/save_height',{which:'down'});
$('savesettle').onclick=()=>act('/api/settle',{seconds:+$('settle').value||0});
$('testline').onclick=()=>confirm('Lower the pen and draw a 10 mm line along +X from here?')&&act('/api/test_line',{mm:10});
$('outline').onclick=()=>confirm('Load the pen for the outline (a dry-erase pen?), then draw the '+({cards:'edge of each card',card_art:'box around each card\'s artwork',page:S.batch?'sheet edge':'paper edge',art:'artwork box'}[outlineSel])+'?')&&act('/api/outline',{which:outlineSel,delay:+$('delay').value||0});
const unlock=()=>confirm('Clear the alarm lock ($X)? Check that nothing is jammed and the machine is clear first.')&&act('/api/unlock',{});
$('unlock').onclick=unlock;$('unlockmain').onclick=unlock;
$('gozero').onclick=()=>act('/api/goto_zero',{});
$('zero').onclick=()=>confirm('Set the current pen position as zero (X0 Y0)?')&&act('/api/zero',{});
$('reg').onclick=()=>confirm('Draw registration marks at the page corners? Check the pen is loaded and the paper is placed.')&&act('/api/registration',{delay:+$('delay').value||0,tick_mm:+$('tickmm').value||2});
for(const b of document.querySelectorAll('#rots button'))b.onclick=()=>act('/api/rotate',{degrees:+b.dataset.r});
$('plot').onclick=()=>{const cur=(S.layers||[]).find(l=>String(l.id)===String(S.layer));
  let what=cur?'layer "'+cur.name+'" with the '+cur.pen+' pen':(S.layers&&S.layers.length>1?'ALL layers with whatever pen is loaded':S.file);
  if((S.parts||[]).length>1)what+=', part '+(S.part+1)+' of '+S.parts.length;
  if(confirm('Plot '+what+' now? The machine will move.'))act('/api/plot',{delay:+$('delay').value||0})};
const tickStep=d=>{$('tickmm').value=Math.min(50,Math.max(0.5,(+$('tickmm').value||2)+d))};
$('tickdn').onclick=()=>tickStep(-0.5);$('tickup').onclick=()=>tickStep(0.5);
$('delay').oninput=()=>render(S);
$('stop').onclick=()=>act('/api/stop',{});
$('ladder').onclick=()=>confirm('Draw leveling ladders over '+$('lvw').value+' × '+$('lvh').value+' mm from zero? Load a dry-erase pen first.')&&act('/api/level_ladder',{cols:+$('lvcols').value,rows:+$('lvrows').value,width_mm:+$('lvw').value,height_mm:+$('lvh').value,ticks:+$('lvticks').value,step:+$('lvstep').value,delay:+$('delay').value||0});
$('checklevel').onclick=()=>confirm('Draw check ladders on the height map\'s '+S.z_map.cols+' × '+S.z_map.rows+' points? Load a dry-erase pen first.')&&act('/api/level_ladder',{check:true,ticks:+$('lvcticks').value,step:+$('lvcstep').value,delay:+$('delay').value||0});
for(const b of document.querySelectorAll('#lvmodes button'))b.onclick=()=>{lvMode=b.dataset.m;renderLevel(S)};
$('savelevel').onclick=()=>{const L=S.level,R=L.ys.map(()=>L.xs.map(()=>null));let missing=0;
  for(const inp of document.querySelectorAll('#readgrid input')){if(inp.value===''){missing++;continue}R[+inp.dataset.r][+inp.dataset.c]=+inp.value}
  if(missing){$('msg').textContent='Enter a count for every point ('+missing+' empty).';return}
  api('/api/level_save',{readings:R}).then(s=>{lvMode='view';render(s);scrollTo(0,0)}).catch(()=>{})};
for(const b of document.querySelectorAll('button.reload'))b.onclick=()=>act('/api/reload_saved',{});
$('savemaxpaths').onclick=()=>act('/api/max_paths',{n:+$('maxpaths').value||0});
$('clearlevel').onclick=()=>confirm('Clear the height map and use one down height everywhere?')&&act('/api/level_clear',{});
for(const b of document.querySelectorAll('[data-j]'))b.onclick=()=>{const [x,y]=b.dataset.j.split(',').map(Number);act('/api/jog',{dx:x*step,dy:y*step})};
for(const b of document.querySelectorAll('#steps button'))b.onclick=()=>{step=+b.dataset.s;for(const o of document.querySelectorAll('#steps button'))o.classList.toggle('on',o===b)};
const poll=()=>api('/api/state').then(render).catch(()=>{});poll();setInterval(poll,1000);
</script></body></html>
"""
