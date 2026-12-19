"""Session statistics and file export.

Every measure here is computed from the stored 1 Hz samples. A second with no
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
from typing import Optional

from .store import Session

# Definitions, kept in one place so the report can quote them.
DIP_WINDOW_S = 120        # baseline = mean of the preceding 120 valid, non-dip seconds
DIP_MIN_LEN_S = 10        # a dip must last at least 10 s
PULSE_PRE_S = 30          # pre-dip pulse = mean of the 30 s before the dip
PULSE_POST_S = 30         # look for the pulse peak up to 30 s after the dip ends
PULSE_RISE_BPM = 6        # a rise of at least this much counts as "followed by a pulse rise"
EPISODE_MAX_GAP_S = 600   # dips at most 10 min apart can belong to one episode...
EPISODE_RECOVERY_S = 30   # ...unless SpO2 recovered in between: 30 consecutive valid
EPISODE_RECOVERY_PTS = 1  # seconds within 1 point of the episode's starting level


@dataclass
class Dip:
    """One desaturation: SpO2 at least `drop` points below the rolling baseline
    for at least DIP_MIN_LEN_S consecutive valid seconds. Indexes are sample
    positions (seconds from the start); `end` is exclusive."""
    start: int
    end: int
    baseline: float
    nadir: int
    pulse_before: Optional[float] = None   # mean pulse in the PULSE_PRE_S before
    pulse_peak: Optional[int] = None       # highest pulse from start to end+PULSE_POST_S
    pulse_peak_at: Optional[int] = None

    @property
    def length_s(self) -> int:
        return self.end - self.start

    @property
    def depth(self) -> float:
        return self.baseline - self.nadir

    @property
    def pulse_rise(self) -> Optional[float]:
        if self.pulse_before is None or self.pulse_peak is None:
            return None
        return round(self.pulse_peak - self.pulse_before, 1)

    @property
    def with_pulse_rise(self) -> bool:
        r = self.pulse_rise
        return r is not None and r >= PULSE_RISE_BPM


@dataclass
class Episode:
    """A run of dips without recovery in between, measured from the level
    before the first dip (see find_episodes). `end` is exclusive."""
    start: int
    end: int
    reference: float          # rolling baseline before the first dip
    nadir: int
    dips: int
    below_90_s: int

    @property
    def length_s(self) -> int:
        return self.end - self.start

    @property
    def depth(self) -> float:
        return self.reference - self.nadir


@dataclass
class Stats:
    duration_s: int
    valid_s: int
    spo2_mean: Optional[float]
    spo2_min: Optional[int]
    spo2_max: Optional[int]
    pulse_mean: Optional[float]
    pulse_min: Optional[int]
    pulse_max: Optional[int]
    below_90_s: int
    below_88_s: int
    below_80_s: int
    longest_below_90_s: int
    longest_below_80_s: int
    odi3: Optional[float]      # >=3-point dips per hour of valid recording
    desat_events: int          # number of >=3-point dips
    odi4: Optional[float]
    desat4_events: int
    dips_with_pulse_rise: int  # of the >=3-point dips
    episodes: int              # dips grouped into episodes (see find_episodes)
    multi_dip_episodes: int    # episodes made of 2 or more dips
    deepest_episode: Optional[float]   # points below the pre-episode level
    longest_episode_s: int


def _valid_series(s: Session) -> tuple[list[int], list[int]]:
    """SpO2 and pulse per second, with 0 wherever either value is missing."""
    o2 = [o if (o and p) else 0 for o, p in s.samples]
    pr = [p if (o and p) else 0 for o, p in s.samples]
    return o2, pr


def find_dips(spo2: list[int], drop: int = 3, min_len: int = DIP_MIN_LEN_S,
              window: int = DIP_WINDOW_S) -> list[Dip]:
    """Find desaturations against a rolling baseline.

    The baseline is the MEAN of the previous `window` valid seconds that were
    not themselves part of a dip. A dip is a run of consecutive valid seconds
    at least `drop` points below that baseline, lasting at least `min_len`
    seconds. A second with no reading ends the run. (Don't use the max as the
    baseline: ordinary 1-2 point jitter then looks like a dip.)
    This approximates the usual ODI definition; it is not a clinical score."""
    dips: list[Dip] = []
    hist: deque[int] = deque(maxlen=window)
    total = 0
    run_start = -1
    run_base = 0.0
    run_min = 0

    def close(i: int) -> None:
        if run_start >= 0 and i - run_start >= min_len:
            dips.append(Dip(run_start, i, round(run_base, 1), run_min))

    for i, v in enumerate(spo2):
        if v == 0:
            close(i)
            run_start = -1
            continue
        base = total / len(hist) if hist else v
        if base - v >= drop:
            if run_start < 0:
                run_start, run_base, run_min = i, base, v
            run_min = min(run_min, v)
        else:
            close(i)
            run_start = -1
            if len(hist) == window:
                total -= hist[0]
            hist.append(v)  # baseline only follows non-dip readings
            total += v
    close(len(spo2))
    return dips


def _desaturations(spo2: list[int], drop: int = 3, min_len: int = DIP_MIN_LEN_S,
                   window: int = DIP_WINDOW_S) -> int:
    return len(find_dips(spo2, drop, min_len, window))


def attach_pulse(dips: list[Dip], pulse: list[int]) -> None:
    """Record, for each dip, the mean pulse in the PULSE_PRE_S seconds before it
    and the highest pulse from the dip's start until PULSE_POST_S seconds after
    it ends. Only valid seconds are used; with fewer than 10 valid seconds
    before the dip, the rise is left unknown."""
    for d in dips:
        d.pulse_before = d.pulse_peak = d.pulse_peak_at = None
        before = [p for p in pulse[max(0, d.start - PULSE_PRE_S):d.start] if p]
        after = [(p, i) for i, p in enumerate(pulse[d.start:d.end + PULSE_POST_S], d.start) if p]
        if len(before) >= 10 and after:
            d.pulse_before = round(sum(before) / len(before), 1)
            d.pulse_peak, d.pulse_peak_at = max(after, key=lambda t: (t[0], -t[1]))  # first peak


def runs_below(spo2: list[int], threshold: int) -> list[tuple[int, int]]:
    """Stretches of consecutive valid seconds with SpO2 below `threshold`, as
    (start, end-exclusive). A second with no reading ends a stretch, so the
    longest stretch is never lengthened across a gap."""
    out = []
    start = -1
    for i, v in enumerate(spo2):
        if v and v < threshold:
            if start < 0:
                start = i
        elif start >= 0:
            out.append((start, i))
            start = -1
    if start >= 0:
        out.append((start, len(spo2)))
    return out


def find_episodes(spo2: list[int], dips: list[Dip]) -> list[Episode]:
    """Group dips into episodes, so a stretch where SpO2 settles lower and
    then dips again is measured from where it started.

    Consecutive dips join one episode when the next dip starts at most
    EPISODE_MAX_GAP_S after the previous one ends, and SpO2 did not recover in
    between. Recovered means EPISODE_RECOVERY_S consecutive valid seconds at or
    above the episode's reference minus EPISODE_RECOVERY_PTS; a second with no
    reading breaks such a run. The reference is the rolling baseline of the
    episode's first dip, i.e. the level before the episode began. The episode
    runs from the first dip's start to the last dip's end; its depth is the
    reference minus the lowest valid reading in that span. A single dip is an
    episode of one, with the same depth as the dip. The rolling baseline
    follows a lowered level, so a later dip in a long episode looks shallower
    as a dip than it is from the episode's reference."""

    def recovered(a: int, b: int, ref: float) -> bool:
        run = 0
        for v in spo2[a:b]:
            run = run + 1 if v and v >= ref - EPISODE_RECOVERY_PTS else 0
            if run >= EPISODE_RECOVERY_S:
                return True
        return False

    groups: list[list[Dip]] = []
    for d in dips:
        if groups:
            g = groups[-1]
            if (d.start - g[-1].end <= EPISODE_MAX_GAP_S
                    and not recovered(g[-1].end, d.start, g[0].baseline)):
                g.append(d)
                continue
        groups.append([d])
    out = []
    for g in groups:
        a, b = g[0].start, g[-1].end
        span = [v for v in spo2[a:b] if v]
        out.append(Episode(a, b, g[0].baseline, min(span), len(g),
                           sum(1 for v in span if v < 90)))
    return out


def session_dips(s: Session) -> list[Dip]:
    """The >=3-point dips of a session, with their pulse response."""
    o2, pr = _valid_series(s)
    dips = find_dips(o2)
    attach_pulse(dips, pr)
    return dips


def session_episodes(s: Session) -> list[Episode]:
    o2, _ = _valid_series(s)
    return find_episodes(o2, find_dips(o2))


def compute(s: Session) -> Stats:
    o2_all, pr_all = _valid_series(s)
    o2 = [o for o in o2_all if o]
    pr = [p for p in pr_all if p]
    dips = find_dips(o2_all)
    attach_pulse(dips, pr_all)
    dips4 = find_dips(o2_all, drop=4)
    eps = find_episodes(o2_all, dips)
    hours = len(o2) / 3600

    def per_h(n: int) -> Optional[float]:
        return round(n / hours, 1) if hours >= 0.05 else None

    def longest(th: int) -> int:
        return max((b - a for a, b in runs_below(o2_all, th)), default=0)

    return Stats(
        duration_s=len(s.samples),
        valid_s=len(o2),
        spo2_mean=round(sum(o2) / len(o2), 1) if o2 else None,
        spo2_min=min(o2) if o2 else None,
        spo2_max=max(o2) if o2 else None,
        pulse_mean=round(sum(pr) / len(pr), 1) if pr else None,
        pulse_min=min(pr) if pr else None,
        pulse_max=max(pr) if pr else None,
        below_90_s=sum(1 for o in o2 if o < 90),
        below_88_s=sum(1 for o in o2 if o < 88),
        below_80_s=sum(1 for o in o2 if o < 80),
        longest_below_90_s=longest(90),
        longest_below_80_s=longest(80),
        odi3=per_h(len(dips)),
        desat_events=len(dips),
        odi4=per_h(len(dips4)),
        desat4_events=len(dips4),
        dips_with_pulse_rise=sum(1 for d in dips if d.with_pulse_rise),
        episodes=len(eps),
        multi_dip_episodes=sum(1 for e in eps if e.dips > 1),
        deepest_episode=round(max(e.depth for e in eps), 1) if eps else None,
        longest_episode_s=max((e.length_s for e in eps), default=0),
    )


def fmt_duration(seconds: int) -> str:
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


def export_csv(s: Session, path: Path) -> Path:
    """One row per second. Blank cells mean the oximeter had no reading."""
    path = Path(path)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", "elapsed_s", "spo2_pct", "pulse_bpm"])
        for i, (o, p) in enumerate(s.samples):
            ts = (s.start + timedelta(seconds=i)).isoformat()
            if o and p:
                w.writerow([ts, i, o, p])
            else:
                w.writerow([ts, i, "", ""])
    return path


def export_json(s: Session, path: Path) -> Path:
    path = Path(path)
    doc = {
        "device_id": s.device_id, "model": s.model, "name": s.name, "notes": s.notes,
        "start": s.start.isoformat(), "sample_interval_s": 1,
        "stats": asdict(compute(s)),
        "dips": [dict(asdict(d), length_s=d.length_s, depth=round(d.depth, 1),
                      with_pulse_rise=d.with_pulse_rise) for d in session_dips(s)],
        "episodes": [dict(asdict(e), length_s=e.length_s, depth=round(e.depth, 1))
                     for e in session_episodes(s)],
        "spo2": [o or None for o, p in s.samples],
        "pulse": [p or None for o, p in s.samples],
    }
    path.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    return path


def export_summary_csv(sessions: list[Session], path: Path) -> Path:
    path = Path(path)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", "start", "end", "name", "duration", "valid_s", "spo2_mean",
                    "spo2_min", "pulse_mean", "pulse_min", "pulse_max",
                    "below_90_s", "longest_below_90_s", "below_80_s", "longest_below_80_s",
                    "odi3_per_h", "odi4_per_h", "dips3", "dips3_with_pulse_rise",
                    "episodes", "multi_dip_episodes", "deepest_episode_pts",
                    "longest_episode_s", "notes"])
        for s in sessions:
            st = compute(s)
            w.writerow([s.id, s.start.isoformat(), s.end.isoformat(), s.name,
                        fmt_duration(st.duration_s), st.valid_s, st.spo2_mean,
                        st.spo2_min, st.pulse_mean, st.pulse_min, st.pulse_max,
                        st.below_90_s, st.longest_below_90_s, st.below_80_s,
                        st.longest_below_80_s, st.odi3, st.odi4, st.desat_events,
                        st.dips_with_pulse_rise, st.episodes, st.multi_dip_episodes,
                        st.deepest_episode, st.longest_episode_s, s.notes])
    return path


def default_filename(s: Session, ext: str) -> str:
    return f"oximetry_{s.start:%Y-%m-%d_%H%M}.{ext}"
