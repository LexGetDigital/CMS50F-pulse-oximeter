package com.cms50.poslogger;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.SystemClock;

/** adb commands. Each one answers in the broadcast result, which `am broadcast` prints. */
public class CommandReceiver extends BroadcastReceiver {
    private static final String PREFIX = "com.cms50.poslogger.";

    @Override public void onReceive(Context c, Intent intent) {
        String action = String.valueOf(intent.getAction());
        String reply;
        if (action.equals(PREFIX + "SYNC_CLOCK")) {
            // elapsed_ms is optional: the phone's elapsedRealtime at pc_epoch_ms. Without it
            // the time the broadcast took to arrive (about a second) becomes clock error.
            String problem = ClockSync.save(c, intent.getLongExtra("pc_epoch_ms", 0),
                    intent.getLongExtra("elapsed_ms", SystemClock.elapsedRealtime()));
            reply = problem == null ? status(c) : "error: " + problem;
        } else if (action.equals(PREFIX + "START")) {
            c.startService(new Intent(c, LoggerService.class));
            reply = "starting";
        } else if (action.equals(PREFIX + "STOP")) {
            c.stopService(new Intent(c, LoggerService.class));
            reply = "stopping";
        } else {
            reply = status(c);
        }
        if (isOrderedBroadcast()) setResultData(reply);
    }

    private static String status(Context c) {
        long elapsed = SystemClock.elapsedRealtime();
        ClockSync.Sync sync = ClockSync.last(c);
        return "recording=" + LoggerService.recording
                + " samples=" + LoggerService.samples
                + " file=" + LoggerService.file
                + " elapsed_ms=" + elapsed
                + " pc_epoch_ms=" + (sync == null ? "unsynced" : sync.pcTime(elapsed))
                + " sync_age_ms=" + (sync == null ? "unsynced" : sync.ageMs(elapsed))
                + " doze_exempt=" + LoggerService.dozeExempt(c)
                + " error=" + LoggerService.error;
    }
}
