package io.github.deckeu.astralpins;

import android.content.Context;
import android.content.SharedPreferences;

/** The saved PC and the settings. */
final class Store {
    static final int[] INTERVALS_MS = {1000, 2000, 5000, 10_000};
    static final int MIN_MS = 100, MAX_MS = 60_000;
    private final SharedPreferences p;

    Store(Context c) { p = c.getSharedPreferences("app", Context.MODE_PRIVATE); }

    static final class Pc {
        final String host, name, id, code;
        final int port;
        Pc(String host, int port, String name, String id, String code) {
            this.host = host; this.port = port; this.name = name; this.id = id; this.code = code;
        }
        Pc at(String newHost, int newPort) { return new Pc(newHost, newPort, name, id, code); }
    }

    Pc pc() {
        String host = p.getString("host", null);
        return host == null ? null : new Pc(host, p.getInt("port", Net.PORT),
                p.getString("name", host), p.getString("id", ""), p.getString("code", ""));
    }

    void save(Pc pc) {
        p.edit().putString("host", pc.host).putInt("port", pc.port).putString("name", pc.name)
                .putString("id", pc.id).putString("code", pc.code).apply();
    }

    /** Settings such as the refresh rate are kept. */
    void forget() {
        p.edit().remove("host").remove("port").remove("name").remove("id").remove("code").apply();
    }

    /** 0: the same as the PC. */
    int chosenMs() {
        int ms = p.getInt("refresh_ms", 0);
        return ms <= 0 ? 0 : Math.max(MIN_MS, ms);
    }
    void chosenMs(int ms) { p.edit().putInt("refresh_ms", ms).apply(); }
    int intervalMs() { return chosenMs() > 0 ? chosenMs() : pcMs(); }
    /** How often the PC measures, as it last said. */
    int pcMs() { return p.getInt("pc_ms", 1000); }
    void pcMs(int ms) {
        ms = Math.max(MIN_MS, Math.min(MAX_MS, ms));
        if (ms != pcMs()) p.edit().putInt("pc_ms", ms).apply();
    }
    boolean updates() { return p.getBoolean("updates", true); }
    void updates(boolean on) { p.edit().putBoolean("updates", on).apply(); }
    /** The newest version GitHub named, when it was asked, and the one already suggested. */
    String latest() { return p.getString("latest", ""); }
    void latest(String v) { p.edit().putString("latest", v).apply(); }
    long askedAt() { return p.getLong("asked_at", 0); }
    void askedAt(long t) { p.edit().putLong("asked_at", t).apply(); }
    String suggested() { return p.getString("suggested", ""); }
    void suggested(String v) { p.edit().putString("suggested", v).apply(); }
    boolean sound() { return p.getBoolean("sound", true); }
    void sound(boolean on) { p.edit().putBoolean("sound", on).apply(); }
    /** One of DashView's views. */
    int view() { return p.getInt("view", p.getBoolean("graphs", false) ? DashView.PINS : DashView.BARS); }
    void view(int v) { p.edit().putInt("view", v).apply(); }
    boolean inAmps() { return p.getBoolean("in_amps", false); }
    void inAmps(boolean on) { p.edit().putBoolean("in_amps", on).apply(); }
}
