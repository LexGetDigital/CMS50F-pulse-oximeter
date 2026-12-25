"""Position recordings on synthetic data: reading, pairing, statistics, export."""

import math
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from cms50mgr import analysis, positions
from cms50mgr.store import Library, PositionLink, Session

HEADER = "pc_iso_utc,pc_epoch_ms,phone_epoch_ms,elapsed_ms,ax,ay,az,posture,battery_pct"
G = 9.81
ACCEL = {"BACK": (0, 0, G), "RIGHT": (G, 0, 0), "LEFT": (-G, 0, 0),
         "STOMACH": (0, 0, -G), "UPRIGHT": (0, G, 0), "UNKNOWN": (0, -G, 0)}
START = datetime(2025, 1, 1, 23)
START_MS = round(START.timestamp() * 1000)
DIP = [94, 92, 90, 88, 87] + [86] * 20 + [88, 91, 94]


def row(ms, posture):
    a = ",".join(f"{v:.4f}" for v in ACCEL[posture]) if posture else ",,"
    return f"iso,{ms},1,1,{a},{posture},90"


def write(path, postures, start_ms=START_MS, extra=()):
    lines = [HEADER] + [row(start_ms + 1000 * i, p) for i, p in enumerate(postures)] + list(extra)
    path.write_text("\n".join(lines) + "\n")
    return path


def session(o2, start=START):
    return Session(1, "d", "CMS50F", start, [(o, 60 if o else 0) for o in o2])


def load_like_oscar(text):
    """The rules of OSCAR-SQL's Somnopose loader, restated: columns found by
    exact, case-insensitive name; reading stops at an empty line; "-" as the
    timestamp ends a session; short rows and non-numbers are dropped; times are
    seconds from 2001-01-01 UTC. Returns sessions of (unix ms, orientation,
    inclination) and the number of dropped rows."""
    lines = text.split("\n")
    names = [h.lower() for h in lines[0].split(",")]
    t, o, i = (names.index(n) for n in ("timestamp", "orientation", "inclination"))
    epoch = datetime.fromisoformat("2001-01-01T00:00:00+00:00").timestamp() * 1000
    sessions, current, dropped = [], [], 0
    for line in lines[1:]:
        if not line:
            break
        f = line.split(",")
        if f[t] == "-":
            sessions.append(current)
            current = []
            continue
        try:
            if len(f) < len(names):
                raise ValueError
            current.append((float(f[t]) * 1000 + epoch, float(f[o]), float(f[i])))
        except ValueError:
            dropped += 1
    return [s for s in sessions + [current] if s], dropped


class Temp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)


class Reading(Temp):
    def test_reads_rows_and_keeps_missing_readings_missing(self):
        rec = positions.read_positions(write(self.dir / "p.csv", ["BACK", "", "LEFT"]))
        self.assertEqual([r.posture for r in rec.readings], ["BACK", None, "LEFT"])
        self.assertIsNone(rec.readings[1].accel)
        self.assertEqual(rec.readings[2].accel, (-G, 0, 0))
        self.assertEqual(rec.readings[2].ms, START_MS + 2000)

    def test_damaged_rows_are_counted_not_used(self):
        # the block of zero bytes is not a row, so it isn't counted
        good = row(START_MS + 9000, "BACK")
        bad = ["iso,,1,1,0,0,9.8,BACK,90",                 # clock not synced
               good.replace("BACK", "SIDEWAYS"), good.replace("9.8100", "nan"),
               "\0\0\0", good[:good.index("BACK") + 2]]    # cut off by a power loss
        rec = positions.read_positions(write(self.dir / "p.csv", ["BACK"], extra=bad))
        self.assertEqual((len(rec.readings), rec.skipped), (1, 4))

    def test_unusable_files_say_why(self):
        other = self.dir / "other.csv"
        other.write_text("a,b\n1,2\n")
        unsynced = self.dir / "unsynced.csv"
        unsynced.write_text(HEADER + "\n,,1,1,0,0,9.8,BACK,90\n")
        for path, words in ((other, "not a Position Logger file"), (unsynced, "sync_clock.sh"),
                            (self.dir / "gone.csv", "Can't read")):
            for read in (positions.read_positions, positions.read_span):
                with self.assertRaisesRegex(positions.PositionError, words):
                    read(path)

    def test_span_of_a_long_file(self):
        path = write(self.dir / "p.csv", ["BACK"] * 5000)
        self.assertGreater(path.stat().st_size, 2 * positions.SPAN_BYTES)
        self.assertEqual(positions.read_span(path), (START_MS, START_MS + 4_999_000))


class Pairing(Temp):
    def test_the_largest_overlap_wins(self):
        s = session([96] * 7200)
        write(self.dir / "before.csv", ["BACK"] * 3600, START_MS - 3_600_000)
        write(self.dir / "some.csv", ["BACK"] * 3600, START_MS - 1_800_000)
        most = write(self.dir / "most.csv", ["BACK"] * 3600, START_MS + 60_000)
        (self.dir / "junk.csv").write_text("x\n")
        self.assertEqual(positions.find_match(s, self.dir), most)
        self.assertEqual(positions.overlap_s(s, *positions.read_span(most)), 3600)

    def test_a_brief_or_no_overlap_is_no_match(self):
        s = session([96] * 7200)
        self.assertIsNone(positions.find_match(s, self.dir / "missing"))
        edge = write(self.dir / "p.csv", ["BACK"] * 1000, START_MS - 401_000)
        self.assertIsNone(positions.find_match(s, self.dir))
        self.assertEqual(positions.find_match(s, self.dir, offset_s=1), edge)

    def test_align_with_offset_and_gaps(self):
        rec = positions.read_positions(write(self.dir / "p.csv", ["BACK", "", "LEFT", "RIGHT"]))
        s = session([96] * 5)
        self.assertEqual(positions.align(s, rec), ["BACK", None, "LEFT", "RIGHT", None])
        self.assertEqual(positions.align(s, rec, 2), [None, None, "BACK", None, "LEFT"])
        self.assertEqual(positions.align(s, rec, -2), ["LEFT", "RIGHT", None, None, None])

    def test_flip_swaps_only_left_and_right(self):
        rec = positions.read_positions(write(self.dir / "p.csv", positions.POSTURES))
        self.assertEqual(positions.align(session([96] * 6), rec, flip=True),
                         ["BACK", "RIGHT", "LEFT", "STOMACH", "UPRIGHT", "UNKNOWN"])

    def test_jitter_at_a_second_boundary_leaves_no_hole(self):
        lines = [row(START_MS + 1000 * i - i % 2, "BACK") for i in range(1, 9)]
        path = self.dir / "p.csv"
        path.write_text("\n".join([HEADER] + lines) + "\n")
        got = positions.align(session([96] * 8), positions.read_positions(path))
        self.assertEqual(got.count("BACK"), 8)

    @unittest.skipUnless(hasattr(time, "tzset"), "needs tzset")
    def test_daylight_saving_change_during_the_recording(self):
        old = os.environ.get("TZ")

        def restore():
            os.environ.pop("TZ", None)
            if old is not None:
                os.environ["TZ"] = old
            time.tzset()
        self.addCleanup(restore)
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        start = datetime(2025, 11, 2, 0, 30)       # clocks go back at 02:00
        n = 4 * 3600
        rec = positions.read_positions(write(self.dir / "p.csv", ["BACK"] * (n - 1) + ["LEFT"],
                                             round(start.timestamp() * 1000)))
        got = positions.align(session([96] * n, start), rec)
        self.assertEqual((got[-1], got.count(None)), ("LEFT", 0))


class PerPosture(unittest.TestCase):
    def test_every_measure(self):
        block = [96] * 1200 + DIP
        o2 = (block * 3 + [96] * 400) + (block + [96] * 3000 + [0] * 100)
        half = len(block) * 3 + 400
        s = session(o2)
        s.samples[half:] = [(o, 50 if o else 0) for o, _ in s.samples[half:]]
        postures = ["BACK"] * half + ["RIGHT"] * (len(o2) - half - 50) + [None] * 50
        dips = analysis.analyze(s).dips
        back, right, none = positions.posture_stats(s, dips, postures)
        self.assertEqual([p.posture for p in (back, right, none)], ["BACK", "RIGHT", None])
        self.assertEqual((back.dips3, back.dips4, right.dips3, none.dips3), (3, 3, 1, 0))
        self.assertEqual(back.odi3, round(3 * 3600 / half, 1))
        self.assertEqual(right.valid_s, len(block) + 3000)          # the gap is not usable time
        self.assertEqual(right.odi4, round(3600 / right.valid_s, 1))
        self.assertEqual((back.spo2_min, back.below_90_s), (86, 3 * 23))
        self.assertEqual(back.spo2_mean, round(sum(o2[:half]) / half, 1))
        self.assertEqual((back.pulse_mean, right.pulse_mean), (60, 50))
        self.assertEqual((none.duration_s, none.valid_s, none.spo2_mean, none.odi3), (50, 0, None, None))
        self.assertEqual(sum(p.duration_s for p in (back, right, none)), len(o2))
        self.assertAlmostEqual(sum(p.percent for p in (back, right, none)), 100, delta=0.2)

    def test_a_dip_counts_where_it_starts_and_short_postures_have_no_rate(self):
        o2 = [96] * 600 + DIP + [96] * 600
        s = session(o2)
        dips = analysis.analyze(s).dips
        change = dips[0].start + 2
        left, stomach = positions.posture_stats(
            s, dips, ["LEFT"] * change + ["STOMACH"] * (len(o2) - change))
        self.assertEqual((left.dips3, stomach.dips3), (1, 0))
        self.assertEqual(stomach.spo2_min, 86)
        self.assertIsNone(left.odi3)


class SomnoPose(Temp):
    def export(self, postures, **kw):
        rec = positions.read_positions(write(self.dir / "p.csv", postures))
        out = self.dir / "out.csv"
        n = positions.export_somnopose(rec, out, **kw)
        return n, out.read_bytes().decode("ascii")

    def test_loads_by_oscars_rules(self):
        n, text = self.export(["BACK", "", "RIGHT", "LEFT", "UPRIGHT", "UNKNOWN", "STOMACH"])
        self.assertEqual(text.split("\n")[0], "Timestamp,Orientation,Inclination")
        self.assertNotIn("\r", text)
        self.assertNotIn("\n\n", text)
        (loaded,), dropped = load_like_oscar(text)
        self.assertEqual((n, len(loaded), dropped), (6, 6, 0))
        self.assertEqual([round(t) - START_MS for t, _, _ in loaded], [0, 2000, 3000, 4000, 5000, 6000])
        self.assertEqual([(o, i) for _, o, i in loaded],
                         [(0, 90), (90, 90), (-90, 90), (0, 0), (0, 180), (180, 90)])

    def test_offset_and_flip_match_the_timeline(self):
        _, text = self.export(["RIGHT", "BACK"], offset_s=-30, flip=True)
        (loaded,), _ = load_like_oscar(text)
        self.assertEqual(round(loaded[0][0]), START_MS - 30_000)
        self.assertEqual([o for _, o, _ in loaded], [-90, 0])

    def test_epoch(self):
        rec = positions.Recording(Path("x"), [positions.Reading(
            positions.SOMNOPOSE_EPOCH_MS + 1500, "BACK", (0.0, 0.0, G))], 0)
        positions.export_somnopose(rec, self.dir / "o.csv")
        self.assertEqual((self.dir / "o.csv").read_text().split("\n")[1], "1.500,0.00,90.00")

    def test_angles_between_the_axes(self):
        r = G / math.sqrt(2)
        for accel, want in (((r, 0, r), (45, 90)), ((-r, 0, r), (-45, 90)), ((0, r, r), (0, 45))):
            for got, w in zip(positions.somnopose_angles(accel), want):
                self.assertAlmostEqual(got, w)


class Links(Temp):
    def test_defaults_saved_and_deleted_with_the_session(self):
        lib = Library(self.dir / "l.db")
        self.addCleanup(lib.close)
        sid, _ = lib.add("d", "CMS50F", START, [(96, 60)])
        self.assertEqual(lib.position_link(sid), PositionLink())
        link = PositionLink(Path("a.csv"), -5, True)
        lib.set_position_link(sid, link)
        self.assertEqual(lib.position_link(sid), link)
        lib.delete(sid)
        self.assertEqual(lib.position_link(sid), PositionLink())

    def test_a_library_from_before_positions_opens(self):
        lib = Library(self.dir / "l.db")
        sid, _ = lib.add("d", "CMS50F", START, [(96, 60)])
        lib.db.execute("DROP TABLE position_links")
        lib.close()
        lib = Library(self.dir / "l.db")
        self.addCleanup(lib.close)
        self.assertEqual(lib.get(sid).samples, [(96, 60)])
        self.assertEqual(lib.position_link(sid), PositionLink())


if __name__ == "__main__":
    unittest.main()
