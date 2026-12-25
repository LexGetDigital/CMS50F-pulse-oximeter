"""Position recordings on synthetic data: reading, pairing, statistics, export."""

import math
import os
import shutil
import stat
import subprocess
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


def row(ms, posture, elapsed_ms=1):
    a = ",".join(f"{v:.4f}" for v in ACCEL[posture]) if posture else ",,"
    return f"iso,{ms},1,{elapsed_ms},{a},{posture},90"


def write(path, postures, start_ms=START_MS, extra=()):
    lines = [HEADER] + [row(start_ms + 1000 * i, p, 3_600_000 + 1000 * i)
                        for i, p in enumerate(postures)] + list(extra)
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

    def timezone(self, name):
        old = os.environ.get("TZ")

        def restore():
            os.environ.pop("TZ", None)
            if old is not None:
                os.environ["TZ"] = old
            time.tzset()
        self.addCleanup(restore)
        os.environ["TZ"] = name
        time.tzset()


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

    def test_a_time_too_large_for_64_bits_is_a_damaged_row(self):
        extremes = [2**63 - 1, -2**63]
        path = write(self.dir / "p.csv", ["BACK"] * 900, extra=[
            row(ms, "BACK") for ms in (2**63, -2**63 - 1, 10**30, "9" * 5000, *extremes)])
        rec = positions.read_positions(path)
        self.assertEqual((len(rec.readings), rec.skipped), (902, 4))
        self.assertEqual(sorted(positions._posture_times(rec)[1])[::901], sorted(extremes))
        self.assertEqual(positions.read_span(path), tuple(sorted(extremes)))
        self.assertEqual(positions.find_match(session([96] * 900), self.dir), path)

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


class PhoneClock(Temp):
    """What the file shows about the clock behind its times."""
    BOOT = START_MS - 5 * 3_600_000

    def warning(self, *rows, header=HEADER + ",sync_age_s"):
        path = self.dir / "p.csv"
        path.write_text("\n".join([header, *rows]) + "\n")
        return positions.clock_warning(positions.read_positions(path))

    def synced(self, i, age, error_ms=0, elapsed_ms=None):
        """Row `i`, logged `age` seconds after a sync that left the clock `error_ms` ahead."""
        ms = START_MS + 1000 * i
        return f"{row(ms + error_ms, 'BACK', ms - self.BOOT if elapsed_ms is None else elapsed_ms)},{age}"

    def test_a_recent_sync_is_no_reason_to_warn(self):
        self.assertEqual(self.warning(self.synced(0, 60), self.synced(1, 24 * 3600 - 1)), "")

    def test_an_old_sync(self):
        text = self.warning(self.synced(0, 30 * 3600), self.synced(1, 30 * 3600 + 1))
        self.assertIn("last synced 30 h earlier", text)
        self.assertIn("Shift position by", text)

    def test_files_without_the_sync_age_use_the_time_since_the_phone_started(self):
        # A sync is lost in a restart, so it can't be older than that.
        self.assertEqual(self.warning(row(START_MS, "BACK", 20 * 3_600_000), header=HEADER), "")
        self.assertIn("possibly up to 50 h", self.warning(row(START_MS, "BACK", 50 * 3_600_000), header=HEADER))
        # ... and the recorded age is used if there is one
        self.assertEqual(self.warning(self.synced(0, 60, elapsed_ms=50 * 3_600_000)), "")

    def test_stale_from_exactly_24_hours(self):
        for age, stale in ((86399, False), (86400, True)):
            self.assertEqual("last synced 24 h earlier" in self.warning(self.synced(0, age)), stale)
            old_app = self.warning(row(START_MS, "BACK", age * 1000 + 999), header=HEADER)
            self.assertEqual("possibly up to 24 h" in old_app, stale)

    def test_rows_from_before_the_sync(self):
        text = self.warning(*[f",,1,{i},0,0,9.8,BACK,90," for i in range(3)], self.synced(9, 1))
        self.assertIn("3 rows have no PC time", text)

    def test_a_sync_during_the_recording_shows_the_drift(self):
        for error, words in ((3500, "3.5 s ahead"), (-2100, "2.1 s behind")):
            self.assertIn(words, self.warning(self.synced(0, 60, error), self.synced(10, 70, error),
                                              self.synced(20, 1), self.synced(30, 11)))
        self.assertEqual(self.warning(self.synced(0, 60, 2000), self.synced(20, 1)), "")

    def test_opposite_corrections_do_not_cancel_out(self):
        for errors, words in (((0, 5000, 0), "5.0 s"), ((0, -5000, 0), "5.0 s"),
                              ((0, 1000, 6000, 0), "6.0 s ahead")):
            with self.subTest(errors):
                text = self.warning(*[self.synced(10 * i, 1, e) for i, e in enumerate(errors)])
                self.assertIn(f"a sync during the recording found the clock {words}", text)
                self.assertNotIn("several syncs", text)

    def test_small_corrections_add_up(self):
        text = self.warning(*[self.synced(10 * i, 1, e) for i, e in enumerate((0, 1500, 3000, 1500, 0))])
        self.assertIn("several syncs during the recording moved the clock over a range of 3.0 s", text)
        self.assertNotIn("found the clock", text)
        self.assertEqual(self.warning(*[self.synced(10 * i, 1, e) for i, e in enumerate((0, 1000, 2000, 0))]), "")

    def test_clock_columns_out_of_range_are_ignored(self):
        for bad in ("9" * 320, "9" * 5000, 2**63, -1, "-" + "9" * 320):
            with self.subTest(str(bad)[:20]):
                self.assertEqual(self.warning(self.synced(0, 60), self.synced(1, bad, elapsed_ms=bad),
                                              self.synced(2, 62)), "")
                rec = positions.read_positions(self.dir / "p.csv")
                self.assertEqual(([r.posture for r in rec.readings], rec.skipped), (["BACK"] * 3, 0))
                self.assertEqual((rec.clock.sync_age_s, rec.clock.drift_span_ms), (62, 0))
        # the largest value that is accepted can be formatted, next to the lowest time
        self.assertIn("Phone clock", self.warning(self.synced(0, 60), self.synced(
            1, 2**63 - 1, elapsed_ms=2**63 - 1), row(-2**63, "BACK", 2**63 - 1) + ",1"))

    def test_damaged_clock_columns_do_not_cost_the_reading(self):
        self.assertEqual(self.warning(self.synced(0, "?", elapsed_ms="x")), "")


class Pairing(Temp):
    def test_the_largest_overlap_wins(self):
        s = session([96] * 7200)
        write(self.dir / "before.csv", ["BACK"] * 3600, START_MS - 3_600_000)
        write(self.dir / "some.csv", ["BACK"] * 3600, START_MS - 1_800_000)
        most = write(self.dir / "most.csv", ["BACK"] * 3600, START_MS + 60_000)
        (self.dir / "junk.csv").write_text("x\n")
        self.assertEqual(positions.find_match(s, self.dir), most)
        self.assertEqual(positions.overlap_s(s, *positions.read_span(most)), 3600)

    def test_readings_count_not_the_time_they_span(self):
        s = session([96] * 7200)
        sparse = self.dir / "a.csv"
        sparse.write_text("\n".join([HEADER, row(START_MS, "BACK"), row(START_MS + 7_199_000, "BACK")]) + "\n")
        blank = write(self.dir / "b.csv", ["LEFT"] + [""] * 7198 + ["LEFT"])
        self.assertIsNone(positions.find_match(s, self.dir))           # 2 readings are no match
        dense = write(self.dir / "c.csv", ["BACK"] * 7199)
        cache = {}
        for _ in range(2):
            self.assertEqual(positions.find_match(s, self.dir, spans=cache), dense)
        self.assertEqual([positions.covered_s(s, positions.read_positions(p))
                          for p in (sparse, blank, dense)], [2, 2, 7199])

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

    def test_a_missing_reading_does_not_erase_one_in_the_same_second(self):
        path = self.dir / "p.csv"
        s = session([96] * 4)
        for late, want in (("", "RIGHT"), ("BACK", "BACK")):       # a late tick, then the next on time
            path.write_text("\n".join([HEADER, row(START_MS, "LEFT"), row(START_MS + 1650, "RIGHT"),
                                       row(START_MS + 2000, late)]) + "\n")
            rec = positions.read_positions(path)
            self.assertEqual(positions.align(s, rec), ["LEFT", None, want, None])
            self.assertEqual(positions.covered_s(s, rec), 2)

    def test_flip_turns_the_phone_around_its_long_axis(self):
        rec = positions.read_positions(write(self.dir / "p.csv", positions.POSTURES))
        self.assertEqual(positions.align(session([96] * 6), rec, flip=True),
                         ["STOMACH", "RIGHT", "LEFT", "BACK", "UPRIGHT", "UNKNOWN"])

    def test_jitter_at_a_second_boundary_leaves_no_hole(self):
        lines = [row(START_MS + 1000 * i - i % 2, "BACK") for i in range(1, 9)]
        path = self.dir / "p.csv"
        path.write_text("\n".join([HEADER] + lines) + "\n")
        got = positions.align(session([96] * 8), positions.read_positions(path))
        self.assertEqual(got.count("BACK"), 8)

    @unittest.skipUnless(hasattr(time, "tzset"), "needs tzset")
    def test_daylight_saving_change_during_the_recording(self):
        self.timezone("America/New_York")
        start = datetime(2025, 11, 2, 0, 30)       # clocks go back at 02:00
        n = 4 * 3600
        rec = positions.read_positions(write(self.dir / "p.csv", ["BACK"] * (n - 1) + ["LEFT"],
                                             round(start.timestamp() * 1000)))
        got = positions.align(session([96] * n, start), rec)
        self.assertEqual((got[-1], got.count(None)), ("LEFT", 0))

    @unittest.skipUnless(hasattr(time, "tzset"), "needs tzset")
    def test_start_in_the_repeated_hour_takes_the_one_with_more_readings(self):
        self.timezone("America/New_York")
        start = datetime(2025, 11, 2, 1, 30)
        s = session([96] * 7200, start)
        for fold in (0, 1):
            folder = self.dir / str(fold)
            folder.mkdir()
            path = write(folder / "p.csv", ["LEFT"] + ["BACK"] * 7199,
                         round(start.replace(fold=fold).timestamp() * 1000))
            rec = positions.read_positions(path)
            got = positions.align(s, rec)
            self.assertEqual((got[0], got.count("BACK"), got.count(None)), ("LEFT", 7199, 0))
            self.assertEqual(positions.covered_s(s, rec), 7200)
            self.assertEqual(positions.find_match(s, folder), path)
            shifted = positions.align(s, rec, offset_s=10)
            self.assertEqual((shifted.index("LEFT"), shifted.count(None)), (10, 10))

    @unittest.skipUnless(hasattr(time, "tzset"), "needs tzset")
    def test_start_in_the_repeated_hour_counts_readings_not_the_span(self):
        self.timezone("America/New_York")
        start = datetime(2025, 11, 2, 1, 30)
        s = session([96] * 3600, start)
        # both hours are inside the recording, but only the second has a sensor reading
        path = write(self.dir / "p.csv", [""] * 3600 + ["RIGHT"] * 3600, round(start.timestamp() * 1000))
        self.assertEqual(positions.align(s, positions.read_positions(path)), ["RIGHT"] * 3600)
        self.assertEqual(positions.find_match(s, self.dir), path)
        # equally good: the earlier hour
        write(path, ["LEFT"] * 3600 + ["RIGHT"] * 3600, round(start.timestamp() * 1000))
        self.assertEqual(positions.align(s, positions.read_positions(path)), ["LEFT"] * 3600)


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
        self.assertEqual([o for _, o, _ in loaded], [-90, 180])

    def test_flip_undoes_wearing_the_phone_screen_inward(self):
        for x, y, z in ((0, 0, G), (0, 0, -G), (G, 0, 0), (-G, 0, 0), (0, G, 0), (3, 4, 5), (-3, 4, -5)):
            inward = (-x if x else 0.0, y, -z if z else 0.0)       # what that phone measures
            self.assertEqual(positions.somnopose_angles(inward, flip=True),
                             positions.somnopose_angles((x, y, z)))

    @unittest.skipUnless(os.name == "posix", "needs POSIX file modes")
    def test_export_is_private_and_replaces_a_symlink(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        self.export(["BACK"])
        out = self.dir / "out.csv"
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        out.chmod(0o644)                                           # from an earlier version
        self.export(["BACK"])
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        victim = self.dir / "victim"
        victim.write_text("untouched")
        out.unlink()
        out.symlink_to(victim)
        self.export(["BACK"])
        self.assertEqual((victim.read_text(), out.is_symlink()), ("untouched", False))
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)

    def test_a_failed_export_leaves_the_old_file_and_no_temporary_one(self):
        self.export(["BACK"])
        before = sorted(self.dir.iterdir()), (self.dir / "out.csv").read_bytes()
        rec = positions.Recording(Path("x"), [positions.Reading(START_MS, "BACK", (0.0, 0.0, G)),
                                              positions.Reading(START_MS, "BACK", ("?", 0, 0))], 0)
        with self.assertRaises(TypeError):
            positions.export_somnopose(rec, self.dir / "out.csv")
        self.assertEqual((sorted(self.dir.iterdir()), (self.dir / "out.csv").read_bytes()), before)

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


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "needs bash")
class PullScript(Temp):
    def test_pulled_files_are_private(self):
        script = Path(__file__).resolve().parents[2] / "position-logger-android" / "pull_sessions.sh"
        adb = self.dir / "bin" / "adb"              # stands in for the phone; -a copies its file modes
        adb.parent.mkdir()
        adb.write_text('#!/bin/sh\nfor dest; do :; done\n'
                       'for n in 1 2; do echo new > "$dest/pos_$n.csv"; chmod 666 "$dest/pos_$n.csv"; done\n')
        adb.chmod(0o755)
        dest, victim = self.dir / "a folder", self.dir / "victim"
        dest.mkdir()
        victim.write_text("untouched")
        (dest / "pos_1.csv").symlink_to(victim)
        for name in ("pos_0.csv", "other.csv"):
            (dest / name).write_text("old")
            (dest / name).chmod(0o644)
        subprocess.run(["bash", str(script), str(dest)], check=True, capture_output=True,
                       env={**os.environ, "PATH": f"{adb.parent}:{os.environ['PATH']}"})
        self.assertEqual({p.name: stat.S_IMODE(p.lstat().st_mode) for p in dest.iterdir()},
                         {"pos_0.csv": 0o600, "pos_1.csv": 0o600, "pos_2.csv": 0o600, "other.csv": 0o644})
        self.assertEqual((victim.read_text(), (dest / "pos_1.csv").read_text()), ("untouched", "new\n"))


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
