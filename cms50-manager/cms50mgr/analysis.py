"""Session statistics and file export.

Every measure is computed from the stored 1 Hz samples. A second with no
reading (stored as (0, 0)) is never filled in; how each measure treats such
gaps is stated in its docstring.
"""

from __future__ import annotations

import csv
import json
from collections import deque
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path
from statistics import median_low
from typing import Callable, Optional

from .store import Session

# Dip definition (see find_dips). Times are seconds, depths are SpO2 points.
DIP_DROP = 3              # a dip reaches at least this far below the baseline...
DIP_LOW_S = 5             # ...for at least this many seconds in total
BASELINE_S = 120          # baseline = median of this many earlier non-dip readings,
BASELINE_LAG_S = 10       # leaving out the newest, which may already be falling
BASELINE_MIN_S = 30       # with fewer readings than this there is no baseline yet
RECOVERY_PTS = 1          # recovered = within this of the baseline...
RECOVERY_S = 3            # ...for this many consecutive seconds
DIP_MAX_S = 180           # stop waiting for recovery after this long
PULSE_PRE_S = 30          # pulse before a dip = mean over this long before it
PULSE_POST_S = 30         # look for the pulse peak up to this long after the lowest point
PULSE_RISE_BPM = 6        # a rise of at least this much counts as a pulse rise
RATE_MIN_S = 3600         # no per-hour rates from less than an hour of readings
END_GAP_S = 600           # point out a recording whose last readings end this early

DIP_DEFINITION = (
    f"A dip is a fall in SpO2 to {DIP_DROP} or more points below the median of the previous "
    f"{BASELINE_S // 60} minutes, with at least {DIP_LOW_S} seconds at that depth. "
    "Dips per hour (ODI) are per hour of usable readings, not per hour of sleep.")


@dataclass
class Dip:
    """One fall in SpO2 (see find_dips). Positions are seconds from the start
    of the recording; `end` is exclusive."""
    start: int                # first second below baseline - RECOVERY_PTS
    end: int
    baseline: int
    nadir: int                # lowest reading...
    nadir_at: int             # ...and when it was first reached
    recovered: bool           # False: cut off by a gap, another fall, or DIP_MAX_S
    pulse_before: Optional[float] = None
    pulse_peak: Optional[int] = None
    pulse_peak_at: Optional[int] = None

    @property
    def length_s(self) -> int:
        return self.end - self.start

    @property
    def depth(self) -> int:
        return self.baseline - self.nadir

    @property
    def pulse_rise(self) -> Optional[float]:
        if self.pulse_before is None:
            return None
        return self.pulse_peak - self.pulse_before

    @property
    def with_pulse_rise(self) -> bool:
        return self.pulse_rise is not None and self.pulse_rise >= PULSE_RISE_BPM


@dataclass
class Stats:
    duration_s: int
    valid_s: int                      # seconds with a reading
    end_gap_s: int                    # seconds without a reading at the very end
    spo2_mean: Optional[float]
    spo2_min: Optional[int]
    spo2_min_at: Optional[int]        # when the lowest reading was first reached
    pulse_mean: Optional[float]
    pulse_min: Optional[int]
    pulse_max: Optional[int]
    below_90_s: int                   # below 90%
    longest_below_90_s: int
    at_most_88_s: int                 # 88% or lower
    at_most_80_s: int                 # 80% or lower
    longest_at_most_80_s: int
    dips3: int                        # all dips (3 points or more)
    dips4: int                        # those 4 points or deeper
    odi3: Optional[float]             # dips per hour of valid recording
    odi4: Optional[float]
    dips_with_pulse_rise: int


@dataclass
class Analysis:
    stats: Stats
    dips: list[Dip]


def valid_series(s: Session) -> tuple[list[int], list[int]]:
    """SpO2 and pulse per second, with 0 wherever either value is missing."""
    o2 = [o if (o and p) else 0 for o, p in s.samples]
    pr = [p if (o and p) else 0 for o, p in s.samples]
    return o2, pr


def runs(values: list[int], test: Callable[[int], bool]) -> list[tuple[int, int]]:
    """Stretches of consecutive seconds that pass `test`, as (start, end-exclusive)."""
    out = []
    start = -1
    for i, v in enumerate(values):
        if test(v):
            if start < 0:
                start = i
        elif start >= 0:
            out.append((start, i))
            start = -1
    if start >= 0:
        out.append((start, len(values)))
    return out


def gaps(spo2: list[int]) -> list[tuple[int, int]]:
    """Stretches without a reading."""
    return runs(spo2, lambda v: v == 0)


def find_dips(spo2: list[int]) -> list[Dip]:
    """Find falls in SpO2 that reach DIP_DROP points below the baseline.

    Baseline: the median of the last BASELINE_S valid readings outside dips,
    leaving out the newest BASELINE_LAG_S. It stays fixed during a dip.
    Start: the second after SpO2 was last within RECOVERY_PTS of the baseline.
    A missing second in between means the fall wasn't recorded, so low
    readings straight after a gap are not counted as a dip.
    End: the first of
      * recovery: RECOVERY_S consecutive seconds within RECOVERY_PTS of baseline
      * a second with no reading
      * a new fall: SpO2 rose DIP_DROP points from the lowest reading and then
        fell DIP_DROP again. The next dip starts at the peak between them and
        keeps the baseline, so repeated dips are measured from the level
        before the first one.
      * DIP_MAX_S after first reaching DIP_DROP. The dip then ends at its last
        reading that low, and the baseline restarts from the latest readings,
        so it adapts to a lasting change of level.
    A dip counts if it spent at least DIP_LOW_S seconds in total at DIP_DROP or
    more below the baseline, counted between its own start and end. Dips don't
    overlap, so no second counts toward two of them.

    There is no standard algorithm for this; it is this app's own definition.
    """
    dips: list[Dip] = []
    history: deque[int] = deque(maxlen=BASELINE_S + BASELINE_LAG_S)
    anchor = -1            # last second near the baseline, -1 if unknown
    i, n = 0, len(spo2)
    while i < n:
        v = spo2[i]
        if not v:
            anchor = -1
            i += 1
            continue
        if len(history) < BASELINE_MIN_S + BASELINE_LAG_S:
            history.append(v)
            i += 1
            continue
        base = median_low(list(history)[:-BASELINE_LAG_S])
        if v >= base - RECOVERY_PTS:
            anchor = i
        if v > base - DIP_DROP or anchor < 0:
            history.append(v)
            i += 1
            continue

        # SpO2 reached the drop: follow it to its end.
        nadir, nadir_at = v, i
        peak, peak_at = v, i       # highest reading since the nadir
        near_s = 0
        end, reason = n, "end of recording"
        for j in range(i, n):
            v = spo2[j]
            if not v:
                end, reason = j, "gap"
                break
            if j - i >= DIP_MAX_S:
                end, reason = j, "timeout"
                break
            if peak - nadir >= DIP_DROP and peak - v >= DIP_DROP:
                end, reason = peak_at + 1, "new fall"
                break
            if v < nadir:
                nadir, nadir_at = v, j
                peak, peak_at = v, j
            elif v >= peak:
                peak, peak_at = v, j
            near_s = near_s + 1 if v >= base - RECOVERY_PTS else 0
            if near_s == RECOVERY_S:
                end, reason = j - RECOVERY_S + 1, "recovery"
                break
        start, dip_end = anchor + 1, end
        if reason == "timeout":
            while spo2[dip_end - 1] > base - DIP_DROP:
                dip_end -= 1
        # Count only now: a new fall moves the end back to the peak, and the
        # low seconds after it belong to the next dip.
        if sum(v <= base - DIP_DROP for v in spo2[start:dip_end]) >= DIP_LOW_S:
            dips.append(Dip(start, dip_end, base, nadir, nadir_at, reason == "recovery"))
        elif reason == "recovery":
            history.extend(spo2[i:end])
        if reason == "timeout":
            history.clear()
            history.extend(spo2[end - BASELINE_MIN_S - BASELINE_LAG_S:end])
            anchor = -1
        elif reason == "new fall":
            anchor = peak_at
        i = max(end, i + 1)
    return dips


def attach_pulse(dips: list[Dip], pulse: list[int]) -> None:
    """Record, for each dip, the mean pulse in the PULSE_PRE_S seconds before it
    and the highest pulse within PULSE_POST_S seconds from its lowest reading.
    Only valid seconds are used; with fewer than 10 before the dip, the
    response is left unknown."""
    for d in dips:
        before = [p for p in pulse[max(0, d.start - PULSE_PRE_S):d.start] if p]
        if len(before) < 10:
            continue
        after = pulse[d.nadir_at:d.nadir_at + PULSE_POST_S + 1]
        d.pulse_before = sum(before) / len(before)
        d.pulse_peak = max(after)
        d.pulse_peak_at = d.nadir_at + after.index(d.pulse_peak)


def analyze(s: Session) -> Analysis:
    """All statistics and dips of a session. Times and means count only seconds
    with a reading, and a second without one ends a "longest" stretch."""
    o2_all, pr_all = valid_series(s)
    o2 = [o for o in o2_all if o]
    pr = [p for p in pr_all if p]
    dips = find_dips(o2_all)
    attach_pulse(dips, pr_all)
    dips4 = sum(1 for d in dips if d.depth >= 4)
    end_gap = next((k for k, o in enumerate(reversed(o2_all)) if o), len(o2_all))

    def longest(limit: int) -> int:
        return max((b - a for a, b in runs(o2_all, lambda v: 0 < v <= limit)), default=0)

    def per_hour(n: int) -> Optional[float]:
        return round(n * 3600 / len(o2), 1) if len(o2) >= RATE_MIN_S else None

    return Analysis(Stats(
        duration_s=len(s.samples),
        valid_s=len(o2),
        end_gap_s=end_gap,
        spo2_mean=round(sum(o2) / len(o2), 1) if o2 else None,
        spo2_min=min(o2) if o2 else None,
        spo2_min_at=o2_all.index(min(o2)) if o2 else None,
        pulse_mean=round(sum(pr) / len(pr), 1) if pr else None,
        pulse_min=min(pr) if pr else None,
        pulse_max=max(pr) if pr else None,
        below_90_s=sum(1 for o in o2 if o < 90),
        longest_below_90_s=longest(89),
        at_most_88_s=sum(1 for o in o2 if o <= 88),
        at_most_80_s=sum(1 for o in o2 if o <= 80),
        longest_at_most_80_s=longest(80),
        dips3=len(dips),
        dips4=dips4,
        odi3=per_hour(len(dips)),
        odi4=per_hour(dips4),
        dips_with_pulse_rise=sum(1 for d in dips if d.with_pulse_rise),
    ), dips)


def fmt_duration(seconds: int) -> str:
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


def percent(part: int, whole: int) -> float:
    return round(100 * part / whole, 1) if whole else 0.0


def export_csv(s: Session, path: Path) -> Path:
    """One row per second. Blank cells mean the oximeter had no reading."""
    path = Path(path)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", "elapsed_s", "spo2_pct", "pulse_bpm"])
        for i, (o, p) in enumerate(zip(*valid_series(s))):
            ts = (s.start + timedelta(seconds=i)).isoformat()
            w.writerow([ts, i, o or "", p or ""])
    return path


def export_json(s: Session, path: Path) -> Path:
    path = Path(path)
    a = analyze(s)
    o2, pr = valid_series(s)
    doc = {
        "device_id": s.device_id, "model": s.model, "name": s.name, "notes": s.notes,
        "start": s.start.isoformat(), "sample_interval_s": 1,
        "dip_definition": DIP_DEFINITION,
        "stats": asdict(a.stats),
        "dips": [dict(asdict(d), length_s=d.length_s, depth=d.depth,
                      with_pulse_rise=d.with_pulse_rise) for d in a.dips],
        "spo2": [o or None for o in o2],
        "pulse": [p or None for p in pr],
    }
    path.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    return path


def export_summary_csv(sessions: list[Session], path: Path) -> Path:
    """One row per session: identification, then every field of Stats."""
    path = Path(path)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = None
        for s in sessions:
            st = analyze(s).stats
            row = {"id": s.id, "start": s.start.isoformat(), "end": s.end.isoformat(),
                   "name": s.name, **asdict(st),
                   "valid_pct": percent(st.valid_s, st.duration_s),
                   "below_90_pct": percent(st.below_90_s, st.valid_s), "notes": s.notes}
            if w is None:
                w = csv.DictWriter(f, row.keys())
                w.writeheader()
            w.writerow(row)
    return path


def default_filename(s: Session, ext: str) -> str:
    return f"oximetry_{s.start:%Y-%m-%d_%H%M}.{ext}"
