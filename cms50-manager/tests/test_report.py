"""The clinician report, on synthetic recordings."""

import unittest
from datetime import datetime

from cms50mgr import analysis
from cms50mgr.report import LIMITS, report_text
from cms50mgr.store import Session


def recording(day, o2, pulse=60, **kw):
    s = Session(day, "d", "CMS50F", datetime(2025, 3, day, 23, 0),
                [(o, pulse if o else 0) for o in o2], **kw)
    return s, analysis.analyze(s)


QUIET = [96] * 7200
DIPS = [96] * 600 + [88] * 60 + [96] * 600 + [79] * 20 + [96] * 2320

EXPECTED = f"""OVERNIGHT PULSE OXIMETRY SUMMARY
Home recordings, not a diagnostic sleep study
Oximeter: CMS50F, one reading per second
Recordings: 2, 3 Mar 2025 to 4 Mar 2025

ALL RECORDINGS TOGETHER
Usable readings: 3 h 00 min of 3 h 00 min
SpO2: average 95.9%, lowest 79% (recording of 4 Mar 2025, 23:00)
Below 90%: 1 min 20 s (0.7%), longest stretch 1 min 00 s
88% or lower: 1 min 20 s (0.7%)
80% or lower: 20 s (0.2%), longest stretch 20 s
Dips of 3 or more points: 2 (0.7 per hour)
Dips of 4 or more points: 2 (0.7 per hour)
Pulse: average 63

3 Mar 2025, 23:00 to 01:00
Usable readings: 2 h 00 min of 2 h 00 min
SpO2: average 96.0%, lowest 96% at 23:00
Below 90%: none
88% or lower: none
80% or lower: none
Dips of 3 or more points: 0 (0.0 per hour)
Dips of 4 or more points: 0 (0.0 per hour)
Pulse: average 60, range 60 to 60

4 Mar 2025, 23:00 to 00:00
Usable readings: 1 h 00 min of 1 h 00 min
SpO2: average 95.8%, lowest 79% at 23:21
Below 90%: 1 min 20 s (2.2%), longest stretch 1 min 00 s
88% or lower: 1 min 20 s (2.2%)
80% or lower: 20 s (0.6%), longest stretch 20 s
Dips of 3 or more points: 2 (2.0 per hour)
Dips of 4 or more points: 2 (2.0 per hour)
Pulse: average 70, range 70 to 70

HOW THIS WAS MEASURED
{analysis.DIP_DEFINITION} {LIMITS}
"""


class Report(unittest.TestCase):
    maxDiff = None

    def test_two_recordings(self):
        # newest first, as the library lists them
        items = [recording(4, DIPS, 70, name="private name", notes="private note"), recording(3, QUIET)]
        self.assertEqual(report_text(items), EXPECTED)

    def test_one_recording_has_no_totals(self):
        text = report_text([recording(3, QUIET)])
        self.assertIn("Recordings: 1, 3 Mar 2025\n", text)
        self.assertNotIn("TOGETHER", text)

    def test_early_end_and_missing_data(self):
        text = report_text([recording(3, [96] * 1800 + [0] * 1800), recording(4, [0] * 3600)])
        self.assertIn("No readings after 23:30", text)
        self.assertIn("No usable readings", text)
        self.assertIn("Dips of 3 or more points: 0\n", text)     # no rate from half an hour
        self.assertEqual(report_text([]), "No recordings.")

    def test_a_few_seconds_are_not_shown_as_zero_percent(self):
        text = report_text([recording(3, [96] * 1000 + [80] * 3 + [96] * 9000)])
        self.assertIn("80% or lower: 3 s (less than 0.1%)", text)

    def test_plain_ascii(self):
        self.assertTrue(report_text([recording(4, DIPS)]).isascii())


if __name__ == "__main__":
    unittest.main()
