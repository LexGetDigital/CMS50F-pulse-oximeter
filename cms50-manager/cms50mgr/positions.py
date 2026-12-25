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
import os
import stat
import tempfile
from array import array
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, Iterable, Optional

from .analysis import RATE_MIN_S, Dip, valid_series
from .store import Session

POSTURES = ("BACK", "LEFT", "RIGHT", "STOMACH", "UPRIGHT", "UNKNOWN")
# Turning the phone screen inward, top edge still toward the head, is half a turn about its
# long (y) axis: x and z change sign and y doesn't.
FLIPPED = {"LEFT": "RIGHT", "RIGHT": "LEFT", "BACK": "STOMACH", "STOMACH": "BACK"}
COLUMNS = ("pc_epoch_ms", "ax", "ay", "az", "posture")

MIN_OVERLAP_S = 600            # pair automatically only with at least this much in common
                               # (or half of a session shorter than twice this)
SPAN_BYTES = 65536             # read this much of each end of a file to find its time span
INT64 = range(-2**63, 2**63)   # what array("q") can hold
SYNC_MAX_AGE_S = 24 * 3600     # mention a phone clock synced this long ago or longer, like
                               # MAX_AGE_H in position-logger-android/clock.sh
SYNC_DRIFT_MS = 2000           # or found to be off by more than this
SOMNOPOSE_EPOCH_MS = 978_307_200_000   # 2001-01-01 00:00 UTC


class PositionError(Exception):
    """A position file that can't be used; the message is for the user."""


@dataclass(frozen=True)
class Reading:
    ms: int                                          # Unix time in ms
    posture: Optional[str]                           # None: the sensor delivered nothing
    accel: Optional[tuple[float, float, float]]      # m/s2, None likewise


@dataclass
class PhoneClock:
    """What a file shows about the clock behind its PC times. The logger counts from its
    last sync with the phone's uptime, so the error grows with the time since then."""
    unsynced: int = 0                  # rows logged before any sync: they have no PC time
    sync_age_s: Optional[int] = None   # longest time since the last sync; None: not in the file
    uptime_s: Optional[int] = None     # a sync doesn't outlast a restart, so it's no older
    # Corrections by syncs during the recording. Opposite ones don't cancel out: the rows
    # between them were still off.
    drift_ms: int = 0                  # the largest by a single sync; positive = was ahead
    drift_span_ms: int = 0             # between the most different clock settings; never negative


@dataclass
class Recording:
    path: Path
    readings: list[Reading]    # in time order, never empty
    skipped: int               # damaged rows, and rows without a PC time
    clock: PhoneClock = field(default_factory=PhoneClock)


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
def _parse(lines: Iterable[str], header: list[str]) -> tuple[list[Reading], int, PhoneClock]:
    """Readings from CSV lines, how many rows were unusable, and what the rows show about
    the phone's clock. A row cut off by a power loss has too few fields and is dropped."""
    col = {name: header.index(name) for name in COLUMNS}

    def optional(row: list[str], name: str) -> Optional[int]:
        """A clock column. A damaged value is ignored; the reading in its row is still good."""
        try:
            value = int(row[header.index(name)])
        except ValueError:           # no such column, or not a number
            return None
        return value if value >= 0 and value in INT64 else None

    out, skipped, clock = [], 0, PhoneClock()
    boot_ms = low = high = None      # PC time at which the phone started: last, lowest, highest
    for row in csv.reader(line.replace("\0", "") for line in lines):
        if not row:
            continue
        try:
            if len(row) != len(header):
                raise ValueError("wrong number of fields")
            clock.unsynced += not row[col["pc_epoch_ms"]]
            ms = int(row[col["pc_epoch_ms"]])
            if ms not in INT64:
                raise ValueError("time out of range")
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
        age, elapsed = optional(row, "sync_age_s"), optional(row, "elapsed_ms")
        if age is not None:
            clock.sync_age_s = max(age, clock.sync_age_s or 0)
        if elapsed is not None:
            clock.uptime_s = max(elapsed // 1000, clock.uptime_s or 0)
            # Constant until the next sync, which changes it by the drift since the last one.
            previous, boot_ms = boot_ms, ms - elapsed
            if previous is None:
                low = high = previous = boot_ms
            clock.drift_ms = max(clock.drift_ms, previous - boot_ms, key=abs)
            low, high = min(low, boot_ms), max(high, boot_ms)
            clock.drift_span_ms = high - low
    return out, skipped, clock


def _header(line: str, path: Path) -> list[str]:
    header = line.strip().split(",")
    if not set(COLUMNS) <= set(header):
        raise PositionError(f"{path.name} is not a Position Logger file: it needs the columns "
                            f"{', '.join(COLUMNS)}.")
    return header


def _open(path: Path, mode: str, **kw) -> IO:
    """Open a position file for reading, but only a regular file: a FIFO would block
    and a device could do anything. Checked before opening, so that nothing else is
    touched, and again on the open file in case the path was replaced in between."""
    def check(st: os.stat_result) -> None:
        if not stat.S_ISREG(st.st_mode):
            raise PositionError(f"Can't read {path}: it is not a regular file.")
    check(path.stat())
    f = open(path, mode, opener=lambda p, flags: os.open(p, flags | getattr(os, "O_NONBLOCK", 0)), **kw)
    try:
        check(os.fstat(f.fileno()))
    except BaseException:
        f.close()
        raise
    return f


def read_positions(path: Path) -> Recording:
    path = Path(path)
    try:
        with _open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
            header = _header(f.readline(), path)
            readings, skipped, clock = _parse(f, header)
    except OSError as e:
        raise PositionError(f"Can't read {path}: {e.strerror}") from e
    if not readings:
        raise PositionError(f"{path.name} has no rows with a PC time, so it can't be lined up with a "
                            "session. Run sync_clock.sh after every phone restart.")
    readings.sort(key=lambda r: r.ms)
    return Recording(path, readings, skipped, clock)


def clock_warning(rec: Recording) -> str:
    """Why the position times may be off, for the user; empty if nothing suggests it."""
    c, found = rec.clock, []
    if c.unsynced:
        found.append(f"{c.unsynced} rows have no PC time because the clock wasn't synced")
    if abs(c.drift_ms) > SYNC_DRIFT_MS:
        found.append(f"a sync during the recording found the clock {abs(c.drift_ms) / 1000:.1f} s "
                     f"{'ahead' if c.drift_ms > 0 else 'behind'}; earlier positions aren't corrected")
    if c.drift_span_ms > max(SYNC_DRIFT_MS, abs(c.drift_ms)):      # more than any single sync
        found.append(f"several syncs during the recording moved the clock over a range of "
                     f"{c.drift_span_ms / 1000:.1f} s; earlier positions aren't corrected")
    if c.sync_age_s is not None:
        if c.sync_age_s >= SYNC_MAX_AGE_S:
            found.append(f"last synced {c.sync_age_s // 3600} h earlier")
    elif c.uptime_s is not None and c.uptime_s >= SYNC_MAX_AGE_S:
        found.append(f"last synced possibly up to {c.uptime_s // 3600} h earlier; the file doesn't say")
    if not found:
        return ""
    return (f"⚠ Phone clock: {'; '.join(found)}. If dips and position changes don't line up, "
            "fine-tune “Shift position by”.")


def read_span(path: Path) -> tuple[int, int]:
    """Time of the first and last reading (ms), without reading a long file whole."""
    path = Path(path)
    try:
        with _open(path, "rb") as f:
            header = _header(f.readline().decode("utf-8-sig", "replace"), path)
            head = f.read(SPAN_BYTES)
            f.seek(max(f.tell(), os.fstat(f.fileno()).st_size - SPAN_BYTES))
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


def _starts_ms(s: Session) -> list[int]:
    """The session's naive local start as Unix time. Two candidates, the earlier
    first, if the clocks went back and that hour happened twice. Only the start is
    converted: the oximeter's clock doesn't jump when daylight saving changes
    overnight."""
    first, second = (round(s.start.replace(fold=fold).timestamp() * 1000) for fold in (0, 1))
    # In the hour skipped in spring, the second is the earlier one: not a repeated hour.
    return [first, second] if second > first else [first]


def overlap_s(s: Session, first_ms: int, last_ms: int, offset_s: int = 0) -> int:
    """Seconds between the first and last position reading that lie in the session,
    whether or not there are readings in between."""
    shift = 1000 * offset_s
    return max(max(0, min(a + 1000 * len(s.samples), last_ms + shift + 1000) - max(a, first_ms + shift))
               // 1000 for a in _starts_ms(s))


def _seconds(times_ms: Iterable[int], first_ms: int, start_ms: int, offset_s: int) -> list[int]:
    """The second of a session starting at `start_ms` that each reading belongs to.

    Readings are placed by whole seconds since the recording's first one, so a
    millisecond of jitter around a second boundary doesn't leave a hole."""
    base = (first_ms + 1000 * offset_s - start_ms) // 1000
    return [base + (ms - first_ms + 500) // 1000 for ms in times_ms]


def _posture_times(rec: Recording) -> tuple[int, array]:
    """Time of the first reading, and of every reading with a posture (ms)."""
    return rec.readings[0].ms, array("q", (r.ms for r in rec.readings if r.posture is not None))


def _covered_s(s: Session, first_ms: int, times_ms: Iterable[int], offset_s: int) -> int:
    n = len(s.samples)
    return max(len({i for i in _seconds(times_ms, first_ms, a, offset_s) if 0 <= i < n})
               for a in _starts_ms(s))


def covered_s(s: Session, rec: Recording, offset_s: int = 0) -> int:
    """Seconds of the session for which the recording has a posture."""
    return _covered_s(s, *_posture_times(rec), offset_s)


def find_match(s: Session, folder: Path, offset_s: int = 0,
               spans: Optional[dict] = None) -> Optional[Path]:
    """The position file in `folder` with a posture for the most seconds of the
    session, if for at least MIN_OVERLAP_S or half the session. Unusable files are
    passed over. `spans` is a cache to keep between calls."""
    spans = {} if spans is None else spans
    candidates = []
    for path in sorted(Path(folder).glob("*.csv")):
        try:
            st = path.stat()
            key = (path, st.st_mtime_ns, st.st_size)
            if key not in spans:
                spans[key] = read_span(path)
        except (PositionError, OSError):
            continue
        candidates.append((overlap_s(s, *spans[key], offset_s), path, key))
    candidates.sort(key=lambda c: -c[0])
    best, best_s = None, min(MIN_OVERLAP_S, max(1, len(s.samples) // 2)) - 1
    for span_s, path, key in candidates:
        # The span limits how many seconds can have a reading (rounding to whole seconds
        # can add one at each end), so most files needn't be read whole.
        if span_s + 2 <= best_s:
            break
        times_key = ("posture times", *key)
        if times_key not in spans:
            try:
                spans[times_key] = _posture_times(read_positions(path))
            except PositionError:
                continue
        common = _covered_s(s, *spans[times_key], offset_s)
        if common > best_s:
            best, best_s = path, common
    return best


def align(s: Session, rec: Recording, offset_s: int = 0, flip: bool = False) -> list[Optional[str]]:
    """Posture for each second of the session, None where there is no reading.

    If two readings fall in the same second, the later one with a posture counts.
    If the session's start is ambiguous (see _starts_ms), the one that gives more
    seconds a posture is used, or the earlier one if they are equal.
    `flip` is for a phone worn screen inward: it swaps LEFT with RIGHT and BACK
    with STOMACH.
    """
    first, times = rec.readings[0].ms, [r.ms for r in rec.readings]

    def place(start_ms: int) -> list[Optional[str]]:
        out: list[Optional[str]] = [None] * len(s.samples)
        for i, r in zip(_seconds(times, first, start_ms, offset_s), rec.readings):
            if 0 <= i < len(out) and r.posture is not None:
                out[i] = FLIPPED.get(r.posture, r.posture) if flip else r.posture
        return out

    return max(map(place, _starts_ms(s)), key=lambda out: len(out) - out.count(None))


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
    left; inclination 0 upright, 90 lying, 180 upside down. `flip` as in align.
    (http://www.proximalbox.com/somnopose/help/export.html)"""
    ax, ay, az = accel
    if flip:
        ax, az = 0.0 - ax, 0.0 - az      # not -ax: atan2 tells -0.0 from 0.0
    return math.degrees(math.atan2(ax, az)), math.degrees(math.atan2(math.hypot(ax, az), ay))


def export_somnopose(rec: Recording, path: Path, offset_s: int = 0, flip: bool = False) -> int:
    """Write the whole position recording as a SomnoPose CSV for OSCAR-SQL
    (Data > Import Somnopose Data) and return the number of rows.

    Timestamps are seconds since 2001-01-01 00:00 UTC, moved by `offset_s` like
    the timeline, so they are in the oximeter's time. Seconds without a sensor
    reading have no row. OSCAR-SQL stops at an empty line, so there is none.

    The file appears in one step, readable by the owner only (mkstemp makes it
    0600). An existing file or symlink at `path` is replaced, never written through.
    """
    path = Path(path)
    n = 0
    fd, tmp = tempfile.mkstemp(prefix=".somnopose-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", newline="", encoding="ascii") as f:
            f.write("Timestamp,Orientation,Inclination\n")
            for r in rec.readings:
                if r.accel is None or not any(r.accel):
                    continue
                orientation, inclination = somnopose_angles(r.accel, flip)
                t = (r.ms + 1000 * offset_s - SOMNOPOSE_EPOCH_MS) / 1000
                f.write(f"{t:.3f},{orientation:.2f},{inclination:.2f}\n")
                n += 1
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
    return n


def somnopose_filename(rec: Recording, offset_s: int = 0) -> str:
    start = datetime.fromtimestamp(rec.readings[0].ms / 1000 + offset_s)
    return f"somnopose_{start:%Y-%m-%d_%H%M%S}.csv"
