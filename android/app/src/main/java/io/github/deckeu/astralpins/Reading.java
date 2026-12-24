package io.github.deckeu.astralpins;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;

/** One reply of the PC. */
final class Reading {
    static final double STALE_S = 5;

    static final class Source {
        String key, title, error, info = "";
        double age, watts, totalA;
        int level;
        String[] labels = {};
        float[] amps = {}, volts = {};
        boolean live() { return amps.length > 0 && age <= STALE_S; }
    }

    String name, id;
    float warn, limit;
    int intervalMs;                                 // how often the PC measures
    final List<Source> sources = new ArrayList<>();

    int level() {
        int l = 0;
        for (Source s : sources) if (s.live()) l = Math.max(l, s.level);
        return l;
    }

    static Reading parse(String json) throws JSONException {
        JSONObject o = new JSONObject(json);
        if (o.getInt("v") != 1) throw new JSONException("unknown version");
        Reading r = new Reading();
        r.name = o.getString("name");
        r.id = o.getString("id");
        r.warn = (float) o.getDouble("warn_a");
        r.limit = (float) o.getDouble("limit_a");
        r.intervalMs = o.optInt("interval_ms", 1000);
        JSONArray list = o.getJSONArray("sources");
        for (int i = 0; i < list.length(); i++) {
            JSONObject j = list.getJSONObject(i);
            Source s = new Source();
            s.key = j.getString("key");
            s.title = j.getString("title");
            s.age = j.getDouble("age");
            s.error = j.optString("error", "");
            JSONArray pins = j.optJSONArray("pins");
            int n = pins == null ? 0 : pins.length();
            s.labels = new String[n];
            s.amps = new float[n];
            s.volts = new float[n];
            for (int k = 0; k < n; k++) {
                JSONArray pin = pins.getJSONArray(k);
                s.labels[k] = "P" + pin.getInt(0);
                s.volts[k] = (float) pin.getDouble(1);
                s.amps[k] = (float) pin.getDouble(2);
            }
            s.level = j.optInt("level");
            s.watts = j.optDouble("total_w", 0);
            s.totalA = j.optDouble("total_a", 0);
            s.info = info(j);
            r.sources.add(s);
        }
        return r;
    }

    private static String info(JSONObject j) throws JSONException {
        JSONArray faults = j.optJSONArray("faults"), temps = j.optJSONArray("temps");
        StringBuilder b = new StringBuilder();
        if (faults != null && faults.length() > 0) {
            for (int i = 0; i < faults.length(); i++)
                b.append(i == 0 ? "Fault: " : ", ").append(faults.getString(i));
        } else if (temps != null) {
            for (int i = 0; i < temps.length(); i++) {
                JSONArray t = temps.getJSONArray(i);
                if (!t.isNull(1)) b.append(b.length() == 0 ? "" : "   ").append(t.getString(0))
                        .append(' ').append(Math.round(t.getDouble(1))).append('°');
            }
        }
        return b.toString();
    }
}
