package com.cms50.poslogger;

import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;
import java.util.TimeZone;

/** Posture and CSV formatting. No Android classes, so build.sh can test it on the PC. */
final class Core {
    static final String HEADER =
            "pc_iso_utc,pc_epoch_ms,phone_epoch_ms,elapsed_ms,ax,ay,az,posture,battery_pct,"
            + "sync_age_s";

    private Core() {}

    /**
     * Posture from the axis closest to vertical. Assumes the phone is on the chest, screen
     * outward, top edge toward the head. A resting accelerometer reads +g on the axis that
     * points up. The screen's +x edge is on the wearer's left, so it points down (ax < 0)
     * when they lie on their left side.
     */
    static String posture(float ax, float ay, float az) {
        float x = Math.abs(ax), y = Math.abs(ay), z = Math.abs(az);
        if (z >= x && z >= y) return az > 0 ? "BACK" : az < 0 ? "STOMACH" : "UNKNOWN";
        if (x >= y) return ax > 0 ? "RIGHT" : "LEFT";
        return ay > 0 ? "UPRIGHT" : "UNKNOWN";  // head-down isn't a sleeping posture
    }

    /**
     * One CSV line. pcMs and syncAgeMs are null when the clock isn't synced, a is null when the sensor
     * delivered nothing since the last row, battery is negative when unknown. All are
     * written as blanks, never as made-up values.
     */
    static String row(Long pcMs, long phoneMs, long elapsedMs, float[] a, int battery,
                      Long syncAgeMs) {
        StringBuilder b = new StringBuilder(112);
        if (pcMs != null) b.append(isoUtc(pcMs)).append(',').append(pcMs.longValue());
        else b.append(',');
        b.append(',').append(phoneMs).append(',').append(elapsedMs).append(',');
        if (a != null) {
            b.append(String.format(Locale.US, "%.4f,%.4f,%.4f,", a[0], a[1], a[2]));
            b.append(posture(a[0], a[1], a[2]));
        } else {
            b.append(",,,");
        }
        b.append(',');
        if (battery >= 0) b.append(battery);
        b.append(',');
        if (syncAgeMs != null) b.append(syncAgeMs / 1000);
        return b.append('\n').toString();
    }

    static String isoUtc(long ms) {
        return format("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", ms);
    }

    static String fileName(long ms) {
        return "pos_" + format("yyyyMMdd_HHmmss", ms) + ".csv";
    }

    private static String format(String pattern, long ms) {
        SimpleDateFormat f = new SimpleDateFormat(pattern, Locale.US);
        f.setTimeZone(TimeZone.getTimeZone("UTC"));
        return f.format(new Date(ms));
    }
}
