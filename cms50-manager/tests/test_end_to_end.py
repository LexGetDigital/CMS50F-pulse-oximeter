"""Exercise protocol -> library -> export against a simulated CMS50F."""

import csv
import random
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from cms50mgr import analysis, protocol, service
from cms50mgr.store import Library


def encode(ptype: int, values: list[int]) -> bytes:
    """Build a device->host packet: type, msb byte, then 7-bit payload bytes."""
    length = protocol.PACKET_LENGTHS[ptype]
    vals = (values + [0] * length)[:length - 2]
    msb = 0
    for k, v in enumerate(vals):
        if v & 0x80:
            msb |= 1 << k
    return bytes([ptype, 0x80 | msb] + [0x80 | (v & 0x7F) for v in vals])


class FakeOximeter:
    """Minimal stand-in for serial.Serial that answers like a CMS50F."""

    def __init__(self, sessions, model=b"CMS50F"):
        self.sessions = sessions  # list of (datetime, [(spo2, pulse)])
        self.model = model
        self.out = bytearray()

    def reset_input_buffer(self):
        self.out.clear()

    def close(self):
        pass

    def write(self, pkt):
        cmd, idx = pkt[2], pkt[4] & 0x7F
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
            time.sleep(0.01)
            return b""
        k = random.randint(1, min(n, 200))  # deliver in ragged chunks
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


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.t1 = datetime(2025, 3, 1, 22, 59, 0)
        self.t2 = datetime(2025, 3, 2, 1, 15, 30)
        self.data = [make_session(360), make_session(1001)]
        self.fake = FakeOximeter([(self.t1, self.data[0]), (self.t2, self.data[1])])
        patcher = mock.patch("serial.Serial", return_value=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lib = Library(Path(self.tmp.name) / "lib.db")
        self.addCleanup(self.lib.close)

    def test_device_info(self):
        info = service.read_device("COMX")
        self.assertEqual(info.model, "CMS50F")
        self.assertEqual(info.vendor, "CONTEC")
        self.assertEqual(info.device_id, "0000108")
        self.assertEqual([s.start for s in info.sessions], [self.t1, self.t2])
        self.assertEqual([s.duration_s for s in info.sessions], [360, 1001])

    def test_download_export_dedupe(self):
        info = service.read_device("COMX")
        res = service.download(info, [0, 1], self.lib)
        self.assertEqual([r.samples for r in res], [360, 1001])
        self.assertTrue(all(r.created for r in res))
        s = self.lib.get(res[0].library_id)
        expect = [(0, 0) if p == 0xFF else (o, p) for o, p in self.data[0]]
        self.assertEqual(s.samples, expect)
        self.assertEqual(s.start, self.t1)

        again = service.download(info, [0], self.lib)
        self.assertFalse(again[0].created)
        self.assertEqual(len(self.lib.list()), 2)

        out = analysis.export_csv(s, Path(self.tmp.name) / "a.csv")
        rows = list(csv.reader(out.open()))
        self.assertEqual(rows[0], ["timestamp", "elapsed_s", "spo2_pct", "pulse_bpm"])
        self.assertEqual(len(rows), 361)
        self.assertEqual(rows[1][0], "2025-03-01T22:59:00")
        self.assertEqual(rows[101][2:], ["", ""])  # finger-out second is blank
        st = analysis.compute(s)
        self.assertEqual(st.valid_s, 350)
        self.assertTrue(analysis.export_summary_csv(self.lib.list(), Path(self.tmp.name) / "s.csv").exists())

    def test_tested_model_flag(self):
        self.assertTrue(service.read_device("COMX").tested)
        self.fake.model = b"CMS50D"
        info = service.read_device("COMX")
        self.assertEqual(info.model, "CMS50D")
        self.assertFalse(info.tested)
        self.assertIn("CMS50D", info.untested_warning)

    def test_desaturation_baseline(self):
        rnd = random.Random(7)
        jitter = [rnd.choice((94, 95, 95, 96)) for _ in range(3600)]
        self.assertEqual(analysis._desaturations(jitter), 0)  # noise is not a dip
        dipped = jitter[:1800] + [89] * 20 + jitter[1800:]
        self.assertEqual(analysis._desaturations(dipped), 1)
        self.assertEqual(analysis._desaturations(jitter[:1800] + [89] * 5 + jitter[1800:]), 0)

    def test_dip_spans_and_pulse_rise(self):
        o2 = [96] * 300 + [92] * 15 + [96] * 300
        pr = [60] * 300 + [62] * 15 + [70] * 10 + [60] * 290
        dips = analysis.find_dips(o2)
        self.assertEqual([(d.start, d.end, d.nadir) for d in dips], [(300, 315, 92)])
        analysis.attach_pulse(dips, pr)
        self.assertEqual((dips[0].pulse_before, dips[0].pulse_peak, dips[0].pulse_peak_at),
                         (60.0, 70, 315))
        self.assertTrue(dips[0].with_pulse_rise)
        analysis.attach_pulse(dips, [60] * len(o2))           # flat pulse: no rise
        self.assertFalse(dips[0].with_pulse_rise)
        analysis.attach_pulse(dips, [0] * 295 + [60] * 320)   # too little pulse before
        self.assertIsNone(dips[0].pulse_rise)
        self.assertEqual(len(analysis.find_dips(o2, drop=4)), 1)
        self.assertEqual(len(analysis.find_dips([96] * 300 + [93] * 15 + [96] * 10, drop=4)), 0)

    def test_episodes(self):
        # settles lower after a first dip, dips again twice, then recovers
        o2 = ([96] * 300 + [92] * 15 + [94] * 300 + [85] * 60 + [92] * 300
              + [84] * 90 + [97] * 200)
        dips = analysis.find_dips(o2)
        self.assertGreaterEqual(len(dips), 2)
        eps = analysis.find_episodes(o2, dips)
        self.assertEqual(len(eps), 1)
        e = eps[0]
        self.assertEqual((e.reference, e.nadir, e.depth), (96.0, 84, 12.0))
        self.assertEqual(e.dips, len(dips))
        self.assertEqual(e.below_90_s, 150)
        # a later dip measured on its own looks shallower than from the reference
        self.assertLess(dips[-1].depth, e.depth)

        # full recovery between two dips: two episodes
        two = [96] * 300 + [92] * 15 + [96] * 60 + [91] * 15 + [96] * 100
        self.assertEqual(len(analysis.find_episodes(two, analysis.find_dips(two))), 2)
        # no recovery, but too far apart: two episodes
        far = [96] * 300 + [92] * 15 + [94] * 700 + [90] * 15 + [96] * 100
        d = analysis.find_dips(far)
        self.assertEqual(len(d), 2)
        self.assertEqual(len(analysis.find_episodes(far, d)), 2)
        # missing readings don't count as recovery
        gap = [96] * 300 + [92] * 15 + [0] * 60 + [91] * 15 + [96] * 100
        self.assertEqual(len(analysis.find_episodes(gap, analysis.find_dips(gap))), 1)

    def test_runs_below_and_longest(self):
        o2 = [95] * 10 + [88] * 20 + [0] + [88] * 5 + [95] * 10 + [78] * 7 + [95]
        self.assertEqual(analysis.runs_below(o2, 90), [(10, 30), (31, 36), (46, 53)])
        self.assertEqual(analysis.runs_below(o2, 80), [(46, 53)])
        from cms50mgr.store import Session
        st = analysis.compute(Session(None, "d", "CMS50F", datetime(2025, 1, 1),
                                      [(o, 60 if o else 0) for o in o2]))
        self.assertEqual((st.below_90_s, st.longest_below_90_s), (32, 20))   # gap splits the stretch
        self.assertEqual((st.below_80_s, st.longest_below_80_s), (7, 7))

    def test_undated_session_dedupes_on_content(self):
        self.fake.sessions = [(None, self.data[0])]
        info = service.read_device("COMX")
        self.assertIsNone(info.sessions[0].start)    # year 0 is "unknown", not a date
        first = service.download(info, [0], self.lib)
        second = service.download(info, [0], self.lib)
        self.assertTrue(first[0].created)
        self.assertFalse(second[0].created)
        self.assertEqual(second[0].library_id, first[0].library_id)
        self.assertEqual(len(self.lib.list()), 1)
        self.assertEqual(self.lib.get(first[0].library_id).notes, service.UNKNOWN_START_NOTE)

    def test_failed_recording_is_not_imported(self):
        # The oximeter stopped seconds after starting: a few readings, then blank
        # memory (0xFF) for the rest of the length it reports.
        blank = [(0xFF, 0xFF)] * 2000
        self.fake.sessions = [(self.t1, self.data[0][:6] + blank)]
        info = service.read_device("COMX")
        self.assertTrue(service.is_new(info, info.sessions[0], self.lib))
        r = service.download(info, [0], self.lib)[0]
        self.assertTrue(r.failed)
        self.assertIsNone(r.library_id)
        self.assertEqual(r.valid_s, 6)
        self.assertIn("Not imported", r.message)
        self.assertEqual(self.lib.list(), [])
        # Remembered: no longer offered as new, and listed as failed.
        self.assertFalse(service.is_new(info, info.sessions[0], self.lib))
        self.assertEqual(service.status(info, info.sessions[0], self.lib), "failed recording")
        # A good recording is unaffected.
        self.fake.sessions = [(self.t2, self.data[1])]
        info = service.read_device("COMX")
        r = service.download(info, [0], self.lib)[0]
        self.assertFalse(r.failed)
        self.assertTrue(r.created)
        self.assertEqual(service.status(info, info.sessions[0], self.lib), "in library")

    def test_resync_on_garbage(self):
        r = protocol.PacketReader()
        stream = b"\x55\xff" + encode(0x0A, [0, 3]) + b"\x0f\x81" + encode(0x0A, [0, 4])
        pkts = list(r.feed(stream))
        self.assertEqual([p.full[2] for p in pkts], [3, 4])


if __name__ == "__main__":
    unittest.main()
