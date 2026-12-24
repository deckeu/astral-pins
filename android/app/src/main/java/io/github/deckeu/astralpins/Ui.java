package io.github.deckeu.astralpins;

import android.app.Activity;
import android.content.Context;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.content.res.ColorStateList;
import android.view.Gravity;
import android.view.View;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

/** Small helpers for the plain screens. */
final class Ui {
    static final int BG = 0xFF14171A, PANEL = 0xFF24262B, FG = 0xFFEDF0F2, DIM = 0xFF8C949E,
            GREEN = 0xFF4DCC66, AMBER = 0xFFFFB326, RED = 0xFFF24040;

    static int dp(Context c, float v) {
        return Math.round(v * c.getResources().getDisplayMetrics().density);
    }

    /** A scrolling column that keeps clear of system bars and keyboard. */
    static LinearLayout page(Activity a) {
        LinearLayout col = new LinearLayout(a);
        col.setOrientation(LinearLayout.VERTICAL);
        int m = dp(a, 24);
        col.setPadding(m, m, m, m);
        ScrollView scroll = new ScrollView(a);
        scroll.setFillViewport(true);
        scroll.setClipToPadding(false);
        scroll.addView(col);
        scroll.setOnApplyWindowInsetsListener((v, in) -> {
            int l = in.getSystemWindowInsetLeft(), r = in.getSystemWindowInsetRight();
            // On tablets: a readable column in the middle.
            int spare = Math.max(0, (dp(a, a.getResources().getConfiguration().screenWidthDp)
                    - l - r - dp(a, 640)) / 2);
            v.setPadding(l + spare, in.getSystemWindowInsetTop(), r + spare,
                    in.getSystemWindowInsetBottom());
            return in;
        });
        a.setContentView(scroll);
        return col;
    }

    static TextView text(LinearLayout col, String s, int sp, int color, int topDp) {
        TextView t = new TextView(col.getContext());
        t.setText(s);
        t.setTextSize(sp);
        t.setTextColor(color);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, -2);
        lp.topMargin = dp(col.getContext(), topDp);
        col.addView(t, lp);
        return t;
    }

    static TextView heading(LinearLayout col, String step, String title) {
        if (step != null) text(col, step, 14, GREEN, 0);
        TextView t = text(col, title, 26, FG, 4);
        t.setTypeface(Typeface.DEFAULT_BOLD);
        if (android.os.Build.VERSION.SDK_INT >= 28) t.setAccessibilityHeading(true);
        return t;
    }

    static TextView button(LinearLayout col, String s, boolean primary, int topDp,
                           View.OnClickListener on) {
        Context c = col.getContext();
        TextView b = text(col, s, 17, primary ? BG : FG, topDp);
        b.setTypeface(Typeface.DEFAULT_BOLD);
        b.setGravity(Gravity.CENTER_VERTICAL | (primary ? Gravity.CENTER_HORIZONTAL : 0));
        b.setMinHeight(dp(c, 56));
        b.setPadding(dp(c, 18), dp(c, 10), dp(c, 18), dp(c, 10));
        GradientDrawable shape = new GradientDrawable();
        shape.setColor(primary ? GREEN : PANEL);
        shape.setCornerRadius(dp(c, 12));
        b.setBackground(new RippleDrawable(ColorStateList.valueOf(Color.argb(60, 255, 255, 255)),
                shape, null));
        b.setOnClickListener(on);
        return b;
    }

    private Ui() {}
}
