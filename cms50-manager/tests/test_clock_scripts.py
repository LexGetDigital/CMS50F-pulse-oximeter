"""sync_clock.sh and pull_sessions.sh against a scripted phone (a fake adb)."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "position-logger-android"

# The phone started $UPTIME_H hours ago. Its PC time is $DRIFT_MS ahead, or "unsynced".
# $AGE_MS is empty for an app version that doesn't report it.
ADB = r"""#!/usr/bin/env bash
echo "$*" >> "$CALLS"
elapsed=$(($(date +%s%3N) - BOOT_MS))
reply() {
    echo "Broadcasting: Intent { act=x }"
    printf 'Broadcast completed: result=0, data="recording=false samples=0 file= elapsed_ms=%s pc_epoch_ms=%s%s doze_exempt=true error="\r\n' \
        "$elapsed" "$1" "$2"
}
case "$*" in
    pull*) for dest; do :; done; echo x > "$dest/pos_1.csv" ;;
    *whitelist*) ;;
    *"/proc/uptime") printf '%d.%02d 1.00\r\n' $((elapsed / 1000)) $((elapsed % 1000 / 10)) ;;
    *STATUS) [ -z "$NO_STATUS" ] || exit 1
        if [ "$DRIFT_MS" = unsynced ]; then reply unsynced "${AGE_MS:+ sync_age_ms=unsynced}"
        else reply $((BOOT_MS + elapsed + DRIFT_MS)) "${AGE_MS:+ sync_age_ms=$AGE_MS}"; fi ;;
    *SYNC_CLOCK*) reply "$(date +%s%3N)" " sync_age_ms=5" ;;
    *) echo "unexpected: $*" >&2; exit 1 ;;
esac
"""


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "needs bash")
class ClockScripts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        adb = self.dir / "bin" / "adb"
        adb.parent.mkdir()
        adb.write_text(ADB)
        adb.chmod(0o755)

    def run_script(self, name, *args, drift=0, age_h=1, age_ms=None, uptime_h=100, no_status=False):
        """Run a script; returns its output, then its warnings. Fails if the script does."""
        now = int(subprocess.run(["date", "+%s%3N"], check=True, capture_output=True, text=True).stdout)
        calls = self.dir / "calls"
        calls.unlink(missing_ok=True)
        r = subprocess.run(["bash", str(SCRIPTS / name), *args], capture_output=True, text=True, env={
            **os.environ, "PATH": f"{self.dir / 'bin'}:{os.environ['PATH']}", "CALLS": str(calls),
            "BOOT_MS": str(now - uptime_h * 3_600_000), "DRIFT_MS": str(drift),
            "AGE_MS": str(age_ms) if age_ms is not None else "" if age_h is None else str(age_h * 3_600_000),
            "NO_STATUS": "1" if no_status else ""})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.calls = calls.read_text().splitlines()
        return r.stdout, r.stderr

    def pull(self, **kw):
        out = self.run_script("pull_sessions.sh", str(self.dir / "out"), **kw)
        self.assertTrue((self.dir / "out" / "pos_1.csv").exists())
        self.assertFalse(any("SYNC_CLOCK" in c for c in self.calls))     # only looks
        return out

    def drift(self, text):
        value, side = re.search(r"(\d+\.\d{3}) s (ahead of|behind) this PC's", text).groups()
        return float(value) if side == "ahead of" else -float(value)

    # ----- sync_clock.sh -----
    def test_sync_reports_the_drift_since_the_last_one(self):
        for ms, shift in ((5400, "-5"), (-3600, "4")):
            out, err = self.run_script("sync_clock.sh", drift=ms, age_h=9)
            self.assertAlmostEqual(self.drift(out), ms / 1000, delta=0.3)
            self.assertIn("last synced 9 h ago", out)
            self.assertIn(f"from 0 to {shift} s", err)
            self.assertRegex(out, r"synced: .*round trip \d+ ms, uncertainty about \d+ ms")
            status, sync = [next(i for i, c in enumerate(self.calls) if a in c) for a in ("STATUS", "SYNC_CLOCK")]
            self.assertLess(status, sync)

    def test_sync_sends_a_matching_pair_of_times(self):
        self.run_script("sync_clock.sh", uptime_h=7)
        sync, = [c for c in self.calls if "SYNC_CLOCK" in c]
        pc, elapsed = map(int, re.search(r"--el pc_epoch_ms (\d+) --el elapsed_ms (\d+)$", sync).groups())
        self.assertAlmostEqual(elapsed, 7 * 3_600_000, delta=30_000)
        self.assertGreater(pc, elapsed)

    def test_small_drift_is_shown_without_a_warning(self):
        out, err = self.run_script("sync_clock.sh", drift=-900, age_h=None)
        self.assertAlmostEqual(self.drift(out), -0.9, delta=0.3)
        self.assertNotIn("h ago", out)
        self.assertEqual(err, "")

    def test_first_sync_has_nothing_to_compare(self):
        out, err = self.run_script("sync_clock.sh", drift="unsynced")
        self.assertIn("no drift to report", out)
        self.assertIn("synced: phone app says", out)
        self.assertEqual(err, "")

    def test_sync_goes_ahead_without_a_status(self):
        out, _ = self.run_script("sync_clock.sh", no_status=True)
        self.assertIn("couldn't read the phone's clock", out)
        self.assertIn("synced: phone app says", out)

    # ----- pull_sessions.sh -----
    def test_pull_with_a_good_clock(self):
        out, err = self.pull(drift=300, age_h=23)
        self.assertIn("last synced 23 h ago\n", out)
        self.assertAlmostEqual(self.drift(out), 0.3, delta=0.3)
        self.assertEqual(err, "")

    def test_pull_warns_about_drift(self):
        _, err = self.pull(drift=2600, age_h=9)
        self.assertIn("has drifted", err)
        self.assertIn("from 0 to -3 s", err)
        self.assertNotIn("h old", err)

    def test_pull_warns_about_an_old_sync(self):
        _, err = self.pull(age_h=30)
        self.assertIn("last clock sync is 30 h old", err)
        self.assertNotIn("drifted", err)

    def test_stale_from_exactly_24_hours(self):
        self.assertEqual(self.pull(age_ms=86_399_999)[1], "")
        self.assertEqual(self.pull(age_ms=86_399_000)[1], "")
        self.assertIn("last clock sync is 24 h old", self.pull(age_ms=86_400_000)[1])
        self.assertIn("up to 24 h old", self.pull(age_h=None, uptime_h=24)[1])

    def test_pull_from_an_app_that_does_not_report_the_age(self):
        out, err = self.pull(age_h=None, uptime_h=50)
        self.assertIn("time of the last sync unknown", out)
        self.assertIn("up to 50 h old", err)
        self.assertEqual(self.pull(age_h=None, uptime_h=5)[1], "")

    def test_pull_warns_about_an_unsynced_phone(self):
        _, err = self.pull(drift="unsynced")
        self.assertIn("isn't synced", err)

    def test_pull_succeeds_if_the_clock_cannot_be_checked(self):
        _, err = self.pull(no_status=True)
        self.assertEqual(err, "warning: couldn't check the phone's clock\n")
