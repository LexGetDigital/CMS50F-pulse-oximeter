"""Plain-text summary for a clinician, to paste into a patient-portal message.

Short labelled lines, no tables: portals often use a proportional font.
Session names and notes are left out, because they may be private.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from . import analysis
from .analysis import Analysis, percent
from .store import Session

LIMITS = (
    "Times and averages count only seconds with a reading, including readings while the sensor "
    "settles after being put on. The oximeter measures oxygen and pulse, not breathing or sleep, "
    "so dips are not apneas and this is not an AHI. A low dip rate does not rule out sleep apnea. "
    "Movement, a loose sensor or poor circulation can affect readings.")


def _time(seconds: int) -> str:
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} h {m:02d} min"
    return f"{m} min {s:02d} s" if m else f"{s} s"


def _date(t: datetime) -> str:
    return f"{t.day} {t:%b %Y}"


def _measures(below_90: int, longest_90: int, at_most_88: int, at_most_80: int,
              longest_80: int, dips3: int, dips4: int, valid: int) -> list[str]:
    """The lines that a single recording and the totals have in common."""
    def rate(n: int) -> str:
        return f" ({n * 3600 / valid:.1f} per hour)" if valid >= analysis.RATE_MIN_S else ""

    def spent(seconds: int, longest: int = 0) -> str:
        if not seconds:
            return "none"
        share = percent(seconds, valid)
        return (f"{_time(seconds)} ({f'{share}%' if share else 'less than 0.1%'})"
                + (f", longest stretch {_time(longest)}" if longest else ""))

    return [f"Below 90%: {spent(below_90, longest_90)}",
            f"88% or lower: {spent(at_most_88)}",
            f"80% or lower: {spent(at_most_80, longest_80)}",
            f"Dips of 3 or more points: {dips3}{rate(dips3)}",
            f"Dips of 4 or more points: {dips4}{rate(dips4)}"]


def _recording(s: Session, a: Analysis) -> list[str]:
    st = a.stats
    lines = [f"{_date(s.start)}, {s.start:%H:%M} to {s.end:%H:%M}"]
    if not st.valid_s:
        return lines + ["No usable readings"]
    lines.append(f"Usable readings: {_time(st.valid_s)} of {_time(st.duration_s)}")
    if st.end_gap_s >= analysis.END_GAP_S:
        last = s.end - timedelta(seconds=st.end_gap_s)
        lines.append(f"No readings after {last:%H:%M}")
    low_at = s.start + timedelta(seconds=st.spo2_min_at)
    lines.append(f"SpO2: average {st.spo2_mean}%, lowest {st.spo2_min}% at {low_at:%H:%M}")
    lines += _measures(st.below_90_s, st.longest_below_90_s, st.at_most_88_s, st.at_most_80_s,
                       st.longest_at_most_80_s, st.dips3, st.dips4, st.valid_s)
    lines.append(f"Pulse: average {st.pulse_mean:.0f}, range {st.pulse_min} to {st.pulse_max}")
    return lines


def _totals(items: list[tuple[Session, Analysis]]) -> list[str]:
    """Pooled over all seconds of all recordings, so a short one weighs less."""
    stats = [a.stats for _, a in items]
    total = lambda field: sum(getattr(st, field) for st in stats)
    longest = lambda field: max(getattr(st, field) for st in stats)
    o2, pulse = [], []
    for s, _ in items:
        for pooled, values in zip((o2, pulse), analysis.valid_series(s)):
            pooled += [v for v in values if v]
    low_s, low = min(((s, a.stats) for s, a in items), key=lambda t: t[1].spo2_min)
    return ["ALL RECORDINGS TOGETHER",
            f"Usable readings: {_time(len(o2))} of {_time(total('duration_s'))}",
            f"SpO2: average {sum(o2) / len(o2):.1f}%, lowest {low.spo2_min}% "
            f"(recording of {_date(low_s.start)}, {low_s.start:%H:%M})",
            *_measures(total("below_90_s"), longest("longest_below_90_s"), total("at_most_88_s"),
                       total("at_most_80_s"), longest("longest_at_most_80_s"),
                       total("dips3"), total("dips4"), len(o2)),
            f"Pulse: average {sum(pulse) / len(pulse):.0f}"]


def report_text(items: list[tuple[Session, Analysis]]) -> str:
    """The report for these recordings, oldest first."""
    if not items:
        return "No recordings."
    items = sorted(items, key=lambda t: t[0].start)
    first, last = _date(items[0][0].start), _date(items[-1][0].start)
    models = ", ".join(sorted({s.model for s, _ in items}))
    blocks = [["OVERNIGHT PULSE OXIMETRY SUMMARY",
               "Home recordings, not a diagnostic sleep study",
               f"Oximeter: {models}, one reading per second",
               f"Recordings: {len(items)}, " + (first if first == last else f"{first} to {last}")]]
    usable = [(s, a) for s, a in items if a.stats.valid_s]
    if len(usable) > 1:
        blocks.append(_totals(usable))
    blocks += [_recording(s, a) for s, a in items]
    blocks.append(["HOW THIS WAS MEASURED", analysis.DIP_DEFINITION + " " + LIMITS])
    return "\n\n".join("\n".join(b) for b in blocks) + "\n"
