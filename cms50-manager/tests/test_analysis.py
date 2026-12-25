"""Dip detection, statistics and exports on synthetic traces."""

import csv
import json
import random
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from cms50mgr import analysis
from cms50mgr.store import Session


def ramp(depth, fall=8, hold=8, rise=6, level=96):
    """A dip as oximeters record it: a gradual fall, a hold, and a recovery."""
    return ([level - round(depth * k / fall) for k in range(1, fall)] + [level - depth] * hold
            + [level - depth + round(depth * k / rise) for k in range(1, rise)])


def repeat(dip, times=20, between=100):
    return [96] * 200 + (dip + [96] * between) * times


def session(o2, pulse=60):
    return Session(1, "d", "CMS50F", datetime(2025, 1, 1, 23, 0), [(o, pulse if o else 0) for o in o2])


RND = random.Random(1)
STEADY = [96] * 300
SLOW_FALL = STEADY + [96 - round(3 * k / 600) for k in range(600)] + [93] * 300
SAWTOOTH = [94] * 8 + [93] * 5 + [92] * 5 + [91] * 6 + [90] * 12 + [91, 92, 93]

# name, trace, expected dips, expected dips of 4 points or more
TRACES = [
    ("steady", [96] * 7200, 0, 0),
    ("jitter of 1 point", [95 + RND.choice((-1, 0, 1)) for _ in range(7200)], 0, 0),
    ("slow fall", SLOW_FALL, 0, 0),
    ("slow fall with jitter", [v + RND.choice((-1, 0, 1)) for v in SLOW_FALL], 0, 0),
    ("3-point dips", repeat(ramp(3)), 20, 0),
    ("4-point dips", repeat(ramp(4)), 20, 20),
    ("dips without full recovery", [96] * 200 + SAWTOOTH * 20 + [96] * 200, 20, 20),
    ("4 s low", STEADY + [91] * 4 + STEADY, 0, 0),
    ("5 s low", STEADY + [91] * 5 + STEADY, 1, 1),
    ("2 s spike", STEADY + [70] * 2 + STEADY, 0, 0),
    ("short V shape", STEADY + [94, 92, 90, 88, 87, 87, 89, 91, 94] + STEADY, 1, 1),
    ("long plateau", STEADY + [92] * 1200 + STEADY, 1, 1),
    ("lasting change of level, then dips", STEADY + [92] * 600 + ([87] * 20 + [92] * 200) * 5, 6, 6),
    ("low but steady level", [89] * 600 + [85] * 20 + [89] * 300, 1, 1),
    ("gap at the lowest point", STEADY + [94, 93, 92, 91, 90, 90, 90] + [0] * 5 + [90, 92, 94] + STEADY, 1, 1),
    ("low straight after a gap", STEADY + [0] * 40 + [89] * 30 + STEADY, 0, 0),
    ("low at the start", [89] * 30 + [97] * 400, 0, 0),
    ("dip at the end of the recording", STEADY + ramp(5)[:15], 1, 1),
    ("no readings", [0] * 500, 0, 0),
    ("empty", [], 0, 0),
]


class Dips(unittest.TestCase):
    def test_counts(self):
        for name, trace, n3, n4 in TRACES:
            with self.subTest(name):
                a = analysis.analyze(session(trace))
                self.assertEqual((a.stats.dips3, a.stats.dips4), (n3, n4))
                self.assertEqual(sum(d.depth >= 4 for d in a.dips), n4)

    def test_dip_runs_from_leaving_the_baseline_to_recovery(self):
        d, = analysis.find_dips(STEADY + [95, 94, 93, 92, 91, 90, 90, 92, 94] + STEADY)
        self.assertEqual((d.start, d.end, d.baseline, d.nadir, d.nadir_at, d.depth, d.recovered),
                         (301, 309, 96, 90, 305, 6, True))

    def test_recovery_not_recorded(self):
        for tail in ([0] * 60, [91] * 400):          # a gap; no recovery in DIP_MAX_S
            d = analysis.find_dips(STEADY + [91] * 20 + tail)[0]
            self.assertFalse(d.recovered)
            self.assertLessEqual(d.length_s, analysis.DIP_MAX_S)

    def test_dip_that_settles_below_the_baseline_ends_at_its_last_low_reading(self):
        d, = analysis.find_dips(STEADY + [91] * 20 + [94] * 400)
        self.assertEqual((d.start, d.end, d.recovered), (300, 320, False))

    def test_repeated_dips_are_measured_from_the_level_before_the_first(self):
        dips = analysis.find_dips(STEADY + [90] * 20 + [94] * 20 + [88] * 20 + STEADY)
        self.assertEqual([(d.baseline, d.nadir) for d in dips], [(96, 90), (96, 88)])
        self.assertEqual(dips[0].end, dips[1].start)

    def test_a_second_fall_does_not_lend_its_seconds_to_the_first_dip(self):
        fall = [93, 90, 93, 92, 92, 90, 90, 90, 90, 90]
        for tail in ([], [96] * 300):
            a = analysis.analyze(session([96] * 3600 + fall + tail))
            self.assertEqual([(d.start, d.end, d.length_s) for d in a.dips], [(3603, 3610, 7)])
            self.assertEqual((a.stats.dips3, a.stats.dips4), (1, 1))
        st = analysis.analyze(session([96] * 3600 + fall)).stats
        self.assertEqual((st.odi3, st.odi4), (1.0, 1.0))

    def test_two_falls_that_each_qualify_are_two_dips(self):
        dips = analysis.find_dips(STEADY + [90] * 5 + [93] + [90] * 5 + STEADY)
        self.assertEqual([(d.start, d.end) for d in dips], [(300, 306), (306, 311)])

    def test_every_dip_qualifies_within_its_own_boundaries(self):
        rnd = random.Random(2)
        traces = [trace for _, trace, _, _ in TRACES]
        for _ in range(300):
            trace = [96] * 200
            while len(trace) < 1200:          # short steps, with gaps and returns to the baseline
                level = rnd.choice((0, 96, 96, 95, 94, 93, 93, 92, 91, 90, 88))
                trace += [level] * rnd.choice((1, 1, 2, 3, 5, 12, 60 if level == 96 else 4))
            traces.append(trace)
        found = 0
        for spo2 in traces:
            end = 0
            for dip in analysis.find_dips(spo2):
                found += 1
                low = sum(v <= dip.baseline - analysis.DIP_DROP for v in spo2[dip.start:dip.end] if v)
                self.assertGreaterEqual(low, analysis.DIP_LOW_S)
                self.assertGreaterEqual(dip.start, end)          # no second is in two dips
                self.assertTrue(dip.start <= dip.nadir_at < dip.end)
                end = dip.end
        self.assertGreater(found, 1000)

    def test_pulse_rise(self):
        o2 = STEADY + [90] * 15 + STEADY
        for pulse, before, peak, rise in (
                ([60] * 300 + [62] * 15 + [70] * 5 + [60] * 295, 60, 70, True),
                ([60] * 615, 60, 60, False),
                ([60] * 340 + [90] * 275, 60, 60, False),     # too late to belong to the dip
                ([0] * 295 + [60] * 320, None, None, False)):  # too little pulse before
            dips = analysis.find_dips(o2)
            analysis.attach_pulse(dips, pulse)
            self.assertEqual((dips[0].pulse_before, dips[0].pulse_peak, dips[0].with_pulse_rise),
                             (before, peak, rise))


class Statistics(unittest.TestCase):
    def test_thresholds_and_longest_stretches(self):
        o2 = [95] * 10 + [89] * 20 + [0] + [88] * 5 + [90] * 10 + [80] * 7 + [79] + [95]
        st = analysis.analyze(session(o2)).stats
        self.assertEqual((st.below_90_s, st.longest_below_90_s), (33, 20))   # a gap ends a stretch
        self.assertEqual(st.at_most_88_s, 13)
        self.assertEqual((st.at_most_80_s, st.longest_at_most_80_s), (8, 8))
        self.assertEqual((st.spo2_min, st.spo2_min_at), (79, 53))
        self.assertEqual((st.duration_s, st.valid_s), (55, 54))

    def test_rates_use_valid_time_and_need_an_hour(self):
        two_dips = STEADY + ramp(5) + STEADY + ramp(3) + STEADY
        hour = two_dips + [96] * (3600 - len(two_dips))
        st = analysis.analyze(session(hour + [0] * 3600)).stats
        self.assertEqual((st.odi3, st.odi4), (2.0, 1.0))
        self.assertEqual(st.end_gap_s, 3600)
        self.assertIsNone(analysis.analyze(session(hour[:-1])).stats.odi3)

    def test_no_readings(self):
        st = analysis.analyze(session([0] * 100)).stats
        self.assertEqual((st.valid_s, st.end_gap_s, st.spo2_mean, st.spo2_min), (0, 100, None, None))

    def test_gaps(self):
        self.assertEqual(analysis.gaps([0, 95, 0, 0, 95]), [(0, 1), (2, 4)])


class Exports(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.session = session(STEADY + ramp(5) + STEADY + [0] * 10)

    def rows(self, path):
        return list(csv.DictReader(path.read_text(encoding="utf-8").splitlines()))

    def test_csv(self):
        rows = self.rows(analysis.export_csv(self.session, self.dir / "a.csv"))
        self.assertEqual(len(rows), len(self.session.samples))
        self.assertEqual(rows[0], {"timestamp": "2025-01-01T23:00:00", "elapsed_s": "0",
                                   "spo2_pct": "96", "pulse_bpm": "60"})
        self.assertEqual((rows[-1]["spo2_pct"], rows[-1]["pulse_bpm"]), ("", ""))

    def test_json(self):
        path = analysis.export_json(self.session, self.dir / "a.json")
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([(d["baseline"], d["nadir"], d["depth"]) for d in doc["dips"]], [(96, 91, 5)])
        self.assertEqual(doc["stats"]["dips4"], 1)
        self.assertIsNone(doc["spo2"][-1])

    def test_summary(self):
        rows = self.rows(analysis.export_summary_csv([self.session] * 2, self.dir / "s.csv"))
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0]["dips3"], rows[0]["spo2_min"], rows[0]["below_90_s"]), ("1", "91", "0"))


if __name__ == "__main__":
    unittest.main()
