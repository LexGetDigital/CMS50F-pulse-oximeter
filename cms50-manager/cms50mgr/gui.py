"""Tkinter desktop window for CMS50 Manager."""

from __future__ import annotations

import os
import queue
import sqlite3
import subprocess
import sys
import threading
import tkinter as tk
import traceback
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, scrolledtext, simpledialog, ttk
from typing import Callable, Optional

from . import analysis, copilot, positions, service
from .copilot_panel import CopilotPanel
from .protocol import OximeterError, find_ports
from .report import report_text
from .store import Library, PositionLink, Session

SPO2_COLOR = "#2563eb"
PULSE_COLOR = "#dc2626"
BAND = {SPO2_COLOR: "#bfdbfe", PULSE_COLOR: "#fecaca"}
GRID = "#e5e7eb"
AXIS = "#6b7280"
LOW_COLOR = "#ea580c"      # SpO2 below 90%
DIP3_FILL = "#fefce0"      # dip of 3 points
DIP4_FILL = "#fde68a"      # dip of 4 points or more
DIP_EDGE = "#b45309"
GAP_FILL = "#e5e7eb"       # no reading
SEL_FILL = "#93c5fd"       # drag-to-zoom selection
SEL_EDGE = "#1d4ed8"
MARK_COLOR = "#7c3aed"     # the second marked by jump_to
SMALL = ("Segoe UI", 8)
# Fixed color per posture, checked for color-blind separation. Labels and the
# summary table carry the same information, so color is never the only cue.
POSTURE_COLORS = {"BACK": "#6a4ce2", "LEFT": "#ee7fac", "RIGHT": "#008a17",
                  "STOMACH": "#f2a600", "UPRIGHT": "#6aabf1", "UNKNOWN": "#9ca3af"}
POSTURE_INK = {"BACK": "white", "RIGHT": "white"}      # label on the color; black elsewhere
NO_POSITION = "no position data"
WARN_INK = "#92400e"       # clock warnings
WARN_FILL = "#fef3c7"


def _open_folder(path: Path) -> None:
    if hasattr(os, "startfile"):
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


class Chart(tk.Canvas):
    """SpO2 and pulse over time, min/max-binned to the pixel width.

    Draws exactly the dips it is given (analysis.find_dips), from leaving the
    baseline to recovery. Left-drag selects a time range to zoom into, the
    mouse wheel zooms around the pointer, right-drag (or Shift+left-drag)
    pans, double-click shows the whole night, and a click selects a dip.
    """

    PAD_L, PAD_R, PAD_T, PAD_B, GAP = 56, 16, 20, 26, 20
    MIN_VIEW_S = 60
    JUMP_RADIUS_S = 300
    STRIP_H, STRIP_GAP = 16, 6       # sleep-position strip under the pulse panel

    def __init__(self, master, on_change: Optional[Callable[[], None]] = None, **kw):
        super().__init__(master, background="white", highlightthickness=0, **kw)
        self.session: Optional[Session] = None
        self.dips: list[analysis.Dip] = []
        self.o2: list[int] = []       # per second, 0 = no reading
        self.pulse: list[int] = []
        self.postures: list[Optional[str]] = []      # per second; empty = no strip
        self.posture_runs: list[tuple[int, int, str]] = []
        self.selected: Optional[int] = None
        self.marked: Optional[int] = None            # second marked by jump_to
        self.v0, self.v1 = 0, 1
        self.on_change = on_change
        self._drag: Optional[tuple[int, int, int, str, bool]] = None
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<Motion>", self._hover)
        self.bind("<Leave>", lambda e: self.delete("hover"))
        self.bind("<MouseWheel>", self._wheel)
        self.bind("<Button-4>", self._wheel)
        self.bind("<Button-5>", self._wheel)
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
    def show(self, s: Optional[Session], dips: list[analysis.Dip]) -> None:
        self.session = s
        self.dips = dips
        self.o2, self.pulse = analysis.valid_series(s) if s else ([], [])
        self.postures, self.posture_runs = [], []
        self.selected = self.marked = None
        self.v0, self.v1 = 0, max(1, len(self.o2))
        self._changed()

    def show_postures(self, postures: list[Optional[str]]) -> None:
        """Set the position strip (positions.align), keeping the zoom."""
        self.postures = postures
        self.posture_runs = []
        for i, p in enumerate(postures):
            if p is None:
                continue
            if self.posture_runs and self.posture_runs[-1][1:] == (i, p):
                self.posture_runs[-1] = (self.posture_runs[-1][0], i + 1, p)
            else:
                self.posture_runs.append((i, i + 1, p))
        self.redraw()

    def whole_night(self) -> None:
        if self.session:
            self.v0, self.v1 = 0, max(1, len(self.o2))
            self._changed()

    def select_dip(self, k: Optional[int], zoom: bool = True) -> None:
        if k is None or not (0 <= k < len(self.dips)):
            return
        self.selected, self.marked = k, None
        if zoom:
            d = self.dips[k]
            span = max(600, d.length_s + 240)       # at least 10 minutes of context
            mid = (d.start + d.end) // 2
            self._set_view(mid - span // 2, mid + span // 2)
        self._changed()

    def jump_to(self, second: int, radius: int = JUMP_RADIUS_S) -> None:
        """Center the view on a second, mark it, and select the dip it lies in.
        Near the start or end the view keeps its width, so it's off center."""
        if not 0 <= second < len(self.o2):
            return
        self.marked = second
        self.selected = next((k for k, d in enumerate(self.dips) if d.start <= second < d.end), None)
        self._set_view(second - radius, second + radius)
        self._changed()

    def step_dip(self, direction: int) -> None:
        """Select the next (1) or previous (-1) dip, starting from the edge of
        the current view if none is selected, and wrapping at the ends."""
        if not self.dips:
            return
        if self.selected is not None:
            k = self.selected + direction
        elif direction > 0:
            k = next((k for k, d in enumerate(self.dips) if d.end > self.v0), 0)
        else:
            k = sum(1 for d in self.dips if d.start < self.v1) - 1
        self.select_dip(k % len(self.dips))

    # ----- geometry -----
    def _panels(self):
        w, h = self.winfo_width(), self.winfo_height()
        strip = self.STRIP_H + self.STRIP_GAP if self.postures else 0
        ph = (h - self.PAD_T - self.PAD_B - self.GAP - strip) / 2
        x0, x1 = self.PAD_L, w - self.PAD_R
        top = (x0, self.PAD_T, x1, self.PAD_T + ph)
        bot = (x0, self.PAD_T + ph + self.GAP, x1, self.PAD_T + 2 * ph + self.GAP)
        return top, bot

    def _strip(self):
        """The position strip, or the bottom edge of the pulse panel without one."""
        x0, _, x1, y1 = self._panels()[1]
        if not self.postures:
            return x0, y1, x1, y1
        return x0, y1 + self.STRIP_GAP, x1, y1 + self.STRIP_GAP + self.STRIP_H

    def _x(self, i: float) -> float:
        top, _ = self._panels()
        return top[0] + (i - self.v0) / (self.v1 - self.v0) * (top[2] - top[0])

    def _index_at(self, x: float) -> float:
        top, _ = self._panels()
        return self.v0 + (x - top[0]) / max(1, top[2] - top[0]) * (self.v1 - self.v0)

    def _y(self, box, lo, hi, v):
        return box[3] - (v - lo) / (hi - lo) * (box[3] - box[1])

    def _set_view(self, a: float, b: float) -> None:
        n = len(self.o2)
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
        if not self.o2:
            self.create_text(self.winfo_width() / 2, self.winfo_height() / 2,
                             text="Select a session in the library to view it",
                             fill=AXIS, font=("Segoe UI", 11))
            return
        top, bot = self._panels()
        o2, pr = [v for v in self.o2 if v], [v for v in self.pulse if v]
        # The same SpO2 scale every night, unless a night goes lower.
        o_lo = min(78, min(o2, default=80) - 2)
        p_lo, p_hi = max(0, min(pr, default=50) - 10), max(pr, default=100) + 10
        self._shade(top, bot)
        self._mark_line(top)
        self._panel(top, o_lo, 100, self.o2, SPO2_COLOR, "SpO₂ %")
        self._panel(bot, p_lo, p_hi, self.pulse, PULSE_COLOR, "Pulse bpm")
        self._dip_details(top, o_lo, 100)
        self._pulse_markers(bot, p_lo, p_hi)
        self._posture_strip()
        self._mark_label(top)
        self._time_axis(self._strip())
        self._legend(top)

    def _span_x(self, a: int, b: int, box) -> Optional[tuple[float, float]]:
        if b <= self.v0 or a >= self.v1:
            return None
        xa, xb = max(box[0], self._x(a)), min(box[2], self._x(b))
        if xb - xa < 3:                      # keep short spans visible when zoomed out
            c = (xa + xb) / 2
            xa, xb = max(box[0], c - 1.5), min(box[2], c + 1.5)
        return xa, xb

    def _shade(self, top, bot) -> None:
        for a, b in analysis.gaps(self.o2):
            xs = self._span_x(a, b, top)
            if xs:
                self.create_rectangle(xs[0], top[1], xs[1], bot[3], width=0, fill=GAP_FILL)
        for k, d in enumerate(self.dips):
            xs = self._span_x(d.start, d.end, top)
            if xs:
                self.create_rectangle(xs[0], top[1], xs[1], top[3], outline=DIP_EDGE,
                                      width=1 if k == self.selected else 0,
                                      fill=DIP4_FILL if d.depth >= 4 else DIP3_FILL)

    def _posture_strip(self) -> None:
        if not self.postures:
            return
        x0, y0, x1, y1 = self._strip()
        self.create_text(x0 - 6, (y0 + y1) / 2, text="Position", anchor="e", fill=AXIS, font=SMALL)
        for a, b, p in self.posture_runs:
            if b <= self.v0 or a >= self.v1:
                continue
            xa, xb = max(x0, self._x(a)), min(x1, self._x(b))
            self.create_rectangle(xa, y0, max(xb, xa + 1), y1, width=0,
                                  fill=POSTURE_COLORS[p], tags="posture")
            if xb - xa >= 60:
                self.create_text((xa + xb) / 2, (y0 + y1) / 2, text=p, font=SMALL,
                                 fill=POSTURE_INK.get(p, "black"), tags="posture")
        self.create_rectangle(x0, y0, x1, y1, outline=GRID)

    def _mark_x(self) -> Optional[float]:
        if self.marked is None or not self.v0 <= self.marked < self.v1:
            return None
        return self._x(self.marked + 0.5)

    def _mark_line(self, box) -> None:
        """A line through both panels at the marked second, behind the readings."""
        x = self._mark_x()
        if x is not None:
            self.create_line(x, box[1], x, self._strip()[1], fill=MARK_COLOR, width=2, tags="mark")

    def _mark_label(self, box) -> None:
        x = self._mark_x()
        if x is None:
            return
        right = x > (box[0] + box[2]) / 2
        t = self.create_text(x + (-7 if right else 7), box[3] - 4, anchor="se" if right else "sw", fill="white",
                             text=(self.session.start + timedelta(seconds=self.marked)).strftime("%H:%M:%S"),
                             font=("Segoe UI", 8, "bold"), tags="mark")
        bb = self.bbox(t)
        self.tag_lower(self.create_rectangle(bb[0] - 4, bb[1] - 1, bb[2] + 4, bb[3] + 1, width=0,
                                             fill=MARK_COLOR, tags="mark"), t)

    def _dip_details(self, box, lo, hi) -> None:
        """Baseline and lowest reading of each dip that is wide enough."""
        for d in self.dips:
            xs = self._span_x(d.start, d.end, box)
            if not xs or xs[1] - xs[0] < 24:
                continue
            y = self._y(box, lo, hi, d.baseline)
            self.create_line(xs[0], y, xs[1], y, fill=DIP_EDGE, dash=(4, 3))
            if self.v0 <= d.nadir_at < self.v1:
                self.create_text(self._x(d.nadir_at + 0.5), self._y(box, lo, hi, d.nadir) + 3,
                                 anchor="n", text=f"{d.nadir}%", fill=DIP_EDGE, font=SMALL)

    def _pulse_markers(self, box, lo, hi) -> None:
        for d in self.dips:
            if d.with_pulse_rise and self.v0 <= d.pulse_peak_at < self.v1:
                x, y = self._x(d.pulse_peak_at + 0.5), self._y(box, lo, hi, d.pulse_peak)
                self.create_polygon(x, y - 2, x - 4, y - 9, x + 4, y - 9, fill=DIP_EDGE, outline="")

    def _legend(self, box) -> None:
        x = box[2]
        for color, label in ((GAP_FILL, "no reading"), (LOW_COLOR, "below 90%"),
                             (DIP4_FILL, "dip of 4+ points"), (DIP3_FILL, "dip of 3 points")):
            t = self.create_text(x, 10, anchor="e", text=label, fill=AXIS, font=SMALL)
            x = self.bbox(t)[0] - 4
            self.create_rectangle(x - 10, 5, x, 15, fill=color, outline=GRID)
            x -= 22
        self.create_text(x, 10, anchor="e", text="▼ pulse rise after a dip", fill=DIP_EDGE, font=SMALL)

    def _panel(self, box, lo, hi, values, color, label):
        x0, y0, x1, y1 = box
        spo2 = values is self.o2
        step = 5 if hi - lo <= 40 else 10 if hi - lo <= 100 else 20
        for v in range((int(lo) // step + 1) * step, int(hi) + 1, step):
            y = self._y(box, lo, hi, v)
            self.create_line(x0, y, x1, y, fill=GRID)
            self.create_text(x0 - 6, y, text=str(v), anchor="e", fill=AXIS, font=SMALL)
        if spo2:
            for th, col in ((90, "#f59e0b"), (80, "#b91c1c")):
                y = self._y(box, lo, hi, th)
                self.create_line(x0, y, x1, y, fill=col, dash=(4, 3))
        self.create_rectangle(x0, y0, x1, y1, outline=GRID)
        self.create_text(x0, 10 if spo2 else y0 + 4, text=label, anchor="w" if spo2 else "nw",
                         fill=color, font=("Segoe UI", 9, "bold"))

        view = self.v1 - self.v0
        width = max(1, int(x1 - x0))
        prev = None                  # (x, y, value) of the previous point
        if view <= width:            # zoomed in: one point per second
            for i in range(self.v0, self.v1):
                v = values[i]
                if not v:
                    prev = None
                    continue
                x, y = self._x(i + 0.5), self._y(box, lo, hi, v)
                if prev:
                    low = spo2 and min(v, prev[2]) < 90
                    self.create_line(prev[0], prev[1], x, y, width=1.5, fill=LOW_COLOR if low else color)
                if view <= width / 4:
                    self.create_oval(x - 1.5, y - 1.5, x + 1.5, y + 1.5, outline="",
                                     fill=LOW_COLOR if spo2 and v < 90 else color)
                prev = (x, y, v)
            return
        lows = []
        for px in range(width):
            a = self.v0 + px * view // width
            b = max(a + 1, self.v0 + (px + 1) * view // width)
            vals = [v for v in values[a:b] if v]
            if not vals:
                prev = None
                continue
            x = x0 + px
            ylo, yhi = self._y(box, lo, hi, min(vals)), self._y(box, lo, hi, max(vals))
            if yhi != ylo:
                self.create_line(x, ylo, x, yhi, fill=BAND[color])
            y = self._y(box, lo, hi, sum(vals) / len(vals))
            if prev:
                self.create_line(prev[0], prev[1], x, y, width=1.5, fill=color)
            prev = (x, y)
            if spo2 and min(vals) < 90:
                lows.append((x, ylo + 1, max(yhi, self._y(box, lo, hi, 90))))
        for x, ylo, yhi in lows:     # on top, so a short deep dip isn't hidden
            self.create_line(x, ylo, x, yhi, fill=LOW_COLOR, width=2)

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
            self.create_text(x, y1 + 6, anchor="n", fill=AXIS, font=SMALL,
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
        if not self.o2:
            return
        top, _ = self._panels()
        if not (top[0] <= e.x <= top[2]):
            return
        zoom_in = e.delta > 0 if e.delta else e.num == 4
        factor = 0.8 if zoom_in else 1.25
        at = self._index_at(e.x)
        a = at - (at - self.v0) * factor
        b = at + (self.v1 - at) * factor
        self._set_view(a, b)
        self._changed()
        self._hover(e)

    def _press(self, e, mode: str) -> None:
        # (start x, view at press, mode, moved yet)
        self._drag = (e.x, self.v0, self.v1, mode, False)

    def _drag_range(self, x: float) -> tuple[float, float]:
        """Left and right edge of the selection, kept inside the chart."""
        top, _ = self._panels()
        a, b = sorted(min(max(v, top[0]), top[2]) for v in (self._drag[0], x))
        return a, b

    def _move(self, e):
        if not self._drag or not self.o2:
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
        x0, x1 = self._drag_range(e.x)
        self.create_rectangle(x0, top[1], x1, bot[3], fill=SEL_FILL, stipple="gray25",
                              outline=SEL_EDGE, tags="sel")
        i0, i1 = self._index_at(x0), self._index_at(x1)
        t0 = (self.session.start + timedelta(seconds=int(i0))).strftime("%H:%M:%S")
        t1 = (self.session.start + timedelta(seconds=int(i1))).strftime("%H:%M:%S")
        self.create_text((x0 + x1) / 2, bot[3] - 4, anchor="s", tags="sel", fill=SEL_EDGE,
                         font=("Segoe UI", 8, "bold"),
                         text=f"{t0} – {t1} ({analysis.fmt_duration(int(i1 - i0))})")

    def _release(self, e):
        self.delete("sel")
        if not self._drag or not self.o2:    # no drag: second release of a double-click
            return
        _, _, _, mode, moved = self._drag
        if moved and mode == "zoom":
            x0, x1 = self._drag_range(e.x)
            if x1 - x0 >= 4:
                self._set_view(self._index_at(x0), self._index_at(x1))
                self.selected = None
        elif not moved:
            self.selected, self.marked = self._dip_at(self._index_at(e.x)), None
        self._drag = None
        self._changed()

    def _hover(self, e):
        self.delete("hover")
        top, bot = self._panels()
        if not self.o2 or not (top[0] <= e.x <= top[2]):
            return
        i = min(len(self.o2) - 1, max(0, int(self._index_at(e.x))))
        self.create_line(e.x, top[1], e.x, self._strip()[3], fill=AXIS, dash=(2, 2), tags="hover")
        t = (self.session.start + timedelta(seconds=i)).strftime("%H:%M:%S")
        o, p = self.o2[i], self.pulse[i]
        text = f"{t}   SpO₂ {o}%   pulse {p}" if o else f"{t}   no reading"
        if self.postures:
            text += f"   {self.postures[i] or NO_POSITION}"
        right = e.x > top[2] - (330 if self.postures else 200)
        tid = self.create_text(e.x + (-6 if right else 6), (top[3] + bot[1]) / 2, tags="hover",
                               anchor="e" if right else "w", font=("Segoe UI", 9),
                               text=text)
        bb = self.bbox(tid)
        bg = self.create_rectangle(bb[0] - 3, bb[1], bb[2] + 3, bb[3], fill="white",
                                   outline=GRID, tags="hover")
        self.tag_lower(bg, tid)


def dip_text(d: analysis.Dip, k: int, n: int, s: Session) -> str:
    t = (s.start + timedelta(seconds=d.start)).strftime("%H:%M:%S")
    txt = f"Dip {k + 1} of {n} at {t}: {d.baseline}% → {d.nadir}% (−{d.depth}), {d.length_s} s"
    if not d.recovered:
        txt += " without full recovery"
    if d.pulse_rise is None:
        return txt + ", pulse response unknown"
    if d.with_pulse_rise:
        return txt + f", ▼ pulse {d.pulse_before:.0f} → {d.pulse_peak}"
    return txt + ", no pulse rise"


def stats_text(s: Session, st: analysis.Stats) -> str:
    fd = analysis.fmt_duration
    clock = lambda i: (s.start + timedelta(seconds=i)).strftime("%H:%M:%S")
    parts = [f"{s.start:%A %d %B %Y, %H:%M:%S} → {s.end:%H:%M:%S}",
             f"readings for {fd(st.valid_s)} of {fd(st.duration_s)}"
             f" ({analysis.percent(st.valid_s, st.duration_s)}%)"]
    if st.end_gap_s >= analysis.END_GAP_S:
        parts.append(f"⚠ no readings after {clock(st.duration_s - st.end_gap_s)}")
    if st.valid_s:
        parts.append(f"SpO₂ average {st.spo2_mean}%, lowest {st.spo2_min}% at {clock(st.spo2_min_at)}")
        parts.append(f"below 90%: {fd(st.below_90_s)} ({analysis.percent(st.below_90_s, st.valid_s)}%),"
                     f" longest {fd(st.longest_below_90_s)}")
        if st.at_most_80_s:
            parts.append(f"80% or lower: {fd(st.at_most_80_s)}, longest {fd(st.longest_at_most_80_s)}")
        rate = lambda v: "" if v is None else f" ({v}/h)"
        parts.append(f"dips of 3+ points: {st.dips3}{rate(st.odi3)}, of 4+ points: {st.dips4}{rate(st.odi4)}")
        parts.append(f"pulse {st.pulse_min}–{st.pulse_max}, average {st.pulse_mean}")
    if s.notes:
        parts.append("notes: " + s.notes.replace("\n", " "))
    return "   •   ".join(parts)


def posture_row(p: positions.PostureStats) -> tuple[str, ...]:
    fd = analysis.fmt_duration
    dash = lambda v, unit="": "–" if v is None else f"{v}{unit}"
    return (p.posture or NO_POSITION, fd(p.duration_s), f"{p.percent}%", dash(p.spo2_mean, "%"),
            dash(p.spo2_min, "%"), fd(p.below_90_s) if p.valid_s else "–",
            f"{dash(p.odi3)} ({p.dips3})", f"{dash(p.odi4)} ({p.dips4})", dash(p.pulse_mean))


class App:
    def __init__(self, root: tk.Tk, library_path: Optional[Path]) -> None:
        self.root = root
        self.lib = Library(library_path)
        self.info: Optional[service.DeviceInfo] = None
        self.clock_target: Optional[service.DeviceInfo] = None   # what the clock banner is about
        self.clock_port: Optional[str] = None                    # the port selected at that time
        self.busy = False
        self.events: "queue.Queue[Callable[[], None]]" = queue.Queue()
        self.sessions: dict[str, Session] = {}
        self.analyses: dict[int, analysis.Analysis] = {}   # by session id; samples never change
        self.position_spans: dict = {}                     # cache for positions.find_match
        self.position_files: dict = {}                     # the last file read, by path and mtime
        self.recording: Optional[positions.Recording] = None   # paired with the shown session
        self._warned_untested = False
        root.report_callback_exception = self._callback_error

        root.title("CMS50 Manager")
        root.geometry(f"1180x{max(680, min(900, root.winfo_screenheight() - 100))}")
        root.minsize(900, 680)
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Treeview", rowheight=tkfont.nametofont("TkDefaultFont").metrics("linespace") + 6)

        self._build_toolbar()
        self.body = ttk.PanedWindow(root, orient="horizontal")
        self.body.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        panes = ttk.PanedWindow(self.body, orient="vertical")
        self.body.add(panes, weight=1)
        upper = ttk.PanedWindow(panes, orient="horizontal")
        panes.add(upper, weight=1)
        self._build_device_panel(upper)
        self._build_library_panel(upper)
        lower = ttk.Frame(panes)
        panes.add(lower, weight=2)
        self.stats_var = tk.StringVar()
        stats = ttk.Label(lower, textvariable=self.stats_var, font=("Segoe UI", 9))
        stats.pack(fill="x", pady=(4, 2))
        stats.bind("<Configure>", lambda e: stats.configure(wraplength=e.width))
        nav = ttk.Frame(lower)
        nav.pack(fill="x", pady=(0, 2))
        ttk.Button(nav, text="◀ Previous dip", command=lambda: self.chart.step_dip(-1)).pack(side="left")
        ttk.Button(nav, text="Next dip ▶", command=lambda: self.chart.step_dip(1)).pack(side="left", padx=(4, 0))
        ttk.Button(nav, text="Whole night", command=lambda: self.chart.whole_night()).pack(side="left", padx=(4, 8))
        self.dip_var = tk.StringVar()
        ttk.Label(nav, textvariable=self.dip_var, font=("Segoe UI", 9)).pack(side="left")
        ttk.Label(nav, text="drag to zoom, right-drag to pan",
                  foreground=AXIS, font=SMALL).pack(side="right")
        self.chart = Chart(lower, on_change=self._on_chart_change, height=300)
        self._build_position_panel(lower)
        self.chart.pack(fill="both", expand=True)
        self._build_clock_banner()
        self.copilot = CopilotPanel(self.body, self)
        self._widened = 0            # pixels added to the window for the Copilot

        self.refresh_ports()
        self.refresh_library()
        self._pump()
        root.protocol("WM_DELETE_WINDOW", self._close)

    # ---------- layout ----------
    def _build_toolbar(self):
        bar = ttk.Frame(self.root, padding=(8, 8, 8, 6))
        bar.pack(fill="x")
        ttk.Label(bar, text="Port").pack(side="left")
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(bar, textvariable=self.port_var, width=34, state="readonly")
        self.port_box.pack(side="left", padx=(4, 2))
        # Not <<ComboboxSelected>>: that isn't sent when refresh_ports changes the selection.
        self.port_var.trace_add("write", lambda *_: self._on_port_change())
        ttk.Button(bar, text="↻", width=3, command=self.refresh_ports).pack(side="left")
        self.btn_read = ttk.Button(bar, text="Read oximeter", command=self.read_device)
        self.btn_read.pack(side="left", padx=(10, 2))
        self.btn_new = ttk.Button(bar, text="Download new", command=self.download_new)
        self.btn_new.pack(side="left", padx=2)
        self.btn_clock = ttk.Button(bar, text="Set oximeter clock", command=self.sync_clock)
        self.btn_clock.pack(side="left", padx=2)
        self.btn_copilot = ttk.Button(bar, text="Copilot ▸", command=self.toggle_copilot)
        self.btn_copilot.pack(side="right", padx=(8, 0))
        self.progress = ttk.Progressbar(bar, length=70, mode="determinate")
        self.progress.pack(side="right")
        self.status_var = tk.StringVar(value="Switch the oximeter on (screen lit), then click Read oximeter.")
        ttk.Label(bar, textvariable=self.status_var).pack(side="right", padx=8)

    def _build_clock_banner(self):
        """A warning about the oximeter's clock above the panes, packed only while there is one."""
        self.clock_banner = tk.Frame(self.root, background=WARN_FILL, padx=8, pady=4)
        self.btn_banner_clock = ttk.Button(self.clock_banner, text="Sync oximeter clock",
                                           command=lambda: self.sync_clock(ask=False))
        self.btn_banner_clock.pack(side="right", padx=(8, 0))
        self.clock_var = tk.StringVar()
        label = tk.Label(self.clock_banner, textvariable=self.clock_var, background=WARN_FILL,
                         foreground=WARN_INK, font=("Segoe UI", 9), justify="left", anchor="w")
        label.pack(side="left", fill="x", expand=True)
        label.bind("<Configure>", lambda e: label.configure(wraplength=e.width))

    def _on_port_change(self):
        """A warning about the oximeter on one port must not lead to a write on another. It
        doesn't come back with the port either, only with the next reading."""
        if self.clock_target and self._port() != self.clock_port:
            self._clear_clock_banner()

    def _clear_clock_banner(self):
        self.clock_target = None
        self._update_clock_banner()

    def _update_clock_banner(self):
        info = self.clock_target if self.info else None
        alert = service.clock_status(info, self.lib).alert if info else ""
        self.clock_var.set(f"⚠ {alert}" if alert else "")
        if alert:
            self.clock_banner.pack(fill="x", padx=8, pady=(0, 6), before=self.body)
        else:
            self.clock_banner.pack_forget()

    def _tree(self, parent, cols, widths, anchors=None):
        frame = ttk.Frame(parent)
        tv = ttk.Treeview(frame, columns=cols, show="headings", selectmode="extended", height=5)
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
        ttk.Label(box, text=str(self.lib.path), foreground=AXIS).pack(anchor="w", pady=(0, 4))
        cols = ("Session", "Length", "Avg SpO₂", "Min SpO₂", "<90%", "Avg pulse", "ODI3")
        frame, self.lib_tree = self._tree(box, cols, (230, 70, 70, 70, 60, 70, 55), {"Session": "w"})
        frame.pack(fill="both", expand=True)
        self.lib_tree.bind("<<TreeviewSelect>>", lambda e: self._on_select())
        self.lib_tree.bind("<Double-1>", lambda e: self.rename())
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(6, 0))
        for text, cmd in (("Doctor report…", self.report),
                          ("Export CSV…", lambda: self.export("csv")),
                          ("Export JSON…", lambda: self.export("json")),
                          ("Summary CSV…", self.export_summary),
                          ("Rename…", self.rename), ("Notes…", self.edit_notes),
                          ("Delete", self.delete)):
            ttk.Button(row, text=text, command=cmd).pack(side="left", padx=(0, 4))
        ttk.Button(row, text="Open data folder",
                   command=lambda: _open_folder(self.lib.path.parent)).pack(side="right")

    def _build_position_panel(self, parent):
        box = ttk.LabelFrame(parent, text="Sleep position", padding=(6, 2, 6, 4))
        box.pack(side="bottom", fill="x", pady=(4, 0))
        row = ttk.Frame(box)
        row.pack(fill="x")
        self.btn_pos_file = ttk.Button(row, text="Choose position file…", command=self.choose_positions)
        self.btn_pos_file.pack(side="left")
        self.btn_pos_auto = ttk.Button(row, text="Match by time", command=self.auto_positions)
        self.btn_pos_auto.pack(side="left", padx=(4, 10))
        ttk.Label(row, text="Shift position by").pack(side="left")
        self.offset_var = tk.StringVar(value="0")
        self.offset_box = ttk.Spinbox(row, textvariable=self.offset_var, from_=-86400, to=86400,
                                      width=7, command=self.apply_position_settings)
        self.offset_box.pack(side="left", padx=4)
        self.offset_box.bind("<Return>", lambda e: self.apply_position_settings())
        self.offset_box.bind("<FocusOut>", lambda e: self.apply_position_settings())
        ttk.Label(row, text="s").pack(side="left", padx=(0, 10))
        self.flip_var = tk.BooleanVar()
        self.flip_box = ttk.Checkbutton(row, text="Screen inward (flip chest mount)",
                                        variable=self.flip_var, command=self.apply_position_settings)
        self.flip_box.pack(side="left")
        self.btn_somnopose = ttk.Button(row, text="Export for OSCAR (SomnoPose CSV)",
                                        command=self.export_somnopose)
        self.btn_somnopose.pack(side="right")
        self.position_var = tk.StringVar()
        ttk.Label(box, textvariable=self.position_var, foreground=AXIS, font=SMALL).pack(
            anchor="w", pady=(2, 0))
        self.position_clock_var = tk.StringVar()
        self.position_clock = ttk.Label(box, textvariable=self.position_clock_var,
                                        foreground=WARN_INK, font=SMALL)   # packed while it has text
        self.position_clock.bind(
            "<Configure>", lambda e: self.position_clock.configure(wraplength=e.width))
        self.posture_table = ttk.Frame(box)
        self.posture_table.pack(fill="x")

    # ---------- Copilot ----------
    def toggle_copilot(self) -> None:
        """Show or hide the Copilot, widening the window for it where the screen has room."""
        root, panel = self.root, self.copilot
        root.update_idletasks()
        if panel.shown:
            self.body.forget(panel.frame)
            if self._widened and root.state() == "normal":
                root.geometry(f"{max(root.minsize()[0], root.winfo_width() - self._widened)}x{root.winfo_height()}")
            self._widened = 0
        else:
            before = root.winfo_width()
            if root.state() == "normal":
                room = root.winfo_screenwidth() - root.winfo_rootx() - before
                self._widened = max(0, min(panel.WIDTH, room))
            if self._widened:        # not in a maximized window, which has no room
                root.geometry(f"{before + self._widened}x{root.winfo_height()}")
            self.body.add(panel.frame, weight=0)
            root.update_idletasks()
            self.body.sashpos(0, self.body.winfo_width() - panel.WIDTH)
        panel.shown = not panel.shown
        self.btn_copilot["text"] = "Copilot ◂" if panel.shown else "Copilot ▸"
        if panel.shown:
            panel.entry.focus_set()

    def copilot_view(self) -> Optional[copilot.View]:
        c = self.chart
        if not c.session:
            return None
        return copilot.View(c.session, c.v0, c.v1, c.dips, bool(c.postures),
                            c.dips[c.selected] if c.selected is not None else None,
                            tuple(s.id for s in self._selected()))

    def jump_to(self, session_id: int, second: int) -> None:
        """Show a second of a session on the chart, switching to the session if needed."""
        iid = str(session_id)
        if iid not in self.sessions:
            self.status_var.set("That session is no longer in the library.")
            return
        if self.chart.session is None or self.chart.session.id != session_id:
            self.lib_tree.selection_set(iid)
            self.lib_tree.see(iid)
            self._on_select()        # now, not when Tk delivers the event: showing resets the zoom
        self.chart.jump_to(second)

    # ---------- background work ----------
    def _callback_error(self, exc, value, tb):
        """Errors in button handlers: without this they'd vanish, as there's no console."""
        traceback.print_exception(exc, value, tb)
        messagebox.showerror("CMS50 Manager", f"{exc.__name__}: {value}")

    def _pump(self):
        try:
            while True:
                self.events.get_nowait()()
        except queue.Empty:
            pass
        self._pump_id = self.root.after(80, self._pump)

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
        for b in (self.btn_read, self.btn_new, self.btn_clock, self.btn_banner_clock, self.btn_sel):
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
        if info is not self.info:        # a new reading, not the same one shown again
            self.clock_port = self._port()
            # The selection may have changed during the reading. None: found automatically.
            self.clock_target = info if self.clock_port in (None, info.port) else None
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
        self._update_clock_banner()
        if not info.tested and not self._warned_untested:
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

    def sync_clock(self, ask: bool = True):
        """`ask` is off for the banner's button, which already says why and what it does.
        That one writes only to the oximeter the banner is about."""
        expected = None if ask else self.clock_target
        if not ask and (expected is None or self._port() != self.clock_port):
            self._clear_clock_banner()
            self.status_var.set("Clock not set: the port has changed. Read the oximeter again.")
            return
        if ask and not messagebox.askyesno("Set oximeter clock",
                                   "Set the oximeter's date and time to this computer's clock?\n\n"
                                   "Session start times come from the oximeter clock."):
            return
        port = expected.port if expected else self._port()

        def work():
            try:
                return service.sync_clock(port, self.lib, expected)
            except service.OximeterChanged as e:
                return e

        def done(t):
            if isinstance(t, service.OximeterChanged):
                self._clear_clock_banner()
                self.status_var.set(f"Clock not set: {t}")
                return
            self.status_var.set(f"Sent {t:%Y-%m-%d %H:%M:%S}. Check the oximeter's clock.")
            self._update_clock_banner()
        self._run("Setting clock…", work, done)

    # ---------- library ----------
    def _analysis(self, s: Session) -> analysis.Analysis:
        if s.id not in self.analyses:
            self.analyses[s.id] = analysis.analyze(s)
        return self.analyses[s.id]

    def refresh_library(self, select: Optional[int] = None):
        """Reload the list, keeping the selection unless `select` names a session."""
        if select is None:
            select = next(iter(self.lib_tree.selection()), None)
        self.lib_tree.delete(*self.lib_tree.get_children())
        self.sessions = {}
        for s in self.lib.list():
            st = self._analysis(s).stats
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
        iid = str(select)
        if iid not in self.sessions:
            iid = next(iter(self.sessions), None)   # newest first
        if iid:
            self.lib_tree.selection_set(iid)
            self.lib_tree.see(iid)
        else:
            self._on_select()

    def _selected(self) -> list[Session]:
        return [self.sessions[i] for i in self.lib_tree.selection() if i in self.sessions]

    def _on_select(self):
        sel = self._selected()
        s = sel[0] if sel else None
        shown = self.chart.session
        if s is None:
            self.chart.show(None, [])
        elif shown is None or shown.id != s.id:   # else keep the zoom, e.g. after a rename
            self.chart.show(s, self._analysis(s).dips)
        self.stats_var.set(stats_text(s, self._analysis(s).stats) if s else "")
        self._load_positions()

    # ---------- sleep position ----------
    def _read_positions(self, path: Path) -> positions.Recording:
        try:
            key = path, path.stat().st_mtime_ns
        except OSError as e:
            raise positions.PositionError(f"Can't read {path}: {e.strerror}") from e
        if key not in self.position_files:
            self.position_files = {key: positions.read_positions(path)}
        return self.position_files[key]

    def _load_positions(self) -> None:
        """Pair the shown session with its position file; update strip, table and buttons."""
        s = self.chart.session
        link = self.lib.position_link(s.id) if s else PositionLink()
        self.offset_var.set(str(link.offset_s))
        self.flip_var.set(link.flip)
        self.recording = None
        text = ""
        postures: list[Optional[str]] = []
        if s:
            path = link.path or positions.find_match(
                s, positions.positions_dir(self.lib.path), link.offset_s, self.position_spans)
            if path is None:
                text = f"No file in {positions.positions_dir(self.lib.path)} overlaps this recording."
            else:
                try:
                    self.recording = self._read_positions(path)
                except positions.PositionError as e:
                    text = f"⚠ {e}"
        if self.recording:
            postures = positions.align(s, self.recording, link.offset_s, link.flip)
            text = f"{path.name} ({'chosen by hand' if link.path else 'matched by time'})"
            if self.recording.skipped:
                text += f", {self.recording.skipped} unusable rows left out"
            if not any(postures):
                text = f"⚠ {text} has no positions during this recording."
                postures = []
            else:
                text += (".  Dips count toward the posture they start in; rates are per hour of usable "
                         "readings in that posture, shown from 1 hour.")
        self.position_var.set(text)
        warning = positions.clock_warning(self.recording) if self.recording else ""
        self.position_clock_var.set(warning)
        if warning:
            self.position_clock.pack(fill="x", before=self.posture_table)
        else:
            self.position_clock.pack_forget()
        self.chart.show_postures(postures)
        self._fill_posture_table(positions.posture_stats(s, self._analysis(s).dips, postures)
                                 if postures else [])
        for w in (self.btn_pos_file, self.btn_pos_auto, self.offset_box, self.flip_box):
            w["state"] = "normal" if s else "disabled"
        self.btn_somnopose["state"] = "normal" if postures else "disabled"

    def _fill_posture_table(self, stats: list[positions.PostureStats]) -> None:
        for w in self.posture_table.winfo_children():
            w.destroy()
        self.posture_table.configure(height=1)     # an emptied frame keeps its old height
        rows = [("Position", "Duration", "% of night", "Avg SpO₂", "Min SpO₂", "Time <90%",
                 "ODI3/h (dips)", "ODI4/h (dips)", "Avg pulse")] if stats else []
        rows += [posture_row(p) for p in stats]
        for r, cells in enumerate(rows):
            if r:
                tk.Frame(self.posture_table, width=10, height=10, background=POSTURE_COLORS.get(
                    stats[r - 1].posture, "white")).grid(row=r, column=0, padx=(0, 4))
            for c, cell in enumerate(cells):
                ttk.Label(self.posture_table, text=cell, font=("Segoe UI", 9),
                          foreground=AXIS if r == 0 else "black").grid(
                    row=r, column=c + 1, sticky="e" if c else "w", padx=(0, 22))

    def _set_position_link(self, link: PositionLink) -> None:
        s = self.chart.session
        if s and link != self.lib.position_link(s.id):
            self.lib.set_position_link(s.id, link)
            self._load_positions()

    def choose_positions(self):
        s = self.chart.session
        if not s:
            return
        folder = positions.positions_dir(self.lib.path)
        path = filedialog.askopenfilename(
            title="Choose a position recording", filetypes=[("Position recordings", "*.csv")],
            initialdir=folder if folder.is_dir() else self.lib.path.parent)
        if not path:
            return
        try:
            self._read_positions(Path(path))
        except positions.PositionError as e:
            messagebox.showerror("CMS50 Manager", str(e))
            return
        self._set_position_link(replace(self.lib.position_link(s.id), path=Path(path)))

    def auto_positions(self):
        """Forget a file chosen by hand, and look again for one that matches."""
        s = self.chart.session
        if s:
            self._set_position_link(replace(self.lib.position_link(s.id), path=None))
            self._load_positions()

    def apply_position_settings(self):
        s = self.chart.session
        if not s:
            return
        link = self.lib.position_link(s.id)
        try:
            offset = int(self.offset_var.get())
        except ValueError:
            self.offset_var.set(str(link.offset_s))
            self.status_var.set("The position shift must be a whole number of seconds.")
            return
        self._set_position_link(replace(link, offset_s=offset, flip=self.flip_var.get()))

    def export_somnopose(self):
        """Write the paired position recording to the exports folder, without a dialog."""
        s = self.chart.session
        if not s or not self.recording:
            return
        link = self.lib.position_link(s.id)
        folder = self.lib.path.parent / "exports"
        folder.mkdir(exist_ok=True)
        path = folder / positions.somnopose_filename(self.recording, link.offset_s)
        n = positions.export_somnopose(self.recording, path, link.offset_s, link.flip)
        text = f"Exported {n} positions to {path}"
        self.status_var.set(text)
        self.position_var.set(text)      # the status line has no room for the whole path

    def _on_chart_change(self):
        c = self.chart
        if not c.session:
            self.dip_var.set("")
        elif c.selected is not None:
            self.dip_var.set(dip_text(c.dips[c.selected], c.selected, len(c.dips), c.session))
        elif c.marked is not None:
            o2, t = c.o2[c.marked], c.session.start + timedelta(seconds=c.marked)
            self.dip_var.set(f"{t:%H:%M:%S}: " + (
                f"SpO₂ {o2}%, pulse {c.pulse[c.marked]}, not in a dip" if o2 else "no reading"))
        else:
            self.dip_var.set("Click a dip for details" if c.dips else "No dips in this session")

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

    def _several(self) -> list[Session]:
        """The selected sessions if there are two or more, otherwise all."""
        sel = self._selected()
        return sel if len(sel) > 1 else list(self.sessions.values())

    def report(self):
        """Show the clinician report, ready to copy."""
        sessions = self._several()
        text = report_text([(s, self._analysis(s)) for s in sessions])
        win = tk.Toplevel(self.root)
        win.title(f"Doctor report: {len(sessions)} recordings")
        win.transient(self.root)
        row = ttk.Frame(win)
        row.pack(side="bottom", fill="x", padx=8, pady=(0, 8))
        box = scrolledtext.ScrolledText(win, width=84, height=34, wrap="word", font=("Segoe UI", 10))
        box.insert("1.0", text)
        box.configure(state="disabled")
        box.pack(fill="both", expand=True, padx=8, pady=8)

        def copy():
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.status_var.set("Report copied to the clipboard.")
        ttk.Button(row, text="Copy", command=copy).pack(side="right")
        ttk.Label(row, text="Covers all recordings unless you select two or more in the library.",
                  foreground=AXIS).pack(side="left")

    def export_summary(self):
        sessions = self._several()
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
        self.copilot.close()
        self.root.after_cancel(self._pump_id)
        self.lib.close()
        self.root.destroy()


def run(library_path: Optional[Path] = None) -> int:
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001 - not on Windows / older Windows
        pass
    root = tk.Tk()
    try:
        App(root, library_path)
    except (OSError, sqlite3.Error) as e:
        messagebox.showerror("CMS50 Manager", f"Could not open the library: {e}")
        return 1
    root.mainloop()
    return 0
