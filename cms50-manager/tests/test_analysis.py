"""Statistics on synthetic traces."""

import random
import unittest
from datetime import datetime

from cms50mgr import analysis


class Analysis(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
