"""Protocol, library and command line against a simulated CMS50F."""

import contextlib
import csv
import io
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from cms50mgr import analysis, cli, protocol, service
from cms50mgr.store import Library
from fakes import FakeOximeter, encode, make_session


class Device(unittest.TestCase):
    def setUp(self):
        self.t1 = datetime(2025, 3, 1, 22, 59, 0)
        self.t2 = datetime(2025, 3, 2, 1, 15, 30)
        self.data = [make_session(360), make_session(1001)]
        self.fake = FakeOximeter([(self.t1, self.data[0]), (self.t2, self.data[1])])
        for p in (mock.patch("serial.Serial", return_value=self.fake),
                  mock.patch.object(protocol, "SILENCE_S", 0.1)):
            p.start()
            self.addCleanup(p.stop)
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
        rows = list(csv.reader(out.read_text().splitlines()))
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
        for args in (["download", "9"], ["export", "99"], ["delete", "99"]):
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


if __name__ == "__main__":
    unittest.main()
