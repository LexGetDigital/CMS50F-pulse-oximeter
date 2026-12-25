package com.cms50.poslogger;

import android.content.Context;
import android.content.SharedPreferences;
import android.os.SystemClock;

import java.io.BufferedReader;
import java.io.FileReader;
import java.io.IOException;

/**
 * PC time derived from one (PC time, elapsedRealtime) pair. elapsedRealtime restarts at
 * zero when the phone boots, so a sync counts only for the boot it was made in.
 */
final class ClockSync {
    private static final long MAX_AGE_MS = 60_000;

    private ClockSync() {}

    private static SharedPreferences prefs(Context c) {
        return c.getSharedPreferences("clock_sync", Context.MODE_PRIVATE);
    }

    private static String bootId() {
        try (BufferedReader r = new BufferedReader(
                new FileReader("/proc/sys/kernel/random/boot_id"))) {
            return r.readLine();
        } catch (IOException e) {
            return null;
        }
    }

    /** Store a sync. Returns null on success, otherwise what was wrong with it. */
    static String save(Context c, long pcMs, long elapsedMs) {
        long now = SystemClock.elapsedRealtime();
        if (pcMs <= 0) return "missing pc_epoch_ms";
        if (elapsedMs > now || elapsedMs < now - MAX_AGE_MS) return "elapsed_ms isn't recent";
        String boot = bootId();
        if (boot == null) return "can't read the boot ID";
        boolean ok = prefs(c).edit().putLong("pc_epoch_ms", pcMs)
                .putLong("elapsed_ms", elapsedMs).putString("boot_id", boot).commit();
        return ok ? null : "couldn't save";
    }

    /** One moment on both clocks. */
    static final class Sync {
        private final long pcMs, elapsedMs;

        private Sync(long pcMs, long elapsedMs) {
            this.pcMs = pcMs;
            this.elapsedMs = elapsedMs;
        }

        long pcTime(long atElapsedMs) {
            return pcMs + ageMs(atElapsedMs);
        }

        long ageMs(long atElapsedMs) {
            return atElapsedMs - elapsedMs;
        }
    }

    /** The last sync, or null if there was none since the last boot. */
    static Sync last(Context c) {
        SharedPreferences p = prefs(c);
        String boot = p.getString("boot_id", null);
        if (boot == null || !boot.equals(bootId())) return null;
        return new Sync(p.getLong("pc_epoch_ms", 0), p.getLong("elapsed_ms", 0));
    }

    /** PC time at the given elapsedRealtime, or null if not synced since the last boot. */
    static Long pcTime(Context c, long elapsedMs) {
        Sync s = last(c);
        return s == null ? null : s.pcTime(elapsedMs);
    }
}
