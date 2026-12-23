"""Tkinter desktop window for CMS50 Manager."""

from __future__ import annotations

import os
import queue
import threading
import tkinter as tk
import traceback
from datetime import timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Callable, Optional

from . import analysis, service
from .protocol import OximeterError, find_ports
from .store import Library, Session

SPO2_COLOR = "#2563eb"
PULSE_COLOR = "#dc2626"
BAND = {SPO2_COLOR: "#bfdbfe", PULSE_COLOR: "#fecaca"}
GRID = "#e5e7eb"
AXIS = "#6b7280"
LOW_COLOR = "#ea580c"      # SpO2 below 90%
DIP_FILL = "#fef08a"       # shaded desaturation dip
DIP_SEL_FILL = "#fde047"
DIP_EDGE = "#b45309"
RISE_FILL = "#fde68a"      # pulse window of a dip followed by a pulse rise
EPISODE_COLOR = "#7c3aed"  # multi-dip episode bar and its reference level
SEL_FILL = "#93c5fd"       # drag-to-zoom selection
SEL_EDGE = "#1d4ed8"


class Chart(tk.Canvas):
    """SpO2 and pulse over time, min/max-binned to the pixel width.

    Desaturation dips (analysis.find_dips) are shaded on the SpO2 panel; dips
    followed by a pulse rise are also shaded on the pulse panel, with a marker
    at the pulse peak. Left-drag selects a time range to zoom into, the mouse
    wheel zooms around the pointer, right-drag (or Shift+left-drag) pans,
    double-click shows the whole night, and clicking a shaded dip selects it.
    """

    PAD_L, PAD_R, PAD_T, PAD_B, GAP = 48, 16, 14, 26, 18
    MIN_VIEW_S = 60

    def __init__(self, master, on_change: Optional[Callable[[], None]] = None, **kw):
        super().__init__(master, background="white", highlightthickness=0, **kw)
        self.session: Optional[Session] = None
        self.dips: list[analysis.Dip] = []
        self.episodes: list[analysis.Episode] = []   # multi-dip episodes only
        self.ep_selected: Optional[int] = None
        self.selected: Optional[int] = None
        self.v0, self.v1 = 0, 1
        self.on_change = on_change
        self._drag: Optional[tuple[int, int, int, bool]] = None
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<Motion>", self._hover)
        self.bind("<Leave>", lambda e: self.delete("hover"))
        self.bind("<MouseWheel>", self._wheel)
        # left-drag selects a time range to zoom into; right-drag or
        # Shift+left-drag pans; a plain click selects the dip under the pointer
        self.bind("<ButtonPress-1>", lambda e: self._press(e, "pan" if e.state & 0x1 else "zoom"))
        self.bind("<B1-Motion>", self._move)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<ButtonPress-3>", lambda e: self._press(e, "pan"))
        self.bind("<B3-Motion>", self._move)
        self.bind("<ButtonRelease-3>", self._release)
        self.bind("<Double-Button-1>", lambda e: self.whole_night())

    # ----- public -----
    def show(self, s: Optional[Session]) -> None:
        self.session = s
        self.dips = analysis.session_dips(s) if s and s.samples else []
        if s and s.samples:
            o2 = [o if (o and p) else 0 for o, p in s.samples]
            self.episodes = [e for e in analysis.find_episodes(o2, self.dips) if e.dips > 1]
        else:
            self.episodes = []
        self.ep_selected: Optional[int] = None
        self.selected = None
        self.v0, self.v1 = 0, max(1, len(s.samples)) if s else 1
        self._changed()

    def whole_night(self) -> None:
        if self.session:
            self.v0, self.v1 = 0, max(1, len(self.session.samples))
            self._changed()

    def select_dip(self, k: Optional[int], zoom: bool = True) -> None:
        if k is None or not (0 <= k < len(self.dips)):
            return
        self.selected = k
        self.ep_selected = None
        if zoom:
            d = self.dips[k]
            span = max(600, d.length_s + 240)       # at least 10 minutes of context
            mid = (d.start + d.end + analysis.PULSE_POST_S) // 2
            self._set_view(mid - span // 2, mid + span // 2)
        self._changed()

    def step_episode(self, direction: int) -> None:
        if not self.episodes:
            return
        if self.ep_selected is None:
            mid = (self.v0 + self.v1) / 2
            order = [k for k, e in enumerate(self.episodes)
                     if (e.start > mid if direction > 0 else e.start < mid)]
            k = (order[0] if direction > 0 else order[-1]) if order else (
                0 if direction > 0 else len(self.episodes) - 1)
        else:
            k = (self.ep_selected + direction) % len(self.episodes)
        self.ep_selected = k
        self.selected = None
        e = self.episodes[k]
        self._set_view(e.start - 180, e.end + 180)
        self._changed()

    def step_dip(self, direction: int) -> None:
        if not self.dips:
            return
        if self.selected is None:
            # first dip after (or last before) the centre of the current view
            mid = (self.v0 + self.v1) / 2
            order = [k for k, d in enumerate(self.dips) if (d.start > mid if direction > 0 else d.start < mid)]
            k = (order[0] if direction > 0 else order[-1]) if order else (0 if direction > 0 else len(self.dips) - 1)
        else:
            k = (self.selected + direction) % len(self.dips)
        self.select_dip(k)

    # ----- geometry -----
    def _panels(self):
        w, h = self.winfo_width(), self.winfo_height()
        ph = (h - self.PAD_T - self.PAD_B - self.GAP) / 2
        x0, x1 = self.PAD_L, w - self.PAD_R
        top = (x0, self.PAD_T, x1, self.PAD_T + ph)
        bot = (x0, self.PAD_T + ph + self.GAP, x1, self.PAD_T + 2 * ph + self.GAP)
        return top, bot

    def _x(self, i: float) -> float:
        top, _ = self._panels()
        return top[0] + (i - self.v0) / (self.v1 - self.v0) * (top[2] - top[0])

    def _index_at(self, x: float) -> float:
        top, _ = self._panels()
        return self.v0 + (x - top[0]) / max(1, top[2] - top[0]) * (self.v1 - self.v0)

    def _y(self, box, lo, hi, v):
        return box[3] - (v - lo) / (hi - lo) * (box[3] - box[1])

    def _set_view(self, a: float, b: float) -> None:
        n = len(self.session.samples)
        span = min(n, max(self.MIN_VIEW_S, b - a))
        a = min(max(0, a), n - span)
        self.v0, self.v1 = int(a), int(a + span)

    def _changed(self) -> None:
        self.redraw()
        if self.on_change:
            self.on_change()

    # ----- drawing -----
    def redraw(self) -> None:
        self.delete("all")
        s = self.session
        if not s or not s.samples:
            self.create_text(self.winfo_width() / 2, self.winfo_height() / 2,
                             text="Select a session in the library to view it",
                             fill=AXIS, font=("Segoe UI", 11))
            return
        top, bot = self._panels()
        o2 = [o for o, p in s.samples if o and p]
        pr = [p for o, p in s.samples if o and p]
        o_lo = min(85, (min(o2) if o2 else 85) - 2)
        p_lo = max(0, (min(pr) if pr else 50) - 10)
        p_hi = (max(pr) if pr else 100) + 10
        self._ranges = [(top, o_lo, 100, 0), (bot, p_lo, p_hi, 1)]
        self._shade_dips(top, bot)
        self._panel(top, o_lo, 100, 0, SPO2_COLOR, "SpO₂ %")
        self._episodes(top, o_lo, 100)
        self._panel(bot, p_lo, p_hi, 1, PULSE_COLOR, "Pulse bpm")
        self._pulse_markers(bot, p_lo, p_hi)
        self._time_axis(bot)

    def _span_x(self, a: int, b: int, box) -> Optional[tuple[float, float]]:
        if b <= self.v0 or a >= self.v1:
            return None
        xa, xb = max(box[0], self._x(a)), min(box[2], self._x(b))
        if xb - xa < 3:                      # keep short dips visible when zoomed out
            c = (xa + xb) / 2
            xa, xb = max(box[0], c - 1.5), min(box[2], c + 1.5)
        return xa, xb

    def _shade_dips(self, top, bot) -> None:
        for k, d in enumerate(self.dips):
            sel = k == self.selected
            xs = self._span_x(d.start, d.end, top)
            if xs:
                self.create_rectangle(xs[0], top[1], xs[1], top[3], width=1 if sel else 0,
                                      fill=DIP_SEL_FILL if sel else DIP_FILL,
                                      outline=DIP_EDGE, tags=("dip", f"dip{k}"))
            if d.with_pulse_rise:
                xs = self._span_x(d.start, d.end + analysis.PULSE_POST_S, bot)
                if xs:
                    self.create_rectangle(xs[0], bot[1], xs[1], bot[3], width=0,
                                          fill=RISE_FILL, tags=("dip", f"dip{k}"))

    def _episodes(self, box, lo, hi) -> None:
        """Bar along the top of the SpO2 panel for each multi-dip episode, and a
        dashed line at the level the episode is measured from."""
        for k, e in enumerate(self.episodes):
            xs = self._span_x(e.start, e.end, box)
            if not xs:
                continue
            sel = k == self.ep_selected
            self.create_rectangle(xs[0], box[1] + 1, xs[1], box[1] + (8 if sel else 6),
                                  fill=EPISODE_COLOR, outline="")
            y = self._y(box, lo, hi, e.reference)
            self.create_line(xs[0], y, xs[1], y, fill=EPISODE_COLOR, dash=(6, 3), width=1.5)
            if xs[1] - xs[0] > 60:
                self.create_text(xs[0] + 3, box[1] + 10, anchor="nw", fill=EPISODE_COLOR,
                                 font=("Segoe UI", 8, "bold"),
                                 text=f"episode −{e.depth:.0f} from {e.reference:.0f}%")

    def _pulse_markers(self, box, lo, hi) -> None:
        for d in self.dips:
            if d.with_pulse_rise and d.pulse_peak_at is not None and self.v0 <= d.pulse_peak_at < self.v1:
                x, y = self._x(d.pulse_peak_at + 0.5), self._y(box, lo, hi, d.pulse_peak)
                self.create_polygon(x, y - 9, x - 5, y - 17, x + 5, y - 17, fill=DIP_EDGE, outline="")

    def _panel(self, box, lo, hi, idx, color, label):
        x0, y0, x1, y1 = box
        step = 5 if hi - lo <= 40 else 10 if hi - lo <= 100 else 20
        v = (int(lo) // step + 1) * step
        while v <= hi:
            y = self._y(box, lo, hi, v)
            self.create_line(x0, y, x1, y, fill=GRID)
            self.create_text(x0 - 6, y, text=str(v), anchor="e", fill=AXIS, font=("Segoe UI", 8))
            v += step
        if idx == 0:
            for th, col in ((90, "#f59e0b"), (80, "#b91c1c")):
                if lo < th:
                    y = self._y(box, lo, hi, th)
                    self.create_line(x0, y, x1, y, fill=col, dash=(4, 3))
        self.create_rectangle(x0, y0, x1, y1, outline=GRID)
        self.create_text(x0 + 6, y0 + 4, text=label, anchor="nw", fill=color,
                         font=("Segoe UI", 9, "bold"))

        samples = self.session.samples
        view = self.v1 - self.v0
        width = max(1, int(x1 - x0))
        prev = None
        if view <= width:            # zoomed in: one point per second
            for i in range(self.v0, self.v1):
                o, p = samples[i]
                if not (o and p):
                    prev = None
                    continue
                v = samples[i][idx]
                x, y = self._x(i + 0.5), self._y(box, lo, hi, v)
                c = LOW_COLOR if idx == 0 and v < 90 else color
                if prev:
                    self.create_line(prev[0], prev[1], x, y, fill=c, width=1.5)
                if view <= width / 4:
                    self.create_oval(x - 1.5, y - 1.5, x + 1.5, y + 1.5, fill=c, outline="")
                prev = (x, y)
            return
        for px in range(width):
            a = self.v0 + px * view // width
            b = max(a + 1, self.v0 + (px + 1) * view // width)
            vals = [smp[idx] for smp in samples[a:b] if smp[0] and smp[1]]
            if not vals:
                prev = None
                continue
            x = x0 + px
            lo_v, hi_v = min(vals), max(vals)
            ylo, yhi = self._y(box, lo, hi, lo_v), self._y(box, lo, hi, hi_v)
            mean = sum(vals) / len(vals)
            ymid = self._y(box, lo, hi, mean)
            low = idx == 0 and lo_v < 90
            if yhi != ylo or low:
                self.create_line(x, ylo + (1 if low else 0), x, yhi,
                                 fill=LOW_COLOR if low else BAND[color], width=1)
            if prev:
                self.create_line(prev[0], prev[1], x, ymid, width=1.5,
                                 fill=LOW_COLOR if idx == 0 and mean < 90 else color)
            prev = (x, ymid)

    def _time_axis(self, box):
        x0, _, x1, y1 = box
        s = self.session
        view = self.v1 - self.v0
        target = max(2, int((x1 - x0) / 90))
        for step in (10, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200):
            if view / step <= target:
                break
        fmt = "%H:%M:%S" if step < 60 else "%H:%M"
        start_sec = s.start.hour * 3600 + s.start.minute * 60 + s.start.second
        t = self.v0 + (step - (start_sec + self.v0) % step) % step   # round clock times
        while t <= self.v1:
            x = self._x(t)
            self.create_line(x, y1, x, y1 + 4, fill=AXIS)
            self.create_text(x, y1 + 6, anchor="n", fill=AXIS, font=("Segoe UI", 8),
                             text=(s.start + timedelta(seconds=t)).strftime(fmt))
            t += step

    # ----- interaction -----
    def _dip_at(self, i: float) -> Optional[int]:
        # generous hit area when zoomed out, so a 10-s dip can still be clicked
        slack = 3 / max(1e-9, (self.winfo_width() - self.PAD_L - self.PAD_R)) * (self.v1 - self.v0)
        for k, d in enumerate(self.dips):
            if d.start - slack <= i < d.end + slack:
                return k
        return None

    def _wheel(self, e):
        if not self.session or not self.session.samples:
            return
        top, _ = self._panels()
        if not (top[0] <= e.x <= top[2]):
            return
        factor = 0.8 if e.delta > 0 else 1.25
        at = self._index_at(e.x)
        a = at - (at - self.v0) * factor
        b = at + (self.v1 - at) * factor
        self._set_view(a, b)
        self._changed()
        self._hover(e)

    def _press(self, e, mode: str) -> None:
        # (start x, view at press, mode, moved yet)
        self._drag = (e.x, self.v0, self.v1, mode, False)

    def _move(self, e):
        if not self._drag or not self.session or not self.session.samples:
            return
        x, a, b, mode, moved = self._drag
        if abs(e.x - x) < 4 and not moved:
            return
        self._drag = (x, a, b, mode, True)
        top, bot = self._panels()
        if mode == "pan":
            shift = (x - e.x) / max(1, top[2] - top[0]) * (b - a)
            self._set_view(a + shift, b + shift)
            self.redraw()
            self._hover(e)
            return
        # zoom: draw the selected range across both panels
        self.delete("sel")
        x0, x1 = sorted((min(max(x, top[0]), top[2]), min(max(e.x, top[0]), top[2])))
        self.create_rectangle(x0, top[1], x1, bot[3], fill=SEL_FILL, stipple="gray25",
                              outline=SEL_EDGE, tags="sel")
        i0, i1 = self._index_at(x0), self._index_at(x1)
        t0 = (self.session.start + timedelta(seconds=int(i0))).strftime("%H:%M:%S")
        t1 = (self.session.start + timedelta(seconds=int(i1))).strftime("%H:%M:%S")
        self.create_text((x0 + x1) / 2, bot[3] - 4, anchor="s", tags="sel", fill=SEL_EDGE,
                         font=("Segoe UI", 8, "bold"),
                         text=f"{t0} – {t1} ({analysis.fmt_duration(int(i1 - i0))})")

    def _release(self, e):
        drag, self._drag = self._drag, None
        self.delete("sel")
        if not self.session or not self.session.samples:
            return
        if drag and drag[4]:
            x, _, _, mode, _ = drag
            if mode == "zoom":
                top, _ = self._panels()
                x0, x1 = sorted((min(max(x, top[0]), top[2]), min(max(e.x, top[0]), top[2])))
                if x1 - x0 >= 4:
                    self._set_view(self._index_at(x0), self._index_at(x1))
                    self.selected = self.ep_selected = None
                    self._changed()
            elif self.on_change:
                self.on_change()
            return
        k = self._dip_at(self._index_at(e.x))
        if k is not None:
            self.select_dip(k, zoom=False)

    def _hover(self, e):
        self.delete("hover")
        s = self.session
        if not s or not s.samples or not hasattr(self, "_ranges"):
            return
        top, bot = self._panels()
        if not (top[0] <= e.x <= top[2]):
            return
        fi = self._index_at(e.x)
        i = min(len(s.samples) - 1, max(0, int(fi)))
        o, p = s.samples[i]
        self.create_line(e.x, top[1], e.x, bot[3], fill=AXIS, dash=(2, 2), tags="hover")
        t = (s.start + timedelta(seconds=i)).strftime("%H:%M:%S")
        lines = [f"{t}   SpO₂ {o}%   pulse {p}" if o and p else f"{t}   no reading"]
        k = self._dip_at(fi)
        if k is not None:
            lines.append(dip_text(self.dips[k], k, len(self.dips), s))
        for j, ep in enumerate(self.episodes):
            if ep.start <= fi < ep.end:
                lines.append(episode_text(ep, j, len(self.episodes), s))
        anchor = "ne" if e.x > top[2] - 320 else "nw"
        tid = self.create_text(e.x + (-6 if anchor == "ne" else 6), top[1] + 18, text="\n".join(lines),
                               anchor=anchor, font=("Segoe UI", 9), tags="hover")
        bb = self.bbox(tid)
        if bb:
            bg = self.create_rectangle(bb[0] - 3, bb[1] - 2, bb[2] + 3, bb[3] + 2,
                                       fill="white", outline=GRID, tags="hover")
            self.tag_lower(bg, tid)


def episode_text(e: "analysis.Episode", k: int, n: int, s: Session) -> str:
    t = (s.start + timedelta(seconds=e.start)).strftime("%H:%M:%S")
    return (f"Episode {k + 1} of {n} at {t}: {analysis.fmt_duration(e.length_s)}, {e.dips} dips, "
            f"{e.reference:.0f}% → {e.nadir}% (−{e.depth:.0f}), "
            f"{analysis.fmt_duration(e.below_90_s)} below 90%")


def dip_text(d: "analysis.Dip", k: int, n: int, s: Session) -> str:
    t = (s.start + timedelta(seconds=d.start)).strftime("%H:%M:%S")
    txt = (f"Dip {k + 1} of {n} at {t}: {d.length_s} s, "
           f"{d.baseline:.0f}% → {d.nadir}% (−{d.depth:.0f})")
    if d.pulse_rise is None:
        txt += ", pulse response unknown"
    else:
        txt += f", pulse {d.pulse_before:.0f} → {d.pulse_peak} ({d.pulse_rise:+.0f})"
        if d.with_pulse_rise:
            txt += " ▲"
    return txt


class App:
    def __init__(self, root: tk.Tk, library_path: Optional[Path]) -> None:
        self.root = root
        self.lib = Library(library_path)
        self.info: Optional[service.DeviceInfo] = None
        self.busy = False
        self.events: "queue.Queue[Callable[[], None]]" = queue.Queue()
        self.sessions: dict[str, Session] = {}

        root.title("CMS50 Manager")
        root.geometry("1180x760")
        root.minsize(900, 560)
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Treeview", rowheight=22)

        self._build_toolbar()
        panes = ttk.PanedWindow(root, orient="vertical")
        panes.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        upper = ttk.PanedWindow(panes, orient="horizontal")
        panes.add(upper, weight=1)
        self._build_device_panel(upper)
        self._build_library_panel(upper)
        lower = ttk.Frame(panes)
        panes.add(lower, weight=2)
        self.stats_var = tk.StringVar()
        ttk.Label(lower, textvariable=self.stats_var, font=("Segoe UI", 9)).pack(anchor="w", pady=(4, 2))
        nav = ttk.Frame(lower)
        nav.pack(fill="x", pady=(0, 2))
        ttk.Button(nav, text="◀ Previous dip", command=lambda: self.chart.step_dip(-1)).pack(side="left")
        ttk.Button(nav, text="Next dip ▶", command=lambda: self.chart.step_dip(1)).pack(side="left", padx=(4, 0))
        ttk.Button(nav, text="Next episode ▶", command=lambda: self.chart.step_episode(1)).pack(side="left", padx=(4, 0))
        ttk.Button(nav, text="Whole night", command=lambda: self.chart.whole_night()).pack(side="left", padx=(4, 8))
        self.dip_var = tk.StringVar()
        ttk.Label(nav, textvariable=self.dip_var, font=("Segoe UI", 9)).pack(side="left")
        ttk.Label(nav, text="drag to zoom to a range · scroll to zoom · right-drag to pan · double-click for whole night",
                  foreground=AXIS, font=("Segoe UI", 8)).pack(side="right")
        self.chart = Chart(lower, on_change=self._on_chart_change, height=300)
        self.chart.pack(fill="both", expand=True)

        self.refresh_ports()
        self.refresh_library()
        root.after(100, self._pump)
        root.protocol("WM_DELETE_WINDOW", self._close)

    # ---------- layout ----------
    def _build_toolbar(self):
        bar = ttk.Frame(self.root, padding=(8, 8, 8, 6))
        bar.pack(fill="x")
        ttk.Label(bar, text="Port").pack(side="left")
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(bar, textvariable=self.port_var, width=34, state="readonly")
        self.port_box.pack(side="left", padx=(4, 2))
        ttk.Button(bar, text="↻", width=3, command=self.refresh_ports).pack(side="left")
        self.btn_read = ttk.Button(bar, text="Read oximeter", command=self.read_device)
        self.btn_read.pack(side="left", padx=(10, 2))
        self.btn_new = ttk.Button(bar, text="Download new", command=self.download_new)
        self.btn_new.pack(side="left", padx=2)
        self.btn_clock = ttk.Button(bar, text="Set oximeter clock", command=self.sync_clock)
        self.btn_clock.pack(side="left", padx=2)
        self.progress = ttk.Progressbar(bar, length=160, mode="determinate")
        self.progress.pack(side="right")
        self.status_var = tk.StringVar(value="Switch the oximeter on (screen lit), then click Read oximeter.")
        ttk.Label(bar, textvariable=self.status_var).pack(side="right", padx=8)

    def _tree(self, parent, cols, widths, anchors=None):
        frame = ttk.Frame(parent)
        tv = ttk.Treeview(frame, columns=cols, show="headings", selectmode="extended")
        for c, w in zip(cols, widths):
            tv.heading(c, text=c)
            tv.column(c, width=w, anchor=(anchors or {}).get(c, "center"), stretch=c == cols[0])
        sb = ttk.Scrollbar(frame, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=sb.set)
        tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        return frame, tv

    def _build_device_panel(self, parent):
        box = ttk.LabelFrame(parent, text="On the oximeter", padding=6)
        parent.add(box, weight=2)
        self.dev_label = ttk.Label(box, text="Not connected", foreground=AXIS)
        self.dev_label.pack(anchor="w", pady=(0, 4))
        frame, self.dev_tree = self._tree(box, ("Started", "#", "Length", "Status"),
                                          (150, 30, 70, 90), {"Started": "w"})
        frame.pack(fill="both", expand=True)
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(6, 0))
        self.btn_sel = ttk.Button(row, text="Download selected", command=self.download_selected)
        self.btn_sel.pack(side="left")

    def _build_library_panel(self, parent):
        box = ttk.LabelFrame(parent, text="Library", padding=6)
        parent.add(box, weight=5)
        self.lib_label = ttk.Label(box, text=str(self.lib.path), foreground=AXIS)
        self.lib_label.pack(anchor="w", pady=(0, 4))
        cols = ("Session", "Length", "Avg SpO₂", "Min SpO₂", "<90%", "Avg pulse", "ODI₃")
        frame, self.lib_tree = self._tree(box, cols, (230, 70, 70, 70, 60, 70, 55), {"Session": "w"})
        frame.pack(fill="both", expand=True)
        self.lib_tree.bind("<<TreeviewSelect>>", lambda e: self._on_select())
        self.lib_tree.bind("<Double-1>", lambda e: self.rename())
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(6, 0))
        for text, cmd in (("Export CSV…", lambda: self.export("csv")),
                          ("Export JSON…", lambda: self.export("json")),
                          ("Summary CSV…", self.export_summary),
                          ("Rename…", self.rename), ("Notes…", self.edit_notes),
                          ("Delete", self.delete)):
            ttk.Button(row, text=text, command=cmd).pack(side="left", padx=(0, 4))
        ttk.Button(row, text="Open data folder",
                   command=lambda: os.startfile(self.lib.path.parent)).pack(side="right")

    # ---------- background work ----------
    def _pump(self):
        try:
            while True:
                self.events.get_nowait()()
        except queue.Empty:
            pass
        self.root.after(80, self._pump)

    def _run(self, label: str, work: Callable, done: Callable) -> None:
        if self.busy:
            return
        self.busy = True
        self._set_buttons("disabled")
        self.status_var.set(label)

        def worker():
            try:
                result = work()
                self.events.put(lambda: self._finish(done, result, None))
            except Exception as e:  # noqa: BLE001 - surfaced to the user
                traceback.print_exc()
                self.events.put(lambda e=e: self._finish(done, None, e))

        threading.Thread(target=worker, daemon=True).start()

    def _finish(self, done, result, err):
        self.busy = False
        self._set_buttons("normal")
        self.progress["value"] = 0
        if err:
            msg = str(err) if isinstance(err, OximeterError) else f"{type(err).__name__}: {err}"
            self.status_var.set("Failed: " + msg)
            messagebox.showerror("CMS50 Manager", msg)
            return
        done(result)

    def _set_buttons(self, state):
        for b in (self.btn_read, self.btn_new, self.btn_clock, self.btn_sel):
            b["state"] = state

    def _progress_cb(self, total_sessions: int):
        done = [0]
        seen = []

        def cb(i, n, tot):
            if i not in seen:
                seen.append(i)
            k = len(seen)
            pct = 100 * ((k - 1) + (min(n / tot, 1) if tot else 0)) / total_sessions
            self.events.put(lambda: (self.progress.configure(value=pct),
                                     self.status_var.set(f"Downloading session #{i + 1}: "
                                                         f"{analysis.fmt_duration(n)} received")))
        return cb

    # ---------- device ----------
    def refresh_ports(self):
        ports = find_ports()
        self._ports = [p[0] for p in ports]
        self.port_box["values"] = [f"{d} — {desc}" for d, desc, _ in ports] or ["(no serial ports)"]
        if ports:
            self.port_box.current(0)
        else:
            self.port_box.set("(no serial ports)")

    def _port(self) -> Optional[str]:
        i = self.port_box.current()
        return self._ports[i] if 0 <= i < len(self._ports) else None

    def read_device(self, then: Optional[Callable] = None):
        port = self._port()
        def done(info):
            self.refresh_library()  # pick up downloads made from the CLI
            self._show_device(info, then)
        self._run("Talking to the oximeter…", lambda: service.read_device(port), done)

    def _show_device(self, info: service.DeviceInfo, then=None):
        self.info = info
        name = " ".join(x for x in (info.vendor, info.model) if x)
        text = f"{name}   ID {info.device_id or '?'}   on {info.port}"
        if not info.tested:
            text += "   \u26a0 untested model"
        self.dev_label.configure(text=text, foreground="black" if info.tested else "#b45309")
        self.dev_tree.delete(*self.dev_tree.get_children())
        new = 0
        for s in info.sessions:
            st = service.status(info, s, self.lib)
            new += st == "new"
            start = s.start.strftime("%Y-%m-%d %H:%M") if s.start else "unknown"
            self.dev_tree.insert("", "end", iid=str(s.index), values=(
                start, s.index + 1, analysis.fmt_duration(s.duration_s),
                "\u26a0 failed recording" if st == "failed recording" else st))
        self.status_var.set(f"{len(info.sessions)} session(s) on the oximeter, {new} new.")
        if not info.tested and not getattr(self, "_warned_untested", False):
            self._warned_untested = True
            messagebox.showwarning("CMS50 Manager", info.untested_warning)
        if then:
            then()

    def download_new(self):
        def go():
            idx = [s.index for s in self.info.sessions
                   if service.status(self.info, s, self.lib) == "new"]
            if idx:
                self._download(idx)
            else:
                self.status_var.set("Nothing new on the oximeter.")
        self.read_device(then=go)   # always re-read: the recording may have been replaced

    def download_selected(self):
        sel = [int(i) for i in self.dev_tree.selection()]
        if not sel:
            messagebox.showinfo("CMS50 Manager", "Select one or more sessions in the oximeter list first.")
            return
        self._download(sel)

    def _download(self, idx: list[int]):
        info = self.info
        cb = self._progress_cb(len(idx))
        self._run(f"Downloading {len(idx)} session(s)…",
                  lambda: service.download(info, idx, self.lib, cb),
                  self._downloaded)

    def _downloaded(self, results):
        created = [r for r in results if r.created]
        failed = [r for r in results if r.failed]
        ok = [r for r in results if not r.failed]
        self.refresh_library(select=ok[-1].library_id if ok else None)
        self._show_device(self.info)
        msg = f"Downloaded {len(results)} session(s); {len(created)} new in library."
        if failed:
            msg += f" {len(failed)} failed recording(s) not imported."
        self.status_var.set(msg)
        if failed:
            messagebox.showwarning("CMS50 Manager", "\n\n".join(
                f"Oximeter session #{r.index + 1}: {r.message}" for r in failed))

    def sync_clock(self):
        if not messagebox.askyesno("Set oximeter clock",
                                   "Set the oximeter's date and time to this computer's clock?\n\n"
                                   "Session start times come from the oximeter clock."):
            return
        port = self._port()
        self._run("Setting clock…", lambda: service.sync_clock(port),
                  lambda t: self.status_var.set(f"Sent {t:%Y-%m-%d %H:%M:%S}. Check the oximeter's clock."))

    # ---------- library ----------
    def refresh_library(self, select: Optional[int] = None):
        self.lib_tree.delete(*self.lib_tree.get_children())
        self.sessions = {}
        for s in self.lib.list():
            st = analysis.compute(s)
            iid = str(s.id)
            self.sessions[iid] = s
            label = s.start.strftime("%a %d %b %Y  %H:%M") + (f"  — {s.name}" if s.name else "")
            self.lib_tree.insert("", "end", iid=iid, values=(
                label, analysis.fmt_duration(st.duration_s),
                st.spo2_mean if st.spo2_mean is not None else "–",
                st.spo2_min if st.spo2_min is not None else "–",
                analysis.fmt_duration(st.below_90_s) if st.below_90_s else "0",
                st.pulse_mean if st.pulse_mean is not None else "–",
                st.odi3 if st.odi3 is not None else "–"))
        if select is None and self.sessions:
            select = int(next(iter(self.sessions)))  # newest first
        if select is not None and str(select) in self.sessions:
            self.lib_tree.selection_set(str(select))
            self.lib_tree.see(str(select))
        else:
            self._on_select()

    def _selected(self) -> list[Session]:
        return [self.sessions[i] for i in self.lib_tree.selection() if i in self.sessions]

    def _on_select(self):
        sel = self._selected()
        s = sel[0] if sel else None
        self.chart.show(s)
        if not s:
            self.stats_var.set("")
            return
        st = analysis.compute(s)
        fd = analysis.fmt_duration
        parts = [f"{s.start:%A %d %B %Y, %H:%M:%S} → {s.end:%H:%M:%S}",
                 f"recorded {fd(st.duration_s)}, valid {fd(st.valid_s)}"]
        if st.spo2_mean is not None:
            parts.append(f"SpO₂ {st.spo2_min}–{st.spo2_max}% (avg {st.spo2_mean})")
            parts.append(f"<90%: {fd(st.below_90_s)} (longest {fd(st.longest_below_90_s)})")
            if st.below_80_s:
                parts.append(f"<80%: {fd(st.below_80_s)} (longest {fd(st.longest_below_80_s)})")
            parts.append(f"pulse {st.pulse_min}–{st.pulse_max} (avg {st.pulse_mean})")
            odi = lambda v: "–" if v is None else v
            parts.append(f"ODI3 {odi(st.odi3)}/h, ODI4 {odi(st.odi4)}/h")
            if st.multi_dip_episodes:
                parts.append(f"{st.multi_dip_episodes} multi-dip episode(s), deepest −{st.deepest_episode:.0f}, "
                             f"longest {fd(st.longest_episode_s)}")
        if s.notes:
            parts.append("notes: " + s.notes.replace("\n", " "))
        self.stats_var.set("   •   ".join(parts))

    def _on_chart_change(self):
        c = self.chart
        if not c.session:
            self.dip_var.set("")
        elif c.selected is not None:
            self.dip_var.set(dip_text(c.dips[c.selected], c.selected, len(c.dips), c.session))
        elif c.ep_selected is not None:
            self.dip_var.set(episode_text(c.episodes[c.ep_selected], c.ep_selected,
                                          len(c.episodes), c.session))
        elif c.dips:
            n_rise = sum(1 for d in c.dips if d.with_pulse_rise)
            ep = f"; {len(c.episodes)} multi-dip episode{'s' if len(c.episodes) != 1 else ''} (purple)" if c.episodes else ""
            self.dip_var.set(f"{len(c.dips)} dips of ≥3 points (shaded); {n_rise} followed by a pulse rise "
                             f"of ≥{analysis.PULSE_RISE_BPM} bpm (▲){ep}")
        else:
            self.dip_var.set("No dips of ≥3 points in this session")

    def export(self, fmt: str):
        sel = self._selected()
        if not sel:
            messagebox.showinfo("CMS50 Manager", "Select one or more sessions in the library first.")
            return
        fn = analysis.export_csv if fmt == "csv" else analysis.export_json
        if len(sel) == 1:
            path = filedialog.asksaveasfilename(
                defaultextension=f".{fmt}", initialfile=analysis.default_filename(sel[0], fmt),
                filetypes=[(fmt.upper(), f"*.{fmt}")])
            if path:
                fn(sel[0], Path(path))
                self.status_var.set(f"Exported to {path}")
            return
        folder = filedialog.askdirectory(title="Export sessions to folder")
        if folder:
            for s in sel:
                fn(s, Path(folder) / analysis.default_filename(s, fmt))
            self.status_var.set(f"Exported {len(sel)} sessions to {folder}")

    def export_summary(self):
        sessions = self._selected() or list(self.sessions.values())
        path = filedialog.asksaveasfilename(defaultextension=".csv", initialfile="sessions_summary.csv",
                                            filetypes=[("CSV", "*.csv")])
        if path:
            analysis.export_summary_csv(sessions, Path(path))
            self.status_var.set(f"Summary of {len(sessions)} session(s) written to {path}")

    def rename(self):
        sel = self._selected()
        if len(sel) != 1:
            return
        s = sel[0]
        name = simpledialog.askstring("Rename session", "Name:", initialvalue=s.name, parent=self.root)
        if name is not None:
            self.lib.update(s.id, name=name.strip())
            self.refresh_library(select=s.id)

    def edit_notes(self):
        sel = self._selected()
        if len(sel) != 1:
            return
        s = sel[0]
        win = tk.Toplevel(self.root)
        win.title(f"Notes — {s.title}")
        win.transient(self.root)
        txt = tk.Text(win, width=60, height=12, wrap="word", font=("Segoe UI", 10))
        txt.insert("1.0", s.notes)
        txt.pack(fill="both", expand=True, padx=8, pady=8)

        def save():
            self.lib.update(s.id, notes=txt.get("1.0", "end").strip())
            win.destroy()
            self.refresh_library(select=s.id)
        ttk.Button(win, text="Save", command=save).pack(side="right", padx=8, pady=(0, 8))
        txt.focus_set()

    def delete(self):
        sel = self._selected()
        if not sel:
            return
        if not messagebox.askyesno("Delete", f"Delete {len(sel)} session(s) from the library?\n"
                                             "(This does not touch the oximeter.)"):
            return
        for s in sel:
            self.lib.delete(s.id)
        self.refresh_library()
        if self.info:
            self._show_device(self.info)

    def _close(self):
        self.lib.close()
        self.root.destroy()


def run(library_path: Optional[Path] = None) -> int:
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001 - not on Windows / older Windows
        pass
    root = tk.Tk()
    App(root, library_path)
    root.mainloop()
    return 0
