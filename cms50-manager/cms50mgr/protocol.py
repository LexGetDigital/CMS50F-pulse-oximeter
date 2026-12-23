"""Serial protocol for Contec CMS50F (firmware 3.7+) pulse oximeters.

Wire format (115200 8N1):
  * Host -> device: 9-byte command  7D 81 <cmd> <a1> <a2> 80 80 80 80
    Every byte after the first has bit 7 set; arguments ride in the low 7 bits.
  * Device -> host: packets that start with a type byte (< 0x20, bit 7 clear)
    followed by a fixed number of payload bytes that all have bit 7 set.
    For multi-byte values, payload byte 1 carries the stripped high bits of
    the bytes that follow it (bit n -> payload byte n+2).
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Iterator, Optional

import serial
import serial.tools.list_ports

# Models confirmed working end-to-end on real hardware. Anything else that
# answers this protocol may work, but is reported to the user as untested.
TESTED_MODELS = {"CMS50F"}

VENDOR_ID = 0x10C4   # Silicon Labs CP210x bridge used by the CMS50F
PRODUCT_ID = 0xEA60
BAUD = 115200
SILENCE_S = 2.0      # a download has no end marker; this much silence ends it

# Commands
CMD_HELLO1 = 0xA7
CMD_HELLO2 = 0xA2
CMD_SESSION_COUNT = 0xA3
CMD_SESSION_DURATION = 0xA4
CMD_SESSION_TIME = 0xA5
CMD_SESSION_DATA = 0xA6
CMD_MODEL = 0xA8
CMD_VENDOR = 0xA9
CMD_DEVICE_ID = 0xAA
CMD_USER_INFO = 0xAB
CMD_SET_TIME = 0xB1
CMD_SET_DATE = 0xB2

# Packet length (including type byte) indexed by type & 0x1F; 0 = unknown.
PACKET_LENGTHS = [0, 0, 9, 9, 9, 9, 4, 8, 8, 6, 4, 4, 2, 0, 3, 8,
                  3, 9, 8, 9, 9, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]

PKT_MODEL = 0x02
PKT_VENDOR = 0x03
PKT_DEVICE_ID = 0x04
PKT_USER = 0x05
PKT_SESSION_DATE = 0x07
PKT_SESSION_DURATION = 0x08
PKT_SESSION_COUNT = 0x0A
PKT_SESSION_DATA = 0x0F
PKT_SESSION_TIME = 0x12

INVALID = 0  # value stored for samples where the finger was out / no reading


class OximeterError(Exception):
    pass


@dataclass
class Packet:
    type: int
    raw: bytes       # payload with bit 7 stripped (7-bit values)
    full: bytes      # payload with high bits restored from the msb byte

    def text(self, start: int, end: Optional[int] = None) -> str:
        return bytes(self.raw[start:end]).decode("ascii", "replace").strip(" \x00")


@dataclass
class DeviceSession:
    index: int
    start: Optional[datetime]
    duration_s: int


def find_ports() -> list[tuple[str, str, bool]]:
    """Return (device, description, looks_like_cms50f) for every serial port."""
    out = []
    for p in serial.tools.list_ports.comports():
        match = p.vid == VENDOR_ID and p.pid == PRODUCT_ID
        out.append((p.device, p.description or "", match))
    out.sort(key=lambda t: (not t[2], t[0]))
    return out


def autodetect_port() -> Optional[str]:
    for dev, _desc, match in find_ports():
        if match:
            return dev
    return None


class PacketReader:
    """Splits a byte stream into packets, resyncing on garbage."""

    def __init__(self) -> None:
        self.buf = bytearray()

    def feed(self, data: bytes) -> list[Packet]:
        """Add bytes; return every complete packet now available."""
        self.buf.extend(data)
        out: list[Packet] = []
        i = 0
        n = len(self.buf)
        while i < n:
            t = self.buf[i]
            length = PACKET_LENGTHS[t & 0x1F] if t < 0x20 else 0
            if length == 0:
                i += 1
                continue
            body = self.buf[i + 1:min(i + length, n)]
            if any(b < 0x80 for b in body):
                # A type byte inside what should be payload: we're out of sync.
                i += 1
                continue
            if i + length > n:
                break  # looks valid so far; wait for the rest
            raw = bytes(b & 0x7F for b in body)
            full = bytearray(raw)
            if len(raw) > 1:
                msb = raw[0]
                for k in range(1, len(raw)):
                    if msb & (1 << (k - 1)):
                        full[k] |= 0x80
            out.append(Packet(t, raw, bytes(full)))
            i += length
        del self.buf[:i]
        return out


class CMS50F:
    def __init__(self, port: Optional[str] = None, debug: bool = False) -> None:
        self.port_name = port or autodetect_port()
        if not self.port_name:
            raise OximeterError("No CMS50F found. Is it plugged in (CP210x USB serial)?")
        self.debug = debug
        self.ser: Optional[serial.Serial] = None
        self.reader = PacketReader()
        self.pending: deque[Packet] = deque()
        self._model: Optional[str] = None

    # ---------- connection ----------
    def open(self) -> "CMS50F":
        try:
            self.ser = serial.Serial(self.port_name, BAUD, timeout=0.05)
        except serial.SerialException as e:
            raise OximeterError(f"Could not open {self.port_name}: {e}") from e
        self.ser.reset_input_buffer()
        self.pending.clear()
        self.hello()
        return self

    def close(self) -> None:
        if self.ser:
            self.ser.close()
            self.ser = None

    def __enter__(self) -> "CMS50F":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    # ---------- low level ----------
    def send(self, cmd: int, a1: int = 0, a2: int = 0, extra: bytes = b"") -> None:
        pkt = bytearray([0x7D, 0x81, 0x80 | (cmd & 0x7F), 0x80 | (a1 & 0x7F),
                         0x80 | (a2 & 0x7F), 0x80, 0x80, 0x80, 0x80])
        for k, b in enumerate(extra):
            pkt[3 + k] = 0x80 | (b & 0x7F)
        if self.debug:
            print("TX", pkt.hex(" "))
        assert self.ser is not None
        self.ser.write(pkt)

    def read_packets(self, timeout: float) -> Iterator[Packet]:
        """Yield packets until `timeout` seconds pass with no new data."""
        assert self.ser is not None
        last = time.monotonic()
        while True:
            while self.pending:
                yield self.pending.popleft()
            if time.monotonic() - last >= timeout:
                return
            data = self.ser.read(4096)
            if not data:
                continue
            last = time.monotonic()
            for p in self.reader.feed(data):
                if self.debug and p.type != PKT_SESSION_DATA:
                    print("RX", hex(p.type), p.full.hex(" "))
                self.pending.append(p)

    def query(self, cmd: int, want: set[int], a1: int = 0, a2: int = 0,
              count: int = 1, timeout: float = 1.0) -> list[Packet]:
        """Send a command and collect `count` packets whose type is in `want`."""
        self.send(cmd, a1, a2)
        got: list[Packet] = []
        deadline = time.monotonic() + timeout
        for p in self.read_packets(timeout):
            if p.type in want:
                got.append(p)
                if len(got) >= count:
                    break
            if time.monotonic() > deadline:
                break
        return got

    def drain(self, quiet: float = 0.15) -> None:
        for _ in self.read_packets(quiet):
            pass

    # ---------- commands ----------
    def hello(self) -> None:
        self.send(CMD_HELLO1)
        time.sleep(0.1)
        self.send(CMD_HELLO2)
        self.drain()

    def model(self) -> str:
        if self._model is None:
            pkts = self.query(CMD_MODEL, {PKT_MODEL}, count=2)
            if not pkts:
                raise OximeterError(
                    f"The USB cable is connected ({self.port_name}), but the oximeter "
                    "isn't answering. Switch the oximeter on and try again.")
            self._model = "".join(p.text(2) for p in pkts).replace(" ", "") or "unknown"
        return self._model

    def vendor(self) -> str:
        p = self.query(CMD_VENDOR, {PKT_VENDOR})
        return p[0].text(1, 7) if p else ""

    def device_id(self) -> str:
        p = self.query(CMD_DEVICE_ID, {PKT_DEVICE_ID})
        return bytes(p[0].full[1:8]).decode("ascii", "replace").strip() if p else ""

    def user(self) -> str:
        p = self.query(CMD_USER_INFO, {PKT_USER})
        return p[0].text(2) if p else ""

    def session_count(self) -> int:
        p = self.query(CMD_SESSION_COUNT, {PKT_SESSION_COUNT})
        if not p:
            raise OximeterError("No reply to session-count request")
        return p[0].full[2]

    def session_start(self, index: int) -> Optional[datetime]:
        """Start time by the oximeter's clock, or None if it reported an invalid
        date (a model without a clock reports year 0)."""
        pkts = self.query(CMD_SESSION_TIME, {PKT_SESSION_DATE, PKT_SESSION_TIME},
                          a2=index, count=2)
        d = t = None
        for p in pkts:
            f = p.full
            if p.type == PKT_SESSION_DATE:
                d = (f[3] * 100 + f[4], f[5], f[6])
            else:
                t = (f[3], f[4], f[5])
        if d is None or t is None:
            raise OximeterError(f"No start time reply for session {index + 1}. Try again.")
        try:
            return datetime(*d, *t)
        except ValueError:
            return None

    def session_duration(self, index: int) -> int:
        """Length in seconds. The oximeter reports it in half seconds."""
        p = self.query(CMD_SESSION_DURATION, {PKT_SESSION_DURATION}, a2=index)
        if not p:
            raise OximeterError(f"No duration reply for session {index + 1}. Try again.")
        f = p[0].full
        return (f[3] | (f[4] << 8) | (f[5] << 16)) // 2

    def sessions(self) -> list[DeviceSession]:
        self.model()
        return [DeviceSession(i, self.session_start(i), self.session_duration(i))
                for i in range(self.session_count())]

    def download(self, session: DeviceSession,
                 progress: Optional[Callable[[int, int], None]] = None) -> list[tuple[int, int]]:
        """Download one stored session as a list of (spo2, pulse), 1 per second.

        Seconds without a reading become (0, 0). Raises OximeterError unless
        exactly the reported number of seconds arrives: a lost packet would
        shift every later reading in time.
        """
        expected = session.duration_s
        self.hello()
        self.pending.clear()
        self.send(CMD_SESSION_DATA, 0, session.index)
        samples: list[tuple[int, int]] = []
        assert self.ser is not None
        # Wait up to 5 s for the first data, then stop after SILENCE_S of silence.
        deadline = time.monotonic() + 5.0
        last_data = None
        while True:
            now = time.monotonic()
            if last_data is None and now > deadline:
                raise OximeterError("Oximeter never started sending session data")
            if last_data is not None and now - last_data > SILENCE_S:
                break
            chunk = self.ser.read(4096)
            if not chunk:
                continue
            before = len(samples)
            for p in self.reader.feed(chunk):
                f = p.full
                if p.type == PKT_SESSION_DATA:
                    for k in (1, 3, 5):
                        spo2, pulse = f[k], f[k + 1]
                        ok = pulse != 0xFF and 0 < spo2 <= 100 and pulse > 0
                        samples.append((spo2, pulse) if ok else (INVALID, INVALID))
            if len(samples) != before:
                last_data = time.monotonic()
                if progress:
                    progress(len(samples), expected)
        if 0 < len(samples) - expected < 3:
            samples = samples[:expected]  # final packet is padded to 3 samples
        if len(samples) != expected:
            raise OximeterError(f"Incomplete transfer: got {len(samples)} of {expected} seconds. "
                                "Nothing was saved; try again.")
        return samples

    def sync_clock(self, now: datetime) -> None:
        self.model()   # raises if the oximeter isn't answering
        wd = now.isoweekday() % 7
        self.send(CMD_SET_DATE, extra=bytes([now.year // 100, now.year % 100,
                                             now.month, now.day, wd]))
        self.drain(0.3)
        self.send(CMD_SET_TIME, extra=bytes([now.hour, now.minute, now.second]))
        self.drain(0.3)
