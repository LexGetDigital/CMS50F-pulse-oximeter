"""High-level operations shared by the CLI and GUI."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Iterable, Optional

from .protocol import CMS50F, TESTED_MODELS, DeviceSession, OximeterError
from .store import Library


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
                          sessions=d.sessions())


@dataclass
class DownloadResult:
    index: int
    library_id: int
    created: bool
    samples: int


def download(info: DeviceInfo, indexes: Iterable[int], lib: Library,
             progress: Optional[Callable[[int, int, int], None]] = None,
             debug: bool = False) -> list[DownloadResult]:
    """Download the given device sessions into the library.

    progress(session_index, samples_so_far, samples_expected)
    """
    by_index = {s.index: s for s in info.sessions}
    results = []
    with CMS50F(info.port, debug=debug) as d:
        d.model()
        for i in indexes:
            ds = by_index[i]
            samples = d.download(
                i, expected=ds.duration_s,
                progress=(lambda n, tot, i=i: progress(i, n, tot)) if progress else None)
            if not samples:
                raise OximeterError(f"Session {i + 1} came back empty")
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
            results.append(DownloadResult(i, sid, created, len(samples)))
    return results


def sync_clock(port: Optional[str] = None) -> datetime:
    now = datetime.now()
    with CMS50F(port) as d:
        d.sync_clock(now)
    return now
