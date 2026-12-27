package io.github.deckeu.astralpins;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.Typeface;
import android.os.SystemClock;
import android.view.GestureDetector;
import android.view.MotionEvent;
import android.view.ScaleGestureDetector;
import android.view.View;

import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.Iterator;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/** Draws one card per sensor; drawn in units of a 400-wide card and scaled to the screen. */
final class DashView extends View {
    static final int BARS = 0, PINS = 1, STACK = 2;
    static final String[] VIEWS = {"bars", "graphs", "stacked"};
    // Pin areas of the stacked graph. None is close to the green, amber and red of the status,
    // and neighbours stay distinct with the common kinds of colour blindness.
    private static final int[] AREAS = {0xFF2A76C3, 0xFFA32C74, 0xFF9583FA, 0xFF08ACB9, 0xFF7444B4, 0xFFD76AC0};
    private static final int SPAN_S = 120, POINTS = 120;    // default time axis: the longer of both
    private static final int KEEP = 7500;                   // samples kept: 12 minutes at 100 ms
    private static final int REPEAT_MS = 900;               // repeats are stored only this often
    private static final int SETTLE_MS = 450;               // numbers and bars change this often
    private static final float SCALE_A = 10, MIN_W = 400, MIN_H = 330, MIN_H_GRAPHS = 400;
    private static final float[] TOPS = {2, 4, 6, 8, 10, 12, 16, 20, 30, 40, 50, 60, 100, 200, 300, 400,
            500, 600, 800, 1000, 2000};
    private static final long HOLD_MS = 4000;       // a reading stays this long after a touch

    private static final class Track {
        final ArrayDeque<Long> times = new ArrayDeque<>();
        final ArrayDeque<float[]> amps = new ArrayDeque<>();
        final ArrayDeque<Float> watts = new ArrayDeque<>();
        float[] peaks = {};
        final List<Reading.Source> recent = new ArrayList<>();
        Reading.Source view;                        // what the numbers and bars show
        long viewAt;
    }

    /** The highest readings of a short time. The last value is watts. */
    private static final class Slice {
        final long id;
        final float[] hi;
        float[] top = {};                           // all pins of the reading with the highest total
        float ago;                                  // ms
        int n;

        Slice(long id, int size) {
            this.id = id;
            hi = new float[size];
        }

        void add(float age, float[] amps, float watts) {
            n++;
            ago += (age - ago) / n;
            if (n == 1 || watts > hi[amps.length]) top = amps;
            for (int i = 0; i < hi.length; i++)
                hi[i] = Math.max(hi[i], i < amps.length ? amps[i] : watts);
        }

        /** The upper edge of the first pins' areas, stacked; with all of them, the total. */
        float edge(int pins, boolean inAmps) {
            float part = 0, all = 0;
            for (int i = 0; i < top.length; i++) { all += top[i]; if (i < pins) part += top[i]; }
            return inAmps ? part : all > 0 ? part / all * hi[top.length] : 0;
        }
    }

    boolean connected, silenced, inAmps;
    int view;
    int level;
    String problem;
    private int interval;                           // ms
    private float span;                             // seconds on the time axis
    private Reading r;
    private final Map<String, Track> tracks = new HashMap<>();
    private final Paint p = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Path path = new Path();
    private Canvas c;
    private float touchX = -1, touchY = -1;         // on the view; -1: nothing pointed at
    private float px, py;                           // the same in the units of the current card
    private Slice picked;                           // the pointed-at one of the graph just drawn
    private Runnable tip;                           // drawn last, above the card
    private final Runnable letGo = () -> { touchX = -1; invalidate(); };

    private final ScaleGestureDetector pinch;
    private final GestureDetector taps;

    DashView(Context context) {
        super(context);
        pinch = new ScaleGestureDetector(context, new ScaleGestureDetector.SimpleOnScaleGestureListener() {
            @Override public boolean onScale(ScaleGestureDetector g) {
                zoom(g.getScaleFactor());
                return true;
            }
        });
        pinch.setQuickScaleEnabled(false);
        taps = new GestureDetector(context, new GestureDetector.SimpleOnGestureListener() {
            @Override public boolean onDoubleTap(MotionEvent e) {
                span = normalSpan();
                touchX = -1;
                invalidate();
                return true;
            }
        });
    }

    private void zoom(float factor) {
        if (!(factor > 0)) return;
        float seconds = interval / 1000f;
        span = Math.max(Math.max(10, 10 * seconds),
                Math.min(Math.max(normalSpan(), Math.min(3600, KEEP * seconds)), span / factor));
        invalidate();
    }

    private float normalSpan() { return Math.max(SPAN_S, POINTS * (interval / 1000f)); }

    /** Mouse wheel. */
    @Override public boolean onGenericMotionEvent(MotionEvent e) {
        if (e.getActionMasked() != MotionEvent.ACTION_SCROLL) return super.onGenericMotionEvent(e);
        zoom((float) Math.pow(1.2, e.getAxisValue(MotionEvent.AXIS_VSCROLL)));
        return true;
    }

    private void point(MotionEvent e) {
        removeCallbacks(letGo);
        touchX = e.getX();
        touchY = e.getY();
        invalidate();
    }

    @Override public boolean onTouchEvent(MotionEvent e) {
        pinch.onTouchEvent(e);
        if (e.getPointerCount() > 1) {
            touchX = -1;
            setPressed(false);
            MotionEvent cancel = MotionEvent.obtain(e);     // a pinch isn't a click
            cancel.setAction(MotionEvent.ACTION_CANCEL);
            super.onTouchEvent(cancel);
            cancel.recycle();
            return true;
        }
        point(e);
        taps.onTouchEvent(e);
        if (e.getActionMasked() == MotionEvent.ACTION_UP
                || e.getActionMasked() == MotionEvent.ACTION_CANCEL) postDelayed(letGo, HOLD_MS);
        return super.onTouchEvent(e);               // still a click, which silences the alarm
    }

    /** Mouse or pen above the screen. */
    @Override public boolean onHoverEvent(MotionEvent e) {
        if (e.getActionMasked() == MotionEvent.ACTION_HOVER_EXIT) postDelayed(letGo, 100);
        else point(e);
        return super.onHoverEvent(e);
    }

    /** Keeps the history: points carry their time, so a pause shows as a gap. */
    void start(int ms) {
        boolean changed = interval != ms;
        interval = ms;
        if (changed) span = normalSpan();
        r = null;
        problem = null;
    }

    void update(Reading now) {
        r = now;
        problem = null;
        for (Reading.Source s : now.sources) {
            if (!s.live()) continue;
            Track t = tracks.get(s.key);
            if (t == null || t.peaks.length != s.amps.length) {
                t = new Track();
                t.peaks = new float[s.amps.length];
                tracks.put(s.key, t);
            }
            long time = SystemClock.elapsedRealtime();
            for (int i = 0; i < s.amps.length; i++) t.peaks[i] = Math.max(t.peaks[i], s.amps[i]);
            t.recent.add(s);
            if (t.view == null || time - t.viewAt >= SETTLE_MS || s.level != t.view.level) {
                t.view = settled(t.recent, now.warn);
                t.viewAt = time;
                t.recent.clear();
            }
            // Without repeats the graph shows a line between new values instead of steps.
            if (!t.times.isEmpty() && time - t.times.getLast() < REPEAT_MS
                    && Arrays.equals(s.amps, t.amps.getLast())) continue;
            t.times.add(time);
            t.amps.add(s.amps);
            t.watts.add((float) s.watts);
            while (t.times.size() > KEEP || time - t.times.peek() > 3_600_000) {
                t.times.remove(); t.amps.remove(); t.watts.remove();
            }
        }
    }

    /** The average of the readings, but the highest one of a pin that reached the warning level. */
    private static Reading.Source settled(List<Reading.Source> list, float warn) {
        Reading.Source last = list.get(list.size() - 1), v = new Reading.Source();
        v.key = last.key; v.title = last.title; v.error = last.error; v.info = last.info;
        v.age = last.age; v.level = last.level; v.labels = last.labels; v.volts = last.volts;
        v.amps = new float[last.amps.length];
        float[] top = new float[v.amps.length];
        for (Reading.Source s : list) {
            v.watts += s.watts / list.size();
            v.totalA += s.totalA / list.size();
            for (int i = 0; i < top.length && i < s.amps.length; i++) {
                v.amps[i] += s.amps[i] / list.size();
                top[i] = Math.max(top[i], s.amps[i]);
            }
        }
        for (int i = 0; i < top.length; i++) if (top[i] >= warn) v.amps[i] = top[i];
        return v;
    }

    private long sliceMs() { return Math.max(100, Math.round(span * 1000 / 120)); }

    /** The visible history, oldest first. Slices are fixed in time, so the line keeps its shape. */
    private List<Slice> slices(Track t) {
        long now = t.times.getLast(), width = sliceMs();
        int size = t.peaks.length + 1;
        List<Slice> out = new ArrayList<>();
        Slice s = null, newest = new Slice(0, size);
        Iterator<Long> times = t.times.descendingIterator();
        Iterator<float[]> amps = t.amps.descendingIterator();
        Iterator<Float> watts = t.watts.descendingIterator();
        while (times.hasNext()) {
            long time = times.next(), age = now - time;
            if (age > span * 1000 + 2 * width) break;       // the line enters from the left edge
            float[] a = amps.next();
            float w = watts.next();
            if (age < width) newest.add(age, a, w);
            if (s == null || s.id != time / width) out.add(s = new Slice(time / width, size));
            s.add(age, a, w);
        }
        // The newest slice is still filling up; a full slice's worth keeps the line's end calm.
        newest.ago = 0;
        out.set(0, newest);
        Collections.reverse(out);
        return out;
    }

    String describe() {
        if (!connected || r == null) return problem == null ? "Connecting" : problem;
        StringBuilder b = new StringBuilder(new String[]{"OK", "Warning", "Critical"}[level]);
        for (Reading.Source s : r.sources) {
            if (!s.live()) { b.append(". ").append(s.title).append(": no data"); continue; }
            float top = 0;
            for (float a : s.amps) top = Math.max(top, a);
            b.append(String.format(Locale.US, ". %s: %.0f watts, highest pin %.1f amps",
                    s.title, s.watts, top));
        }
        return b.toString();
    }

    @Override protected void onDraw(Canvas canvas) {
        c = canvas;
        float w = getWidth(), h = getHeight(), d = getResources().getDisplayMetrics().density;
        if (w <= 0 || h <= 0) return;
        // Moves by a few pixels each minute, so a static picture can't burn into an OLED screen.
        long minute = System.currentTimeMillis() / 60_000;
        float dx = (minute % 5 - 2) * d, dy = (minute / 5 % 5 - 2) * d;
        c.translate(dx, dy);
        float minH = view == PINS ? MIN_H_GRAPHS : MIN_H;
        if (!connected || r == null) {
            message(w, h, d, problem == null ? "Connecting…" : problem);
            return;
        }
        float top = 0;
        if (level > 0) {
            int col = level == 2 ? Ui.RED : Ui.AMBER;
            top = 52 * d;
            rect(8 * d, 0, w - 16 * d, top - 6 * d, col, 1);
            font(17 * d, true, false);
            String s = level == 1 ? "WARNING: check the reading"
                    : silenced ? "CRITICAL: answer the alert on the PC"
                    : "CRITICAL: answer the alert on the PC  ·  tap to silence";
            float room = (w - 32 * d) / p.measureText(s);
            if (room < 1) p.setTextSize(p.getTextSize() * room);
            write(w / 2, (top - 6 * d) / 2 + p.getTextSize() * .36f, s, Ui.BG, 'c');
        }
        int n = Math.max(1, r.sources.size());
        boolean side = n > 1 && w > h;
        float cw = side ? w / n : w, ch = side ? h - top : (h - top) / n;
        for (int i = 0; i < r.sources.size(); i++) {
            c.save();
            float x = side ? i * cw : 0, y = top + (side ? 0 : i * ch);
            c.translate(x, y);
            float k = Math.min(cw / MIN_W, ch / minH);
            c.scale(k, k);
            px = touchX < 0 ? -1 : (touchX - dx - x) / k;
            py = (touchY - dy - y) / k;
            tip = null;
            card(r.sources.get(i), cw / k, ch / k);
            if (tip != null) tip.run();
            c.restore();
        }
    }

    private void message(float w, float h, float d, String s) {
        font(18 * d, false, false);
        List<String> lines = new ArrayList<>();
        for (String part : s.split("\n")) {
            StringBuilder line = new StringBuilder();
            for (String word : part.split(" ")) {
                if (line.length() > 0 && p.measureText(line + " " + word) > w - 48 * d) {
                    lines.add(line.toString());
                    line.setLength(0);
                }
                line.append(line.length() == 0 ? "" : " ").append(word);
            }
            lines.add(line.toString());
        }
        float y = h / 2 - (lines.size() - 1) * 13 * d;
        for (String line : lines) { write(w / 2, y, line, Ui.DIM, 'c'); y += 26 * d; }
    }

    private void card(Reading.Source s, float w, float h) {
        rect(6, 4, w - 12, h - 8, 0xFF1A1E22, 1);
        text(18, 24, s.title, 12, Ui.DIM, false, false, 'l');
        Track t = tracks.get(s.key);
        if (!s.live() || t == null) {
            text(w / 2, h / 2, "No sensor data", 20, Ui.DIM, true, false, 'c');
            text(w / 2, h / 2 + 22, s.error.isEmpty() ? "The PC has no fresh reading." : s.error,
                    11, Ui.DIM, false, false, 'c');
            return;
        }
        s = t.view;
        List<Slice> data = slices(t);
        float end = text(18, 62, String.format(Locale.US, "%.0f", s.watts), 38, Ui.FG, true, true, 'l');
        text(end + 8, 62, "W", 18, Ui.DIM, true, false, 'l');
        text(w - 18, 38, String.format(Locale.US, "%.1f A", s.totalA), 18, Ui.FG, true, true, 'r');
        text(w - 18, 60, s.level == 2 ? "CRITICAL" : s.level == 1 ? "WARNING" : "OK", 14,
                s.level == 2 ? Ui.RED : s.level == 1 ? Ui.AMBER : Ui.GREEN, true, false, 'r');

        if (view == STACK) { stacked(s, data, w, h); return; }
        float minH = view == PINS ? MIN_H_GRAPHS : MIN_H;
        float graphH = (h - minH) * (view == PINS ? .2f : .35f) + 58, bottom = h - 12;
        float statY = bottom - graphH - 10, top = 74, room = statY - 16 - top;
        if (view == PINS) pinGraphs(s, t, data, w, top, room);
        else bars(s, t, w, top, room);

        stats(s, w, statY);
        float max = 50;
        for (Slice x : data) max = Math.max(max, x.hi[s.amps.length]);
        graph(data, s.amps.length, 18, bottom - graphH, w - 36, graphH, max, "W", Ui.GREEN);
    }

    private void stats(Reading.Source s, float w, float y) {
        float lo = Float.MAX_VALUE, hi = 0;
        for (float a : s.amps) { lo = Math.min(lo, a); hi = Math.max(hi, a); }
        text(18, y, String.format(Locale.US, "spread %.2f A", hi - lo), 11, Ui.DIM, false, true, 'l');
        text(w - 18, y, s.info, 11, s.info.startsWith("Fault") ? Ui.AMBER : Ui.DIM, false, false, 'r');
    }

    /** All pins in one graph, on top of each other: the upper edge is the total. */
    private void stacked(Reading.Source s, List<Slice> data, float w, float h) {
        int n = s.amps.length, cols = w > 620 ? 6 : 3, rows = (n + cols - 1) / cols;
        float statY = h - 18, legend = statY - 18 - rows * 24, max = inAmps ? 4 : 50;
        for (Slice d : data) max = Math.max(max, d.edge(n, inAmps));
        graph(data, -1, 18, 90, w - 36, legend - 6 - 90, max, inAmps ? "A" : "W", Ui.FG);
        // The legend has the values of the pointed-at reading, otherwise the current ones.
        float sum = 0;
        for (float a : s.amps) sum += a;
        for (int i = 0; i < n; i++) {
            float x = 18 + i % cols * (w - 36) / cols, base = legend + 19 + i / cols * 24;
            rect(x, base - 11, 12, 12, AREAS[i % AREAS.length], 1);
            text(x + 18, base, s.labels[i], 14, Ui.DIM, true, false, 'l');
            float v = picked != null ? picked.edge(i + 1, inAmps) - picked.edge(i, inAmps)
                    : inAmps || sum <= 0 ? s.amps[i] : (float) (s.amps[i] / sum * s.watts);
            text(x + 42, base, String.format(Locale.US, inAmps ? "%.2f A" : "%.0f W", v), 14,
                    picked == null && s.amps[i] >= r.warn ? color(s.amps[i]) : Ui.FG, true, true, 'l');
        }
        stats(s, w, statY);
    }

    private void bars(Reading.Source s, Track t, float w, float top, float room) {
        int n = s.amps.length;
        float row = room / n, bh = Math.min(row * .62f, 34), size = Math.min(row * .62f, 24);
        font(size, true, true);
        float x = 18 + size * 2.0f, right = p.measureText("00.00 A") + 26, bw = w - x - right;
        for (int i = 0; i < n; i++) {
            float y = top + i * row + (row - bh) / 2, base = top + i * row + row / 2 + size * .36f;
            text(18, base, s.labels[i], size * .85f, Ui.DIM, true, false, 'l');
            rect(x, y, bw, bh, Ui.PANEL, 1);
            rect(x, y, bw * Math.min(1, s.amps[i] / SCALE_A), bh, color(s.amps[i]), 1);
            rect(x + bw * r.warn / SCALE_A, y - 2, 1.5f, bh + 4, Ui.AMBER, .8f);
            rect(x + bw * r.limit / SCALE_A, y - 2, 1.5f, bh + 4, Ui.RED, .8f);
            rect(x + bw * Math.min(1, t.peaks[i] / SCALE_A) - 1, y, 2, bh, Ui.FG, 1);
            text(w - 18, base, String.format(Locale.US, "%.2f A", s.amps[i]), size,
                    s.amps[i] >= r.warn ? color(s.amps[i]) : Ui.FG, true, true, 'r');
        }
    }

    private void pinGraphs(Reading.Source s, Track t, List<Slice> data, float w, float top, float room) {
        int n = s.amps.length, cols = w > 620 ? 3 : 2, rows = (n + cols - 1) / cols;
        float hi = 2;
        for (Slice x : data) for (int i = 0; i < n; i++) hi = Math.max(hi, x.hi[i]);
        float cw = (w - 36 - 14 * (cols - 1)) / cols, ch = room / rows;
        for (int i = 0; i < n; i++) {
            float x = 18 + i % cols * (cw + 14), y = top + i / cols * ch;
            text(x, y + 12, s.labels[i], 12, Ui.DIM, true, false, 'l');
            text(x + 28, y + 12, String.format(Locale.US, "%.2f A", s.amps[i]), 13, color(s.amps[i]), true, true, 'l');
            text(x + cw, y + 12, String.format(Locale.US, "max %.2f", t.peaks[i]), 10, Ui.DIM, false, true, 'r');
            float most = 0;
            for (Slice d : data) most = Math.max(most, d.hi[i]);
            graph(data, i, x, y + 17, cw, ch - 23, hi, "A", color(most));
        }
    }

    /**
     * A line over time: value axis on the left, time axis below, and the pointed-at reading.
     * which: the pin, their number for watts, or -1 for the total with the pins' areas below it.
     */
    private void graph(List<Slice> data, int which, float x, float y, float w, float h, float hi,
                       String unit, int col) {
        float max = hi;
        for (float m : TOPS) if (m >= hi * 1.03f) { max = m; break; }
        float gx = x + 30, gw = w - 30, gh = h - 13;
        rect(gx, y, gw, gh, Ui.PANEL, 1);
        int steps = gh > 90 ? 4 : gh > 26 ? 2 : 1;
        for (int i = 0; i <= steps; i++) {
            float value = max * i / steps, ly = y + gh - gh * i / steps;
            rect(gx, ly - .25f, gw, .5f, Ui.FG, .16f);
            String s = String.format(Locale.US, value == Math.round(value) ? "%.0f " : "%.1f ", value);
            text(gx - 4, ly + (i == 0 ? 0 : i == steps ? 7 : 3), s + unit, 9, Ui.DIM, false, false, 'r');
        }
        if (unit.equals("A") && which >= 0) {       // the limits are for one pin
            if (r.warn < max) rect(gx, y + gh - gh * r.warn / max, gw, 1, Ui.AMBER, .7f);
            if (r.limit < max) rect(gx, y + gh - gh * r.limit / max, gw, 1, Ui.RED, .7f);
        }
        int span = Math.max(1, Math.round(this.span / 10)) * 10;
        rect(gx + gw / 2, y, .5f, gh, Ui.FG, .16f);
        text(gx, y + h - 2, ago(span), 9, Ui.DIM, false, false, 'l');
        text(gx + gw / 2, y + h - 2, ago(span / 2), 9, Ui.DIM, false, false, 'c');
        text(gx + gw, y + h - 2, "now", 9, Ui.DIM, false, false, 'r');

        int size = data.size(), near = -1, pins = data.get(0).hi.length - 1;
        float[] v = new float[size];
        picked = null;
        float[] xs = new float[size], ys = new float[size];
        float gap = Math.max(interval * 2.5f + 2000, 1.6f * sliceMs());
        c.save();
        c.clipRect(gx, y - 1, gx + gw + 1, y + gh + 1);
        for (int from = 0, i = 0; i < size; i++) {
            Slice s = data.get(i);
            xs[i] = gx + gw - gw * s.ago / (span * 1000f);
            v[i] = which < 0 ? s.edge(pins, inAmps) : s.hi[which];
            ys[i] = y + gh - gh * Math.min(1, v[i] / max);
            if (xs[i] >= gx - .5f && (near < 0 || Math.abs(xs[i] - px) < Math.abs(xs[near] - px))) near = i;
            if (i + 1 < size && s.ago - data.get(i + 1).ago <= gap) continue;
            // The end of an unbroken stretch.
            // Drawn from the top down, so each area covers the ones above its edge.
            for (int a = which < 0 ? pins : 0; a > 0; a--) {
                path.rewind();
                path.moveTo(xs[from], y + gh);
                for (int k = from; k <= i; k++)
                    path.lineTo(xs[k], y + gh - gh * Math.min(1, data.get(k).edge(a, inAmps) / max));
                path.lineTo(xs[i], y + gh);
                path.close();
                p.setStyle(Paint.Style.FILL);
                p.setColor(AREAS[(a - 1) % AREAS.length]);
                c.drawPath(path, p);
                p.setStyle(Paint.Style.STROKE);
                p.setStrokeWidth(1);
                p.setColor(Ui.PANEL);
                c.drawPath(path, p);
            }
            if (which >= 0) {                       // see-through, so the limits stay visible
                path.rewind();
                path.moveTo(xs[from], y + gh);
                for (int k = from; k <= i; k++) path.lineTo(xs[k], ys[k]);
                path.lineTo(xs[i], y + gh);
                path.close();
                p.setStyle(Paint.Style.FILL);
                p.setColor(col);
                p.setAlpha(77);
                c.drawPath(path, p);
                p.setAlpha(255);
            }
            path.rewind();
            path.moveTo(xs[from], ys[from]);
            for (int k = from + 1; k <= i; k++) path.lineTo(xs[k], ys[k]);
            p.setColor(col);
            p.setStyle(Paint.Style.STROKE);
            p.setStrokeWidth(1.6f);
            c.drawPath(path, p);
            from = i + 1;
        }
        c.restore();
        p.setStyle(Paint.Style.FILL);

        if (px < gx || px > gx + gw || py < y || py > y + gh || near < 0) return;
        Slice at = data.get(near);
        float lx = xs[near], ly = ys[near], value = v[near];
        picked = at;
        long secs = Math.round(at.ago / 1000.0);
        String s = String.format(Locale.US, unit.equals("A") ? "%.2f %s" : "%.0f %s", value, unit)
                + (secs == 0 ? "  now" : "  " + (secs < 120 ? secs + " s ago"
                : secs / 60 + " min " + secs % 60 + " s ago"));
        tip = () -> {
            rect(lx - .5f, y, 1, gh, Ui.FG, .8f);
            p.setColor(Ui.FG);
            c.drawCircle(lx, ly, 3.5f, p);
            font(13, true, false);
            float bw = p.measureText(s) + 14, bx = Math.max(gx, Math.min(lx - bw / 2, gx + gw - bw));
            float by = y - 24;                      // above the graph, clear of the finger
            rect(bx, by, bw, 21, Ui.FG, 1);
            write(bx + 7, by + 15, s, Ui.BG, 'l');
        };
    }

    private static String ago(int s) {
        return "−" + (s < 120 && s != 60 ? s + " s" : s % 60 == 0 ? s / 60 + " min"
                : String.format(Locale.US, "%d:%02d min", s / 60, s % 60));
    }

    private int color(float a) { return a >= r.limit ? Ui.RED : a >= r.warn ? Ui.AMBER : Ui.GREEN; }

    private void rect(float x, float y, float w, float h, int col, float alpha) {
        p.setColor(col);
        p.setAlpha(Math.round(alpha * 255));
        c.drawRect(x, y, x + w, y + h, p);
        p.setAlpha(255);
    }

    private void font(float size, boolean bold, boolean mono) {
        p.setTypeface(Typeface.create(mono ? Typeface.MONOSPACE : Typeface.DEFAULT,
                bold ? Typeface.BOLD : Typeface.NORMAL));
        p.setTextSize(size);
    }

    /** Text with its baseline at y; returns its right edge. */
    private float text(float x, float y, String s, float size, int col, boolean bold, boolean mono, char align) {
        font(size, bold, mono);
        return write(x, y, s, col, align);
    }

    private float write(float x, float y, String s, int col, char align) {
        float w = p.measureText(s);
        if (align == 'r') x -= w; else if (align == 'c') x -= w / 2;
        p.setColor(col);
        c.drawText(s, x, y, p);
        return x + w;
    }
}
