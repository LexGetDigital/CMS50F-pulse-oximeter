"""A simulated CMS50F and synthetic recordings for the tests."""

import random

from cms50mgr import protocol


def encode(ptype: int, values: list[int]) -> bytes:
    """Build a device->host packet: type, msb byte, then 7-bit payload bytes."""
    length = protocol.PACKET_LENGTHS[ptype]
    vals = (values + [0] * length)[:length - 2]
    msb = 0
    for k, v in enumerate(vals):
        if v & 0x80:
            msb |= 1 << k
    return bytes([ptype, 0x80 | msb] + [0x80 | (v & 0x7F) for v in vals])


class Clock:
    """Stands in for the time module, so timeouts pass without waiting."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeOximeter:
    """Minimal stand-in for serial.Serial that answers like a CMS50F."""

    def __init__(self, sessions):
        self.sessions = sessions  # list of (datetime, [(spo2, pulse)])
        self.model = b"CMS50F"
        self.silent = False       # True: switched off, never answers
        self.mangle = {}          # command -> function applied to its reply bytes
        self.rnd = random.Random(1)
        self.clock = Clock()
        self.out = bytearray()

    def reset_input_buffer(self):
        self.out.clear()

    def close(self):
        pass

    def write(self, pkt):
        if self.silent:
            return
        before = len(self.out)
        self._reply(pkt[2], pkt[4] & 0x7F)
        if pkt[2] in self.mangle:
            self.out[before:] = self.mangle[pkt[2]](bytes(self.out[before:]))

    def _reply(self, cmd, idx):
        if cmd == protocol.CMD_HELLO1 or cmd == protocol.CMD_HELLO2:
            self.out += bytes([0x0C, 0x80])
        elif cmd == protocol.CMD_MODEL:
            self.out += encode(0x02, [0] + list(self.model.ljust(6)))
            self.out += encode(0x02, [1] + list(b"      "))
        elif cmd == protocol.CMD_VENDOR:
            self.out += encode(0x03, list(b"CONTEC"))
        elif cmd == protocol.CMD_DEVICE_ID:
            self.out += encode(0x04, list(b"0000108"))
        elif cmd == protocol.CMD_USER_INFO:
            self.out += encode(0x05, [0, 0] + list(b"user  "))
        elif cmd == protocol.CMD_SESSION_COUNT:
            self.out += encode(0x0A, [0, len(self.sessions)])
        elif cmd == protocol.CMD_SESSION_DURATION:
            n = len(self.sessions[idx][1]) * 2
            self.out += encode(0x08, [0, 0, n & 0xFF, (n >> 8) & 0xFF, n >> 16])
        elif cmd == protocol.CMD_SESSION_TIME:
            t = self.sessions[idx][0]
            if t is None:  # a model without a clock: date and time all zero
                self.out += encode(0x07, [0, 0, 0, 0, 0, 0])
                self.out += encode(0x12, [0, 0, 0, 0, 0])
            else:
                self.out += encode(0x07, [0, 0, t.year // 100, t.year % 100, t.month, t.day])
                self.out += encode(0x12, [0, 0, t.hour, t.minute, t.second])
        elif cmd == protocol.CMD_SESSION_DATA:
            data = list(self.sessions[idx][1])
            while len(data) % 3:
                data.append((0x7F, 0xFF))
            for i in range(0, len(data), 3):
                vals = []
                for o, p in data[i:i + 3]:
                    vals += [o, p]
                self.out += encode(0x0F, vals)

    def read(self, n):
        if not self.out:
            self.clock.sleep(0.05)   # a serial read that times out
            return b""
        k = self.rnd.randint(1, min(n, 200))  # deliver in ragged chunks
        chunk, self.out[:] = bytes(self.out[:k]), self.out[k:]
        return chunk


def make_session(seconds):
    rnd = random.Random(seconds)
    out = []
    for i in range(seconds):
        if 100 <= i < 110:
            out.append((0x7F, 0xFF))  # finger out
        else:
            out.append((rnd.randint(88, 99), rnd.randint(50, 200)))  # pulse >127 tests msb
    return out
