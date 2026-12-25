package com.cms50.poslogger;

import android.app.Notification;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.hardware.Sensor;
import android.hardware.SensorEvent;
import android.hardware.SensorEventListener;
import android.hardware.SensorManager;
import android.os.BatteryManager;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.PowerManager;
import android.os.SystemClock;
import android.util.Log;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;

/**
 * Writes the newest accelerometer reading once a second, screen on or off. The sensor, the
 * timer and the file are only touched on the worker thread.
 */
public class LoggerService extends Service implements SensorEventListener {
    private static final String TAG = "poslogger";
    private static final long PERIOD_MS = 1000;
    private static final int SYNC_EVERY_ROWS = 10;

    // Read by the activity and the adb receiver, which run in the same process.
    static volatile boolean recording;
    static volatile long startedElapsed;
    static volatile int samples;
    static volatile String file = "";
    static volatile String error = "";

    private HandlerThread thread;
    private Handler handler;
    private PowerManager.WakeLock wakeLock;
    private SensorManager sensors;
    private FileOutputStream out;
    private float[] latest;  // null once written, so a silent sensor shows up as blanks
    private long nextTick;

    private final Runnable tick = new Runnable() {
        @Override public void run() {
            writeRow();
        }
    };

    @Override public IBinder onBind(Intent intent) {
        return null;
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        if (thread != null) return START_STICKY;
        PendingIntent open = PendingIntent.getActivity(
                this, 0, new Intent(this, MainActivity.class), 0);
        startForeground(1, new Notification.Builder(this)
                .setSmallIcon(android.R.drawable.ic_menu_compass)
                .setContentTitle("Logging sleep position")
                .setContentText("Tap to open")
                .setContentIntent(open)
                .setOngoing(true)
                .build());
        wakeLock = ((PowerManager) getSystemService(POWER_SERVICE))
                .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "poslogger:recording");
        wakeLock.acquire();

        samples = 0;
        error = "";
        file = "";
        startedElapsed = SystemClock.elapsedRealtime();
        recording = true;
        thread = new HandlerThread("poslogger");
        thread.start();
        handler = new Handler(thread.getLooper());
        handler.post(new Runnable() {
            @Override public void run() {
                begin();
            }
        });
        return START_STICKY;  // if Android kills the process, it restarts into a new file
    }

    private void begin() {
        try {
            File base = getExternalFilesDir(null);
            if (base == null) throw new IOException("storage unavailable");
            File dir = new File(base, "sessions");
            if (!dir.isDirectory() && !dir.mkdirs()) throw new IOException("can't create " + dir);
            Long pc = ClockSync.pcTime(this, SystemClock.elapsedRealtime());
            File f = new File(dir, Core.fileName(pc != null ? pc : System.currentTimeMillis()));
            if (f.exists()) throw new IOException(f.getName() + " already exists");
            out = new FileOutputStream(f);
            file = f.getName();
            write(Core.HEADER + "\n");

            sensors = (SensorManager) getSystemService(SENSOR_SERVICE);
            Sensor accel = sensors.getDefaultSensor(Sensor.TYPE_ACCELEROMETER);
            if (accel == null || !sensors.registerListener(
                    this, accel, SensorManager.SENSOR_DELAY_NORMAL, handler)) {
                throw new IOException("no accelerometer");
            }
        } catch (IOException e) {
            fail(e);
            return;
        }
        nextTick = SystemClock.uptimeMillis() + PERIOD_MS;
        handler.postAtTime(tick, nextTick);
    }

    @Override public void onSensorChanged(SensorEvent e) {
        latest = new float[] {e.values[0], e.values[1], e.values[2]};
    }

    @Override public void onAccuracyChanged(Sensor sensor, int accuracy) {}

    private void writeRow() {
        long elapsed = SystemClock.elapsedRealtime();
        try {
            ClockSync.Sync sync = ClockSync.last(this);
            write(Core.row(sync == null ? null : sync.pcTime(elapsed), System.currentTimeMillis(),
                    elapsed, latest, battery(this), sync == null ? null : sync.ageMs(elapsed)));
            latest = null;
            samples++;
            if (samples % SYNC_EVERY_ROWS == 0) out.getFD().sync();
        } catch (IOException e) {
            fail(e);
            return;
        }
        // Keep to the original schedule. Seconds missed by a late tick stay missing.
        long now = SystemClock.uptimeMillis();
        do {
            nextTick += PERIOD_MS;
        } while (nextTick <= now);
        handler.postAtTime(tick, nextTick);
    }

    private void write(String s) throws IOException {
        out.write(s.getBytes(StandardCharsets.UTF_8));
    }

    private void fail(IOException e) {
        Log.e(TAG, "logging stopped", e);
        error = String.valueOf(e.getMessage());
        stopSelf();
    }

    private void finish() {
        handler.removeCallbacks(tick);
        if (sensors != null) sensors.unregisterListener(this);
        if (out == null) return;
        try {
            out.getFD().sync();
            out.close();
        } catch (IOException e) {
            Log.e(TAG, "closing the file", e);
            error = String.valueOf(e.getMessage());
        }
    }

    @Override public void onDestroy() {
        if (thread != null) {
            handler.post(new Runnable() {
                @Override public void run() {
                    finish();
                }
            });
            thread.quitSafely();
            try {
                thread.join(3000);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
            wakeLock.release();
        }
        recording = false;
        super.onDestroy();
    }

    /** Battery percentage, or -1 if unknown. */
    static int battery(Context c) {
        Intent i = c.getApplicationContext().registerReceiver(
                null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
        if (i == null) return -1;
        int level = i.getIntExtra(BatteryManager.EXTRA_LEVEL, -1);
        int scale = i.getIntExtra(BatteryManager.EXTRA_SCALE, -1);
        return level < 0 || scale <= 0 ? -1 : 100 * level / scale;
    }

    /** False if Android may suspend logging when the phone lies still for a long time. */
    static boolean dozeExempt(Context c) {
        return ((PowerManager) c.getSystemService(POWER_SERVICE))
                .isIgnoringBatteryOptimizations(c.getPackageName());
    }
}
