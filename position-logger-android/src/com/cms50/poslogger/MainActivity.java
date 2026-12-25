package com.cms50.poslogger;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.drawable.GradientDrawable;
import android.hardware.Sensor;
import android.hardware.SensorEvent;
import android.hardware.SensorEventListener;
import android.hardware.SensorManager;
import android.os.Bundle;
import android.os.Handler;
import android.os.SystemClock;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

/** One dim screen: status, live reading, and a big start/stop button. */
public class MainActivity extends Activity implements SensorEventListener {
    private static final int TEXT = Color.rgb(150, 150, 150);
    private static final int WARN = Color.rgb(200, 120, 0);
    private static final int GO = Color.rgb(0, 60, 25);
    private static final int STOP = Color.rgb(90, 15, 15);

    private final Handler handler = new Handler();
    private TextView state, detail, posture, clock, warning;
    private Button button;
    private float[] reading;

    private final Runnable refresh = new Runnable() {
        @Override public void run() {
            update();
            handler.postDelayed(this, 500);
        }
    };

    @Override protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        WindowManager.LayoutParams p = getWindow().getAttributes();
        p.screenBrightness = 0.08f;
        getWindow().setAttributes(p);
        getWindow().setStatusBarColor(Color.BLACK);
        getWindow().setNavigationBarColor(Color.BLACK);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(Color.BLACK);
        int pad = dp(20);
        root.setPadding(pad, pad, pad, pad);
        state = text(root, 30);
        detail = text(root, 18);
        posture = text(root, 40);
        clock = text(root, 18);
        warning = text(root, 16);
        warning.setTextColor(WARN);

        button = new Button(this);
        button.setTextSize(30);
        button.setTextColor(Color.rgb(200, 200, 200));
        button.setOnClickListener(new View.OnClickListener() {
            @Override public void onClick(View v) {
                Intent i = new Intent(MainActivity.this, LoggerService.class);
                if (LoggerService.recording) stopService(i);
                else startService(i);
            }
        });
        LinearLayout.LayoutParams fill = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, 0, 1);
        fill.topMargin = pad;
        root.addView(button, fill);
        setContentView(root);
    }

    private TextView text(LinearLayout root, int sp) {
        TextView t = new TextView(this);
        t.setTextSize(sp);
        t.setTextColor(TEXT);
        t.setGravity(Gravity.CENTER);
        t.setPadding(0, dp(6), 0, dp(6));
        root.addView(t);
        return t;
    }

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    @Override protected void onResume() {
        super.onResume();
        SensorManager s = (SensorManager) getSystemService(SENSOR_SERVICE);
        s.registerListener(this, s.getDefaultSensor(Sensor.TYPE_ACCELEROMETER),
                SensorManager.SENSOR_DELAY_NORMAL);
        handler.post(refresh);
    }

    @Override protected void onPause() {
        handler.removeCallbacks(refresh);
        ((SensorManager) getSystemService(SENSOR_SERVICE)).unregisterListener(this);
        super.onPause();
    }

    @Override public void onSensorChanged(SensorEvent e) {
        reading = e.values.clone();
    }

    @Override public void onAccuracyChanged(Sensor sensor, int accuracy) {}

    private void update() {
        boolean on = LoggerService.recording;
        long now = SystemClock.elapsedRealtime();
        int battery = LoggerService.battery(this);
        long s = on ? (now - LoggerService.startedElapsed) / 1000 : 0;

        state.setText(on ? "● RECORDING" : "NOT RECORDING");
        detail.setText(String.format(Locale.US, "%d:%02d:%02d   %d samples\nBattery %s",
                s / 3600, s / 60 % 60, s % 60, on ? LoggerService.samples : 0,
                battery < 0 ? "unknown" : battery + "%"));
        posture.setText(reading == null ? "…" : String.format(Locale.US,
                "%s", Core.posture(reading[0], reading[1], reading[2])));
        String xyz = reading == null ? "" : String.format(Locale.US,
                "x %.1f   y %.1f   z %.1f\n", reading[0], reading[1], reading[2]);

        Long pc = ClockSync.pcTime(this, now);
        clock.setText(xyz + (pc == null ? "Clock NOT synced" : "Clock synced: "
                + new SimpleDateFormat("EEE d MMM yyyy HH:mm:ss", Locale.US)
                        .format(new Date(pc))));

        StringBuilder w = new StringBuilder();
        if (!LoggerService.error.isEmpty()) {
            w.append("Logging stopped: ").append(LoggerService.error).append('\n');
        }
        if (pc == null) w.append("Connect to the PC and run sync_clock.sh\n");
        if (!LoggerService.dozeExempt(this)) {
            w.append("Android may pause logging; sync_clock.sh fixes this\n");
        }
        warning.setText(w.toString().trim());

        button.setText(on ? "STOP LOGGING" : "START LOGGING");
        GradientDrawable bg = new GradientDrawable();
        bg.setColor(on ? STOP : GO);
        bg.setCornerRadius(dp(16));
        button.setBackground(bg);
    }
}
