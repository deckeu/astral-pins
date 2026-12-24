package io.github.deckeu.astralpins;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.widget.Toast;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.IOException;

/** Looks for a newer version once a day. It only suggests it: the user downloads and installs. */
final class Updates {
    private static final String PAGE = "https://github.com/deckeu/astral-pins/releases/latest";
    private static final long DAY_MS = 24 * 3600 * 1000L, RETRY_MS = 3600 * 1000L;

    static String current(Context c) {
        try {
            return c.getPackageManager().getPackageInfo(c.getPackageName(), 0).versionName;
        } catch (PackageManager.NameNotFoundException e) {
            throw new IllegalStateException(e);
        }
    }

    /** The newer version found last, or null. */
    static String available(Context c, Store store) {
        String v = store.latest();
        return store.updates() && newer(v, current(c)) ? v : null;
    }

    /** Asks if it's time to, then runs done on the UI thread. */
    static void check(Activity a, Store store, Runnable done) {
        long now = System.currentTimeMillis(), since = now - store.askedAt();
        if (!store.updates() || since >= 0 && since < DAY_MS) return;
        store.askedAt(now - DAY_MS + RETRY_MS);     // in case it fails
        new Thread(() -> {
            try {
                Net.Reply r = Net.latestRelease();
                if (r.status != 200) return;
                String tag = new JSONObject(r.body).getString("tag_name");
                String v = tag.startsWith("v") ? tag.substring(1) : tag;
                if (!v.matches("[0-9]{1,4}([.][0-9]{1,4}){2}")) return;
                store.latest(v);
                store.askedAt(now);
                a.runOnUiThread(done);
            } catch (IOException | JSONException ignored) { }   // no internet: next time
        }, "updates").start();
    }

    static boolean newer(String v, String than) {
        if (v.isEmpty()) return false;
        String[] a = v.split("[.]"), b = than.split("[.]");
        for (int i = 0; i < 3; i++) {
            int d = Integer.parseInt(a[i]) - Integer.parseInt(b[i]);
            if (d != 0) return d > 0;
        }
        return false;
    }

    static void open(Activity a) {
        try {
            a.startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(PAGE)));
        } catch (ActivityNotFoundException e) {
            Toast.makeText(a, "No browser found. The page is " + PAGE, Toast.LENGTH_LONG).show();
        }
    }

    private Updates() {}
}
