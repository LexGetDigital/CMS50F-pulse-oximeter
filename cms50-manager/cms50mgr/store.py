"""SQLite-backed library of downloaded oximetry sessions."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import quote

Sample = tuple[int, int]  # (spo2 %, pulse bpm); (0, 0) = no reading


def documents_dir() -> Path:
    """The user's real Documents folder (follows OneDrive redirection)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
            p = os.path.expandvars(winreg.QueryValueEx(k, "Personal")[0])
            if os.path.isdir(p):
                return Path(p)
    except (ImportError, OSError):
        pass
    return Path.home() / "Documents"


def default_library_path() -> Path:
    env = os.environ.get("CMS50_LIBRARY")
    if env:
        return Path(env)
    return documents_dir() / "CMS50 Manager" / "library.db"


@dataclass
class Session:
    id: int
    device_id: str
    model: str
    start: datetime
    samples: list[Sample] = field(repr=False)
    name: str = ""
    notes: str = ""
    downloaded_at: Optional[datetime] = None

    @property
    def end(self) -> datetime:
        return self.start + timedelta(seconds=len(self.samples))

    @property
    def title(self) -> str:
        return self.name or self.start.strftime("%a %d %b %Y %H:%M")


def pack(samples: list[Sample]) -> bytes:
    out = bytearray(len(samples) * 2)
    for i, (s, p) in enumerate(samples):
        out[2 * i] = s & 0xFF
        out[2 * i + 1] = p & 0xFF
    return bytes(out)


def unpack(blob: bytes) -> list[Sample]:
    return [(blob[i], blob[i + 1]) for i in range(0, len(blob) - 1, 2)]


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id     TEXT NOT NULL DEFAULT '',
    model         TEXT NOT NULL DEFAULT '',
    start         TEXT NOT NULL,          -- ISO local time, as set on the oximeter
    duration_s    INTEGER NOT NULL,
    samples       BLOB NOT NULL,          -- 1 Hz, 2 bytes/sample: spo2, pulse
    name          TEXT NOT NULL DEFAULT '',
    notes         TEXT NOT NULL DEFAULT '',
    downloaded_at TEXT NOT NULL,
    UNIQUE (device_id, start)
);
-- Device sessions that were downloaded but not imported because they held
-- (almost) no readings, e.g. the oximeter lost power right after starting.
-- Remembered so the device list doesn't keep offering them as "new".
CREATE TABLE IF NOT EXISTS failed_downloads (
    device_id     TEXT NOT NULL,
    start         TEXT NOT NULL,
    reported_s    INTEGER NOT NULL,       -- length the oximeter reported
    valid_s       INTEGER NOT NULL,       -- seconds with a reading
    checked_at    TEXT NOT NULL,
    PRIMARY KEY (device_id, start)
);
-- Choices made for a session's sleep-position recording. No row = the defaults.
CREATE TABLE IF NOT EXISTS position_links (
    session_id    INTEGER PRIMARY KEY,
    path          TEXT,                   -- chosen by hand; NULL = match by time
    offset_s      INTEGER NOT NULL,       -- added to the position times
    flip          INTEGER NOT NULL        -- 1 = phone worn screen inward (positions.FLIPPED)
);
-- When this app last sent the PC's time to an oximeter. The oximeter's clock can't be read
-- back, so this is the only record of it.
CREATE TABLE IF NOT EXISTS clock_sets (
    device_id     TEXT PRIMARY KEY,
    sent_at       TEXT NOT NULL,          -- ISO local time that was sent
    starts        TEXT NOT NULL           -- start times then on the device, one per line
);
"""


@dataclass(frozen=True)
class ClockSet:
    sent_at: datetime
    starts: frozenset[datetime]           # recordings stamped by the clock as it was before


@dataclass(frozen=True)
class PositionLink:
    path: Optional[Path] = None
    offset_s: int = 0
    flip: bool = False


class Library:
    def __init__(self, path: Optional[Path] = None, read_only: bool = False) -> None:
        """`read_only` opens an existing library so that SQLite itself refuses
        every write; nothing is created or migrated."""
        self.path = Path(path) if path else default_library_path()
        if read_only:
            p = self.path.resolve().as_posix()
            uri = "file://" + quote(p if p.startswith("/") else "/" + p, safe="/:") + "?mode=ro"
            self.db = sqlite3.connect(uri, uri=True, check_same_thread=False)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def _row(self, r) -> Session:
        return Session(id=r[0], device_id=r[1], model=r[2],
                       start=datetime.fromisoformat(r[3]), samples=unpack(r[5]),
                       name=r[6], notes=r[7],
                       downloaded_at=datetime.fromisoformat(r[8]))

    _COLS = "id, device_id, model, start, duration_s, samples, name, notes, downloaded_at"

    def list(self) -> list[Session]:
        rows = self.db.execute(f"SELECT {self._COLS} FROM sessions ORDER BY start DESC")
        return [self._row(r) for r in rows]

    def starts(self) -> list[tuple[int, datetime]]:
        """(id, start) of every session, newest first, without loading samples."""
        return [(i, datetime.fromisoformat(t)) for i, t in
                self.db.execute("SELECT id, start FROM sessions ORDER BY start DESC")]

    def get(self, sid: int) -> Session:
        r = self.db.execute(f"SELECT {self._COLS} FROM sessions WHERE id=?", (sid,)).fetchone()
        if not r:
            raise KeyError(f"No session with id {sid}")
        return self._row(r)

    def find(self, device_id: str, start: datetime) -> Optional[int]:
        r = self.db.execute(
            "SELECT id FROM sessions WHERE device_id=? AND start=?",
            (device_id, start.isoformat())).fetchone()
        return r[0] if r else None

    def find_by_samples(self, device_id: str, samples: list[Sample]) -> Optional[int]:
        """Find a session from this device with byte-identical samples. Used when
        the oximeter reports no start date, so (device_id, start) can't dedupe."""
        blob = pack(samples)
        for sid, data in self.db.execute(
                "SELECT id, samples FROM sessions WHERE device_id=? AND duration_s=?",
                (device_id, len(samples))):
            if bytes(data) == blob:
                return sid
        return None

    def add(self, device_id: str, model: str, start: datetime,
            samples: list[Sample]) -> tuple[int, bool]:
        """Store a session. Returns (id, created); duplicates are not re-added."""
        existing = self.find(device_id, start)
        if existing is not None:
            return existing, False
        cur = self.db.execute(
            "INSERT INTO sessions (device_id, model, start, duration_s, samples, downloaded_at)"
            " VALUES (?,?,?,?,?,?)",
            (device_id, model, start.isoformat(), len(samples), pack(samples),
             datetime.now().isoformat(timespec="seconds")))
        self.db.commit()
        return cur.lastrowid, True

    def update(self, sid: int, name: Optional[str] = None, notes: Optional[str] = None) -> None:
        if name is not None:
            self.db.execute("UPDATE sessions SET name=? WHERE id=?", (name, sid))
        if notes is not None:
            self.db.execute("UPDATE sessions SET notes=? WHERE id=?", (notes, sid))
        self.db.commit()

    def mark_failed(self, device_id: str, start: datetime,
                    reported_s: int, valid_s: int) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO failed_downloads"
            " (device_id, start, reported_s, valid_s, checked_at) VALUES (?,?,?,?,?)",
            (device_id, start.isoformat(), reported_s, valid_s,
             datetime.now().isoformat(timespec="seconds")))
        self.db.commit()

    def failed(self, device_id: str, start: datetime) -> Optional[int]:
        """Valid seconds of a device session already rejected as failed, else None."""
        r = self.db.execute(
            "SELECT valid_s FROM failed_downloads WHERE device_id=? AND start=?",
            (device_id, start.isoformat())).fetchone()
        return r[0] if r else None

    def delete(self, sid: int) -> None:
        self.db.execute("DELETE FROM sessions WHERE id=?", (sid,))
        self.db.execute("DELETE FROM position_links WHERE session_id=?", (sid,))
        self.db.commit()

    def position_link(self, sid: int) -> PositionLink:
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='position_links'").fetchone():
            return PositionLink()     # an older library, opened read-only
        r = self.db.execute("SELECT path, offset_s, flip FROM position_links WHERE session_id=?",
                            (sid,)).fetchone()
        return PositionLink(Path(r[0]) if r[0] else None, r[1], bool(r[2])) if r else PositionLink()

    def set_position_link(self, sid: int, link: PositionLink) -> None:
        self.db.execute("INSERT OR REPLACE INTO position_links VALUES (?,?,?,?)",
                        (sid, str(link.path) if link.path else None, link.offset_s, int(link.flip)))
        self.db.commit()

    def clock_set(self, device_id: str) -> Optional[ClockSet]:
        """The last time this app set the oximeter's clock, if it ever did."""
        r = self.db.execute("SELECT sent_at, starts FROM clock_sets WHERE device_id=?",
                            (device_id,)).fetchone()
        return ClockSet(datetime.fromisoformat(r[0]),
                        frozenset(map(datetime.fromisoformat, r[1].split()))) if r else None

    def record_clock_set(self, device_id: str, clock: ClockSet) -> None:
        self.db.execute("INSERT OR REPLACE INTO clock_sets VALUES (?,?,?)",
                        (device_id, clock.sent_at.isoformat(),
                         "\n".join(t.isoformat() for t in sorted(clock.starts))))
        self.db.commit()
