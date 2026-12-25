"""Protocol, library and command line against a simulated CMS50F."""

import contextlib
import csv
import io
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from cms50mgr import analysis, cli, protocol, service
from cms50mgr.store import ClockSet, Library
from fakes import FakeOximeter, encode, make_session


class SimulatedDevice(unittest.TestCase):
    def setUp(self):
        self.t1 = datetime(2025, 3, 1, 22, 59, 0)
        self.t2 = datetime(2025, 3, 2, 1, 15, 30)
        self.data = [make_session(360), make_session(1001)]
        self.fake = FakeOximeter([(self.t1, self.data[0]), (self.t2, self.data[1])])
        for p in (mock.patch("serial.Serial", return_value=self.fake),
                  mock.patch.object(protocol, "time", self.fake.clock)):
            p.start()
            self.addCleanup(p.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lib = Library(Path(self.tmp.name) / "lib.db")
        self.addCleanup(self.lib.close)


class Device(SimulatedDevice):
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
        rows = list(csv.reader(out.read_text().splitlines()))
        self.assertEqual(rows[0], ["timestamp", "elapsed_s", "spo2_pct", "pulse_bpm"])
        self.assertEqual(len(rows), 361)
        self.assertEqual(rows[1][0], "2025-03-01T22:59:00")
        self.assertEqual(rows[101][2:], ["", ""])  # finger-out second is blank
        st = analysis.analyze(s).stats
        self.assertEqual(st.valid_s, 350)

    def test_tested_model_flag(self):
        self.assertTrue(service.read_device("COMX").tested)
        self.fake.model = b"CMS50D"
        info = service.read_device("COMX")
        self.assertEqual(info.model, "CMS50D")
        self.assertFalse(info.tested)
        self.assertIn("CMS50D", info.untested_warning)
        self.fake.model = b""
        self.assertFalse(service.read_device("COMX").tested)   # unidentified isn't verified

    def test_changed_recording_is_not_stored_under_the_old_date(self):
        info = service.read_device("COMX")
        self.fake.sessions = [(datetime(2025, 3, 3, 23, 0), self.data[1])]
        with self.assertRaisesRegex(protocol.OximeterError, "have changed"):
            service.download(info, [0], self.lib)
        with self.assertRaisesRegex(protocol.OximeterError, "no session #2"):
            service.download(info, [1], self.lib)
        self.assertEqual(self.lib.list(), [])

    def test_incomplete_transfer_saves_nothing(self):
        info = service.read_device("COMX")
        corrupt = lambda b: b[:800] + b"\x01" + b[801:]      # one bad byte loses a packet
        for mangle in (lambda b: b[:len(b) // 2], corrupt):
            self.fake.mangle = {protocol.CMD_SESSION_DATA: mangle}
            with self.assertRaisesRegex(protocol.OximeterError, "Incomplete transfer"):
                service.download(info, [0], self.lib)
            self.assertEqual(self.lib.list(), [])
        self.fake.mangle = {}
        r = service.download(info, [0], self.lib)[0]         # trying again works
        self.assertEqual((r.created, r.samples), (True, 360))

    def test_missing_start_time_reply_is_an_error(self):
        # not the same as an oximeter without a clock, which does reply
        self.fake.mangle = {protocol.CMD_SESSION_TIME: lambda b: b[:8]}   # date only
        with self.assertRaisesRegex(protocol.OximeterError, "start time"):
            service.read_device("COMX")

    def test_oximeter_switched_off(self):
        self.fake.silent = True
        for call in (service.read_device, service.sync_clock):
            with self.assertRaisesRegex(protocol.OximeterError, "isn't answering"):
                call("COMX")

    def test_cli_reports_unknown_ids(self):
        path = str(Path(self.tmp.name) / "cli.db")
        for args in (["download", "9"], ["export", "99"], ["delete", "99"], ["report", "99"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["--port", "COMX", "--library", path, *args]), 1)
            self.assertIn("error:", err.getvalue())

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
        self.assertEqual(service.status(info, info.sessions[0], self.lib), "new")
        r = service.download(info, [0], self.lib)[0]
        self.assertTrue(r.failed)
        self.assertIsNone(r.library_id)
        self.assertEqual(r.valid_s, 6)
        self.assertIn("Not imported", r.message)
        self.assertEqual(self.lib.list(), [])
        # Remembered: no longer offered as new, and listed as failed.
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


class OximeterClock(SimulatedDevice):
    """The clock can't be read, so everything rests on the times of the recordings."""

    def setUp(self):
        super().setUp()
        self.now = datetime(2025, 3, 2, 8, 0)
        self.key = "0000108"

    def set_on(self, when, *starts):
        self.lib.record_clock_set(self.key, ClockSet(when, frozenset(starts)))

    def check(self, *sessions, late_s=0):
        """Status for recordings given as (start relative to the PC's time in s, length in s)."""
        info = service.DeviceInfo("COMX", "CMS50F", "CONTEC", self.key, "user", [
            protocol.DeviceSession(i, None if at is None else self.now + timedelta(seconds=at), length)
            for i, (at, length) in enumerate(sessions)], self.now)
        return service.clock_status(info, self.lib, self.now + timedelta(seconds=late_s))

    def test_a_recording_that_ended_just_now_proves_nothing(self):
        self.set_on(self.now - timedelta(days=1))
        for sessions in ((), ((-3600, 3600),), ((-3600, 3602),), ((None, 99999),)):
            st = self.check(*sessions)
            self.assertEqual((st.drift_s, st.overdue, st.alert), (None, False, ""))

    def test_an_end_in_the_future_may_be_a_wrong_length(self):
        self.set_on(self.now - timedelta(days=1))
        st = self.check((-80000, 3600), (-3600, 3603))
        self.assertEqual((st.drift_s, st.from_length), (3, True))
        self.assertIn("at least 0:00:03 ahead", st.alert)
        self.assertIn("length may be wrong", st.alert)

    def test_a_start_in_the_future_is_certain(self):
        self.set_on(self.now - timedelta(days=1))
        st = self.check((7200, 3600))
        self.assertEqual((st.drift_s, st.from_length), (7200, False))
        self.assertIn("at least 2:00:00 ahead", st.alert)

    def test_a_failed_recording_counts_only_with_its_start(self):
        self.set_on(self.now - timedelta(days=1))
        for at, drift in ((-60, None), (60, 60)):
            self.lib.mark_failed(self.key, self.now + timedelta(seconds=at), 30000, 4)
            self.assertEqual(self.check((at, 30000)).drift_s, drift)

    def test_a_new_recording_from_before_the_clock_was_set(self):
        old = self.now - timedelta(days=20)
        self.set_on(self.now - timedelta(days=1), old)
        self.assertEqual(self.check((-20 * 86400, 3600)).alert, "")     # it was already there
        st = self.check((-86400 - 60, 3600))
        self.assertEqual(st.drift_s, -60)
        self.assertIn("at least 0:01:00 behind", st.alert)

    def test_old_evidence_is_dropped_once_the_clock_is_set(self):
        self.assertEqual(self.check((7200, 3600)).drift_s, 7200)
        self.set_on(self.now, self.now + timedelta(hours=2))
        self.assertEqual(self.check((7200, 3600), late_s=5).alert, "")

    def test_reminder_to_set_the_clock(self):
        self.assertIn("never been set from this app", self.check().alert)
        for age, overdue in ((timedelta(days=7), False), (timedelta(days=7, seconds=1), True),
                             (timedelta(seconds=-1), True)):       # the PC's clock was changed
            self.set_on(self.now - age)
            st = self.check()
            self.assertEqual((st.overdue, bool(st.alert)), (overdue, overdue))
        self.assertIn("can't be read", st.alert)

    def test_setting_the_clock_is_remembered_with_what_was_on_the_device(self):
        sent = []
        write = self.fake.write
        self.fake.write = lambda pkt: (sent.append(bytes(pkt)), write(pkt))
        before = datetime.now().replace(microsecond=0)
        t = service.sync_clock("COMX", self.lib)
        self.assertTrue(before <= t <= datetime.now())
        self.assertEqual(self.lib.clock_set(self.key), ClockSet(t, frozenset([self.t1, self.t2])))
        date, time = [p for p in sent if p[2] in (protocol.CMD_SET_DATE, protocol.CMD_SET_TIME)]
        self.assertEqual([b & 0x7F for b in date[3:7]], [t.year // 100, t.year % 100, t.month, t.day])
        self.assertEqual([b & 0x7F for b in time[3:6]], [t.hour, t.minute, t.second])
        self.assertEqual(service.clock_status(service.read_device("COMX"), self.lib).alert, "")

    def test_only_the_expected_oximeter_is_written_to(self):
        sent = []
        write = self.fake.write
        self.fake.write = lambda pkt: (sent.append(pkt[2]), write(pkt))
        info = service.read_device("COMX")
        for change in ({"device_id": "other"}, {"device_id": ""}, {"model": "CMS50D"},
                       {"sessions": info.sessions[:1]}):
            with self.subTest(change), self.assertRaises(service.OximeterChanged):
                service.sync_clock("COMX", self.lib, replace(info, **change))
        self.assertFalse({protocol.CMD_SET_DATE, protocol.CMD_SET_TIME} & set(sent))
        self.assertIsNone(self.lib.clock_set(self.key))
        service.sync_clock("COMX", self.lib, info)
        self.assertLess({protocol.CMD_SET_DATE, protocol.CMD_SET_TIME}, set(sent))

    def test_a_failed_sync_is_not_remembered(self):
        self.fake.silent = True
        with self.assertRaises(protocol.OximeterError):
            service.sync_clock("COMX", self.lib)
        self.assertIsNone(self.lib.clock_set(self.key))

    def test_reading_stamps_the_pc_time_and_never_writes(self):
        sent = []
        write = self.fake.write
        self.fake.write = lambda pkt: (sent.append(pkt[2]), write(pkt))
        before = datetime.now()
        info = service.read_device("COMX")
        self.assertTrue(before <= info.read_at <= datetime.now())
        self.assertFalse({protocol.CMD_SET_DATE, protocol.CMD_SET_TIME} & set(sent))

    def test_cli_warns(self):
        self.fake.sessions = [(datetime.now().replace(microsecond=0) + timedelta(hours=5), make_session(90))]
        for cmd in (["device"], ["download"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["--library", str(self.lib.path), "--port", "COMX", *cmd]), 0)
            self.assertRegex(err.getvalue(), r"WARNING: .*at least [45]:\d\d:\d\d ahead.*sync-clock")

if __name__ == "__main__":
    unittest.main()
