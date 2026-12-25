"""Sleep-position recordings: reading, pairing with a session, statistics per
posture, and export in the SomnoPose format that OSCAR-SQL imports.

The files come from position-logger-android (see its README): one accelerometer
reading per second, stamped with the PC's time in UTC. The oximeter stamps a
session with its own clock in local time, so the two can differ by a constant.
`offset_s` corrects that: it is added to the position times. A second without a
position reading stays without one; nothing is filled in.
"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from .analysis import RATE_MIN_S, Dip, valid_series
from .store import Session

POSTURES = ("BACK", "LEFT", "RIGHT", "STOMACH", "UPRIGHT", "UNKNOWN")
FLIPPED = {"LEFT": "RIGHT", "RIGHT": "LEFT"}
COLUMNS = ("pc_epoch_ms", "ax", "ay", "az", "posture")

MIN_OVERLAP_S = 600            # pair automatically only with at least this much in common
                               # (or half of a session shorter than twice this)
SPAN_BYTES = 65536             # read this much of each end of a file to find its time span
SOMNOPOSE_EPOCH_MS = 978_307_200_000   # 2001-01-01 00:00 UTC


class PositionError(Exception):
    """A position file that can't be used; the message is for the user."""


@dataclass(frozen=True)
class Reading:
    ms: int                                          # Unix time in ms
    posture: Optional[str]                           # None: the sensor delivered nothing
    accel: Optional[tuple[float, float, float]]      # m/s2, None likewise


@dataclass
class Recording:
    path: Path
    readings: list[Reading]    # in time order, never empty
    skipped: int               # damaged rows, and rows without a PC time


@dataclass
class PostureStats:
    """One posture within a session. SpO2, pulse and rates use only seconds with
    an oximeter reading; a dip belongs to the posture at the second it starts."""
    posture: Optional[str]             # None: seconds without a known position
    duration_s: int
    percent: float                     # of the whole session, readings or not
    valid_s: int
    spo2_mean: Optional[float]
    spo2_min: Optional[int]
    below_90_s: int
    dips3: int
    dips4: int
    odi3: Optional[float]              # per hour of usable readings in this posture;
    odi4: Optional[float]              # None with less than RATE_MIN_S of them
    pulse_mean: Optional[float]


# ---------- reading ----------
def _parse(lines: Iterable[str], header: list[str]) -> tuple[list[Reading], int]:
    """Readings from CSV lines, and how many rows were unusable. A row cut off
    by a power loss has too few fields and is dropped."""
    col = {name: header.index(name) for name in COLUMNS}
    out, skipped = [], 0
    for row in csv.reader(line.replace("\0", "") for line in lines):
        if not row:
            continue
        try:
            if len(row) != len(header):
                raise ValueError("wrong number of fields")
            ms = int(row[col["pc_epoch_ms"]])
            posture = row[col["posture"]] or None
            if posture is not None and posture not in POSTURES:
                raise ValueError("unknown posture")
            cells = [row[col[c]] for c in ("ax", "ay", "az")]
            accel = tuple(float(c) for c in cells) if any(cells) else None
            if accel and not all(map(math.isfinite, accel)):
                raise ValueError("not a number")
        except ValueError:
            skipped += 1
            continue
        out.append(Reading(ms, posture, accel))
    return out, skipped


def _header(line: str, path: Path) -> list[str]:
    header = line.strip().split(",")
    if not set(COLUMNS) <= set(header):
        raise PositionError(f"{path.name} is not a Position Logger file: it needs the columns "
                            f"{', '.join(COLUMNS)}.")
    return header


def read_positions(path: Path) -> Recording:
    path = Path(path)
    try:
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as f:
            header = _header(f.readline(), path)
            readings, skipped = _parse(f, header)
    except OSError as e:
        raise PositionError(f"Can't read {path}: {e.strerror}") from e
    if not readings:
        raise PositionError(f"{path.name} has no rows with a PC time, so it can't be lined up with a "
                            "session. Run sync_clock.sh after every phone restart.")
    readings.sort(key=lambda r: r.ms)
    return Recording(path, readings, skipped)


def read_span(path: Path) -> tuple[int, int]:
    """Time of the first and last reading (ms), without reading a long file whole."""
    path = Path(path)
    try:
        with path.open("rb") as f:
            header = _header(f.readline().decode("utf-8-sig", "replace"), path)
            head = f.read(SPAN_BYTES)
            f.seek(max(f.tell(), path.stat().st_size - SPAN_BYTES))
            tail = f.read()
    except OSError as e:
        raise PositionError(f"Can't read {path}: {e.strerror}") from e
    ends = _parse((head + b"\n" + tail).decode("utf-8", "replace").splitlines(), header)[0]
    if not ends:           # e.g. the clock was synced in the middle of the recording
        ends = read_positions(path).readings
    return min(r.ms for r in ends), max(r.ms for r in ends)


# ---------- pairing ----------
def positions_dir(library_path: Path) -> Path:
    return Path(library_path).parent / "positions"


def _start_ms(s: Session) -> int:
    """The session's naive local start as Unix time. Only the start is converted:
    the oximeter's clock doesn't jump when daylight saving changes overnight."""
    return round(s.start.timestamp() * 1000)


def overlap_s(s: Session, first_ms: int, last_ms: int, offset_s: int = 0) -> int:
    """Seconds that a session and a position recording have in common."""
    a = _start_ms(s)
    b = a + 1000 * len(s.samples)
    shift = 1000 * offset_s
    return max(0, min(b, last_ms + shift + 1000) - max(a, first_ms + shift)) // 1000


def find_match(s: Session, folder: Path, offset_s: int = 0,
               spans: Optional[dict] = None) -> Optional[Path]:
    """The position file in `folder` that overlaps the session the most, if by
    MIN_OVERLAP_S or half the session. Unusable files are passed over. `spans`
    is a cache to keep between calls."""
    spans = {} if spans is None else spans
    best, best_s = None, min(MIN_OVERLAP_S, max(1, len(s.samples) // 2)) - 1
    for path in sorted(Path(folder).glob("*.csv")):
        try:
            st = path.stat()
            key = (path, st.st_mtime_ns, st.st_size)
            if key not in spans:
                spans[key] = read_span(path)
        except (PositionError, OSError):
            continue
        common = overlap_s(s, *spans[key], offset_s)
        if common > best_s:
            best, best_s = path, common
    return best


def align(s: Session, rec: Recording, offset_s: int = 0, flip: bool = False) -> list[Optional[str]]:
    """Posture for each second of the session, None where there is no reading.

    Readings are placed by whole seconds since the recording's first one, so a
    millisecond of jitter around a second boundary doesn't leave a hole.
    `flip` swaps LEFT and RIGHT, and nothing else.
    """
    out: list[Optional[str]] = [None] * len(s.samples)
    first = rec.readings[0].ms
    base = (first + 1000 * offset_s - _start_ms(s)) // 1000
    for r in rec.readings:
        i = base + (r.ms - first + 500) // 1000
        if 0 <= i < len(out):
            out[i] = FLIPPED.get(r.posture, r.posture) if flip else r.posture
    return out


# ---------- statistics ----------
def posture_stats(s: Session, dips: list[Dip], postures: list[Optional[str]]) -> list[PostureStats]:
    """One entry per posture that occurs, in the order of POSTURES, then one for
    seconds without a position. Durations add up to the session, and dips to
    the session's dips (`dips` must come from analysis.analyze)."""
    o2, pulse = valid_series(s)
    out = []
    for posture in (*POSTURES, None):
        at = [i for i, p in enumerate(postures) if p == posture]
        if not at:
            continue
        o = [o2[i] for i in at if o2[i]]
        pr = [pulse[i] for i in at if o2[i]]
        own = [d for d in dips if postures[d.start] == posture]
        deep = sum(1 for d in own if d.depth >= 4)

        def per_hour(n: int) -> Optional[float]:
            return round(n * 3600 / len(o), 1) if len(o) >= RATE_MIN_S else None

        out.append(PostureStats(
            posture=posture, duration_s=len(at),
            percent=round(100 * len(at) / len(postures), 1), valid_s=len(o),
            spo2_mean=round(sum(o) / len(o), 1) if o else None,
            spo2_min=min(o, default=None),
            below_90_s=sum(1 for v in o if v < 90),
            dips3=len(own), dips4=deep, odi3=per_hour(len(own)), odi4=per_hour(deep),
            pulse_mean=round(sum(pr) / len(pr), 1) if pr else None))
    return out


# ---------- export ----------
def somnopose_angles(accel: tuple[float, float, float], flip: bool = False) -> tuple[float, float]:
    """Orientation and inclination in degrees, as SomnoPose defines them:
    orientation -180 to 180, 0 face up, positive to the right, negative to the
    left; inclination 0 upright, 90 lying, 180 upside down.
    (http://www.proximalbox.com/somnopose/help/export.html)"""
    ax, ay, az = accel
    if flip:
        ax = -ax
    return math.degrees(math.atan2(ax, az)), math.degrees(math.atan2(math.hypot(ax, az), ay))


def export_somnopose(rec: Recording, path: Path, offset_s: int = 0, flip: bool = False) -> int:
    """Write the whole position recording as a SomnoPose CSV for OSCAR-SQL
    (Data > Import Somnopose Data) and return the number of rows.

    Timestamps are seconds since 2001-01-01 00:00 UTC, moved by `offset_s` like
    the timeline, so they are in the oximeter's time. Seconds without a sensor
    reading have no row. OSCAR-SQL stops at an empty line, so there is none.
    """
    n = 0
    with Path(path).open("w", newline="", encoding="ascii") as f:
        f.write("Timestamp,Orientation,Inclination\n")
        for r in rec.readings:
            if r.accel is None or not any(r.accel):
                continue
            orientation, inclination = somnopose_angles(r.accel, flip)
            t = (r.ms + 1000 * offset_s - SOMNOPOSE_EPOCH_MS) / 1000
            f.write(f"{t:.3f},{orientation:.2f},{inclination:.2f}\n")
            n += 1
    return n


def somnopose_filename(rec: Recording, offset_s: int = 0) -> str:
    start = datetime.fromtimestamp(rec.readings[0].ms / 1000 + offset_s)
    return f"somnopose_{start:%Y-%m-%d_%H%M%S}.csv"
