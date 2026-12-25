"""High-level operations shared by the CLI and GUI."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Iterable, Optional

from .protocol import CMS50F, TESTED_MODELS, DeviceSession, OximeterError
from .store import ClockSet, Library


UNKNOWN_START_NOTE = ("Start time unknown: the oximeter reported no valid date, "
                      "so the download time was used as the start.")


@dataclass
class DeviceInfo:
    port: str
    model: str
    vendor: str
    device_id: str
    user: str
    sessions: list[DeviceSession]
    read_at: datetime          # PC time just after the sessions were listed

    @property
    def tested(self) -> bool:
        return self.model in TESTED_MODELS

    @property
    def untested_warning(self) -> str:
        return (f"Untested model '{self.model}'. Only {', '.join(sorted(TESTED_MODELS))} "
                "has been verified; check downloaded data carefully.")

    @property
    def key(self) -> str:
        """Identifier used to de-duplicate sessions in the library."""
        return self.device_id or self.model


def read_device(port: Optional[str] = None, debug: bool = False) -> DeviceInfo:
    with CMS50F(port, debug=debug) as d:
        model = d.model()
        return DeviceInfo(port=d.port_name, model=model, vendor=d.vendor(),
                          device_id=d.device_id(), user=d.user(),
                          sessions=d.sessions(), read_at=datetime.now())


# A recording with fewer seconds of readings than this is treated as failed and
# not imported. Seen when the oximeter stops right after starting: the device
# still reports a full length (left over from the previous session) and the
# rest reads back as blank memory, which decodes as "no reading".
MIN_VALID_S = 60


def failed_text(valid_s: int, reported_s: int) -> str:
    from .analysis import fmt_duration
    return (f"Recording failed: only {valid_s} s of readings in the "
            f"{fmt_duration(reported_s)} the oximeter reported. The recording "
            "probably stopped right after it started (for example, lost power). "
            "Not imported.")


@dataclass
class DownloadResult:
    index: int
    library_id: Optional[int]   # None when the recording failed and wasn't imported
    created: bool
    samples: int
    valid_s: int = 0
    failed: bool = False

    @property
    def message(self) -> str:
        return failed_text(self.valid_s, self.samples) if self.failed else ""


def status(info: "DeviceInfo", s: DeviceSession, lib: Library) -> str:
    """'in library', 'failed recording' or 'new', for device lists."""
    if s.start is not None:
        if lib.find(info.key, s.start) is not None:
            return "in library"
        if lib.failed(info.key, s.start) is not None:
            return "failed recording"
    return "new"


def download(info: DeviceInfo, indexes: Iterable[int], lib: Library,
             progress: Optional[Callable[[int, int, int], None]] = None,
             debug: bool = False) -> list[DownloadResult]:
    """Download the given device sessions into the library.

    `info` must still match what's on the device: a new recording replaces the
    old one, so an outdated listing would store it under the wrong start time.
    progress(session_index, samples_so_far, samples_expected)
    """
    listed = {s.index: s for s in info.sessions}
    results = []
    with CMS50F(info.port, debug=debug) as d:
        current = {s.index: s for s in d.sessions()}
        for i in indexes:
            ds = current.get(i)
            if ds is None:
                raise OximeterError(f"The oximeter has no session #{i + 1}.")
            if ds != listed.get(i):
                raise OximeterError("The recordings on the oximeter have changed. Read it again.")
            samples = d.download(
                ds, progress=(lambda n, tot, i=i: progress(i, n, tot)) if progress else None)
            valid = sum(1 for o, _ in samples if o)
            if valid < MIN_VALID_S:
                if ds.start is not None:
                    lib.mark_failed(info.key, ds.start, len(samples), valid)
                results.append(DownloadResult(i, None, False, len(samples), valid, True))
                continue
            if ds.start is not None:
                sid, created = lib.add(info.key, info.model, ds.start, samples)
            else:
                # The oximeter reported no valid start date (e.g. a model without a
                # clock reports year 0). Dedupe on content, and say what we did.
                sid = lib.find_by_samples(info.key, samples)
                created = sid is None
                if created:
                    start = datetime.now().replace(microsecond=0)
                    sid, _ = lib.add(info.key, info.model, start, samples)
                    lib.update(sid, notes=UNKNOWN_START_NOTE)
            results.append(DownloadResult(i, sid, created, len(samples), valid))
    return results


class OximeterChanged(OximeterError):
    """The connected oximeter isn't the one that was read before. Nothing was written."""


def sync_clock(port: Optional[str] = None, lib: Optional[Library] = None,
               expected: Optional[DeviceInfo] = None) -> datetime:
    """Set the oximeter's clock, and note it in `lib` for clock_status.

    With `expected`, raise OximeterChanged instead of writing unless the oximeter still
    matches that reading. The device ID, the model and the recordings must each match,
    because different units, even of different models, can report the same device ID."""
    with CMS50F(port) as d:
        model, device_id, sessions = d.model(), d.device_id(), d.sessions()
        if expected is not None and (device_id, model, sessions) != (
                expected.device_id, expected.model, expected.sessions):
            raise OximeterChanged("The oximeter or its recordings have changed. Read it again.")
        starts = frozenset(s.start for s in sessions if s.start is not None)
        now = datetime.now().replace(microsecond=0)     # last, so the queries don't make it late
        d.sync_clock(now)
    if lib is not None:
        lib.record_clock_set(device_id or model, ClockSet(now, starts))
    return now


# ---------- is the oximeter's clock right? ----------
CLOCK_DRIFT_S = 3                        # report a difference of at least this much
CLOCK_MAX_AGE = timedelta(days=7)        # and a clock set longer ago than this


@dataclass(frozen=True)
class ClockStatus:
    """What the recordings on an oximeter say about its clock.

    The protocol has no known command that reads the current time, so the difference
    can't be measured. A recording can only prove a minimum: its times can't lie in the
    future, nor before the clock was set if it was made after that. A smaller error, or
    one in the other direction, stays unseen; hence the reminder after CLOCK_MAX_AGE.
    """
    drift_s: Optional[int]          # at least this far off, positive = ahead; None = nothing seen
    from_length: bool               # drift_s rests on a reported length, which can be wrong
    last_set: Optional[datetime]    # by this app
    overdue: bool

    @property
    def alert(self) -> str:
        """For the user; empty if there is nothing to say."""
        from .analysis import fmt_duration
        if self.drift_s is None:
            if not self.overdue:
                return ""
            when = (f"was last set from this app on {self.last_set:%Y-%m-%d}" if self.last_set
                    else "has never been set from this app")
            return (f"The oximeter's clock {when}, so it may have drifted. "
                    "Its current time can't be read over USB.")
        off = fmt_duration(abs(self.drift_s))
        if self.drift_s < 0:
            return (f"The oximeter's clock seems at least {off} behind: a recording made after "
                    f"the clock was set on {self.last_set:%Y-%m-%d %H:%M} has an earlier start time. "
                    "The clock may have been reset.")
        if self.from_length:
            return (f"The oximeter's clock seems at least {off} ahead of this computer's: a recording "
                    "ends in the future. If that recording is still running or was cut off, its "
                    "length may be wrong instead.")
        return (f"The oximeter's clock is at least {off} ahead of this computer's: "
                "a recording starts in the future.")


def clock_status(info: DeviceInfo, lib: Library, now: Optional[datetime] = None) -> ClockStatus:
    now = now or datetime.now()
    last = lib.clock_set(info.key)
    starts, ends, behind = [0], [0], [0]
    for s in info.sessions:
        # Recordings from before the clock was set say nothing about it now.
        if s.start is None or last and s.start in last.starts:
            continue
        ahead = int((s.start - info.read_at).total_seconds())
        starts.append(ahead)
        if status(info, s, lib) != "failed recording":   # those have a wrong length
            ends.append(ahead + s.duration_s)
        if last:
            behind.append(int((last.sent_at - s.start).total_seconds()))
    drift, from_length = None, False
    if max(starts) >= CLOCK_DRIFT_S:
        drift = max(starts)
    elif max(behind) >= CLOCK_DRIFT_S:
        drift = -max(behind)
    elif max(ends) >= CLOCK_DRIFT_S:
        drift, from_length = max(ends), True
    # A time after `now` means this PC's clock has been changed since.
    overdue = last is None or not timedelta(0) <= now - last.sent_at <= CLOCK_MAX_AGE
    return ClockStatus(drift, from_length, last.sent_at if last else None, overdue)
