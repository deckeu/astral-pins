package io.github.deckeu.astralpins;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.graphics.Typeface;
import android.media.AudioManager;
import android.media.ToneGenerator;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.text.TextUtils;
import android.view.DisplayCutout;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.widget.ImageButton;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.IOException;

/** The live display. Without a saved PC it hands over to the setup. */
public class MainActivity extends Activity {
    private static final long CALM_MS = 10_000;     // this long without critical re-arms the alarm
    private static final long ALARM_EVERY_MS = 2000;

    private final Handler ui = new Handler(Looper.getMainLooper());
    private Store store;
    private Store.Pc pc;
    private volatile int interval;                  // ms; follows the PC unless set otherwise
    private long lastDrawn;
    private TextView title, unit, mode;
    private DashView dash;
    private volatile Thread poller;
    private ToneGenerator tone;

    private long lastOk;                            // 0: nothing received since opening
    private Reading reading;
    private boolean silenced, warned;
    private long lastCritical, lastWarning, lastAlarm;

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        store = new Store(this);
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        LinearLayout bar = new LinearLayout(this);
        bar.setGravity(Gravity.CENTER_VERTICAL);
        bar.setPadding(Ui.dp(this, 16), 0, Ui.dp(this, 4), 0);
        title = new TextView(this);
        title.setTextSize(15);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        title.setSingleLine();
        title.setEllipsize(TextUtils.TruncateAt.END);
        bar.addView(title, new LinearLayout.LayoutParams(0, -2, 1));
        unit = barButton(bar, () -> {
            dash.inAmps = !dash.inAmps;
            store.inAmps(dash.inAmps);
        });
        mode = barButton(bar, () -> {
            dash.view = (dash.view + 1) % DashView.VIEWS.length;
            store.view(dash.view);
        });
        ImageButton settings = new ImageButton(this, null, android.R.attr.borderlessButtonStyle);
        settings.setImageResource(R.drawable.ic_settings);
        settings.setContentDescription("Settings");
        settings.setOnClickListener(v -> startActivity(new Intent(this, SettingsActivity.class)));
        int size = Ui.dp(this, 48);
        bar.addView(settings, new LinearLayout.LayoutParams(size, size));
        root.addView(bar, new LinearLayout.LayoutParams(-1, -2));
        dash = new DashView(this);
        dash.view = store.view();
        dash.inAmps = store.inAmps();
        dash.setOnClickListener(v -> silence());
        root.addView(dash, new LinearLayout.LayoutParams(-1, 0, 1));
        root.setOnApplyWindowInsetsListener((v, in) -> {
            int l = in.getSystemWindowInsetLeft(), t = in.getSystemWindowInsetTop(),
                    r = in.getSystemWindowInsetRight(), d = in.getSystemWindowInsetBottom();
            if (Build.VERSION.SDK_INT >= 28 && in.getDisplayCutout() != null) {
                DisplayCutout c = in.getDisplayCutout();
                l = Math.max(l, c.getSafeInsetLeft());
                t = Math.max(t, c.getSafeInsetTop());
                r = Math.max(r, c.getSafeInsetRight());
                d = Math.max(d, c.getSafeInsetBottom());
            }
            v.setPadding(l, t, r, d);
            return in;
        });
        setContentView(root);
    }

    private TextView barButton(LinearLayout bar, Runnable action) {
        TextView t = new TextView(this);
        t.setTextSize(15);
        t.setTextColor(Ui.FG);
        t.setTypeface(Typeface.DEFAULT_BOLD);
        t.setGravity(Gravity.CENTER);
        t.setMinHeight(Ui.dp(this, 48));
        t.setPadding(Ui.dp(this, 12), 0, Ui.dp(this, 12), 0);
        t.setOnClickListener(v -> { action.run(); show(); });
        bar.addView(t);
        return t;
    }

    @Override protected void onStart() {
        super.onStart();
        pc = store.pc();
        if (pc == null) {
            startActivity(new Intent(this, FindActivity.class));
            finish();
            return;
        }
        interval = store.intervalMs();
        dash.start(interval);
        lastOk = 0;
        reading = null;
        silenced = warned = false;
        Thread t = new Thread(() -> poll(Thread.currentThread()), "poll");
        poller = t;
        t.start();
        ui.post(tick);
        Updates.check(this, store, this::suggestUpdate);
        suggestUpdate();
    }

    /** Once per version, and never over an alarm. */
    private void suggestUpdate() {
        String v = Updates.available(this, store);
        if (v == null || v.equals(store.suggested()) || poller == null || dash.level > 0) return;
        store.suggested(v);
        new AlertDialog.Builder(this)
                .setTitle("Version " + v + " is available")
                .setMessage("You have " + Updates.current(this) + ". Download the file ending in "
                        + "“android.apk” and open it; this phone stays connected to your PC.\n\n"
                        + "Update astral-pins on the PC, too.")
                .setPositiveButton("Open download page", (d, w) -> Updates.open(this))
                .setNegativeButton("Later", null).show();
    }

    @Override protected void onStop() {
        super.onStop();
        poller = null;
        ui.removeCallbacks(tick);
        keepAwake(false);
        if (tone != null) { tone.release(); tone = null; }
    }

    @Override public void onWindowFocusChanged(boolean focus) {
        super.onWindowFocusChanged(focus);
        if (focus) getWindow().getDecorView().setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY | View.SYSTEM_UI_FLAG_FULLSCREEN
                | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION);
    }

    // --- polling thread
    private void poll(Thread me) {
        Store.Pc at = pc;
        while (poller == me) {
            long t0 = SystemClock.elapsedRealtime();
            String problem = null;
            try {
                Net.Reply r = Net.state(at.host, at.port, at.code);
                if (r.status == 200) {
                    Reading got = Reading.parse(r.body);
                    ui.post(() -> { if (poller == me) received(got); });
                } else {
                    problem = r.status == 401 ? "The PC no longer accepts this phone's code.\n"
                            + "Forget the PC in the settings and connect again."
                            : r.status == 429 ? "The PC refuses this phone for a minute after too "
                            + "many wrong codes." : "The PC answered with error " + r.status + ".";
                }
            } catch (JSONException e) {
                problem = "The PC's answer can't be read. Update astral-pins on both devices.";
            } catch (IOException e) {
                Store.Pc moved = locate(at);
                if (moved != null && poller == me) {
                    at = moved;
                    store.save(moved);
                    continue;
                }
                problem = "Looking for " + at.name + "…\nIs it on and in the same network? Its tray "
                        + "window must say “Phone app is on”.";
            }
            if (problem != null) {
                String text = problem;
                ui.post(() -> { if (poller == me) dash.problem = text; });
            }
            long wait = interval - (SystemClock.elapsedRealtime() - t0);
            if (problem != null) wait = Math.max(wait, 3000);
            SystemClock.sleep(Math.max(5, wait));
        }
    }

    /** The saved PC under a new address (routers change them), or null. */
    private static Store.Pc locate(Store.Pc old) {
        Store.Pc[] hit = {null};
        try {
            Net.find(1500, (address, json) -> {
                try {
                    JSONObject o = new JSONObject(json);
                    int port = o.getInt("port");
                    if (o.getString("id").equals(old.id)
                            && (!address.equals(old.host) || port != old.port))
                        hit[0] = old.at(address, port);
                } catch (JSONException ignored) { }
            });
        } catch (IOException ignored) { }           // no network at the moment
        return hit[0];
    }

    // --- UI thread
    private void received(Reading r) {
        reading = r;
        lastOk = SystemClock.elapsedRealtime();
        store.pcMs(r.intervalMs);
        if (interval != store.intervalMs()) {
            interval = store.intervalMs();
            dash.start(interval);
        }
        dash.update(r);
        // Every reading reaches the alarm and the graphs; drawing more often helps nobody.
        if (lastOk - lastDrawn >= 100 || r.level() != dash.level) show();
    }

    private final Runnable tick = new Runnable() {
        @Override public void run() {
            show();
            dash.setContentDescription(dash.describe());
            ui.postDelayed(this, 1000);
        }
    };

    private void show() {
        long now = lastDrawn = SystemClock.elapsedRealtime();
        boolean connected = lastOk != 0 && now - lastOk <= interval + 5000L;
        int level = connected ? reading.level() : 0;
        title.setText(connected ? "●  " + reading.name : "○  " + pc.name + " – not connected");
        title.setTextColor(connected ? Ui.GREEN : Ui.AMBER);
        mode.setText("Show " + DashView.VIEWS[(dash.view + 1) % DashView.VIEWS.length]);
        unit.setVisibility(dash.view == DashView.STACK ? View.VISIBLE : View.GONE);
        unit.setText(dash.inAmps ? "In watts" : "In amps");
        keepAwake(connected);
        dash.connected = connected;
        alarm(level, now);
        dash.level = level;
        dash.silenced = silenced;
        dash.invalidate();
    }

    /** The screen stays on only while readings arrive, so it can sleep once the PC is off. */
    private void keepAwake(boolean on) {
        int flag = WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON;
        if (on) getWindow().addFlags(flag);
        else getWindow().clearFlags(flag);
    }

    private void alarm(int level, long now) {
        if (level == 2) lastCritical = now;
        else if (now - lastCritical > CALM_MS) silenced = false;
        if (level >= 1) lastWarning = now;
        else if (now - lastWarning > CALM_MS) warned = false;
        boolean ring = level == 2 ? !silenced && now - lastAlarm >= ALARM_EVERY_MS - 200
                : level == 1 && !warned;
        if (level >= 1) warned = true;
        if (!ring || !store.sound()) return;
        lastAlarm = now;
        int ms = level == 2 ? 1000 : 400;
        try {
            if (tone == null) tone = new ToneGenerator(AudioManager.STREAM_ALARM, 100);
            tone.startTone(ToneGenerator.TONE_CDMA_ALERT_CALL_GUARD, ms);
        } catch (RuntimeException ignored) { }      // no free audio track; vibration still works
        Vibrator v = getSystemService(Vibrator.class);
        if (v != null) v.vibrate(VibrationEffect.createOneShot(ms, VibrationEffect.DEFAULT_AMPLITUDE));
    }

    private void silence() {
        if (dash.level != 2) return;
        silenced = true;
        if (tone != null) tone.stopTone();
        show();
    }
}
