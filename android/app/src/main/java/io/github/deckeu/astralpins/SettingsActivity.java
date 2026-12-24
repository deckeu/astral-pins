package io.github.deckeu.astralpins;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.os.Bundle;
import android.text.Editable;
import android.text.InputFilter;
import android.text.InputType;
import android.text.TextWatcher;
import android.view.Gravity;
import android.view.View;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.RadioButton;
import android.widget.RadioGroup;
import android.widget.Switch;
import android.widget.TextView;

public class SettingsActivity extends Activity {
    private Store store;
    private LinearLayout custom;
    private EditText field;
    private TextView advice;

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        store = new Store(this);
        LinearLayout col = Ui.page(this);
        Ui.heading(col, null, "Settings");

        Ui.text(col, "Refresh rate", 18, Ui.FG, 24);
        int current = store.chosenMs();
        RadioGroup rates = new RadioGroup(this);
        RadioButton same = option(rates, "Same as the PC (now " + store.pcMs() + " ms)");
        same.setOnClickListener(v -> { store.chosenMs(0); custom.setVisibility(View.GONE); advise(0); });
        boolean preset = current == 0;
        if (preset) rates.check(same.getId());
        for (int ms : Store.INTERVALS_MS) {
            RadioButton r = option(rates, ms == 1000 ? "Every second" : "Every " + ms / 1000 + " seconds");
            if (ms == current) { rates.check(r.getId()); preset = true; }
            r.setOnClickListener(v -> { store.chosenMs(ms); custom.setVisibility(View.GONE); advise(ms); });
        }
        RadioButton own = option(rates, "Custom");
        col.addView(rates);

        custom = new LinearLayout(this);
        custom.setGravity(Gravity.CENTER_VERTICAL);
        custom.setPadding(Ui.dp(this, 32), 0, 0, 0);
        field = new EditText(this);
        field.setInputType(InputType.TYPE_CLASS_NUMBER);
        field.setFilters(new InputFilter[]{new InputFilter.LengthFilter(5)});
        field.setMinWidth(Ui.dp(this, 96));
        field.setText(String.valueOf(store.intervalMs()));
        field.setContentDescription("Refresh interval in milliseconds");
        custom.addView(field);
        Ui.text(custom, "ms", 16, Ui.FG, 0);
        col.addView(custom);
        advice = Ui.text(col, "", 14, Ui.DIM, 4);
        advice.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        if (!preset) rates.check(own.getId());
        custom.setVisibility(preset ? View.GONE : View.VISIBLE);
        advise(current);
        own.setOnClickListener(v -> {
            int ms = store.intervalMs();
            store.chosenMs(ms);
            field.setText(String.valueOf(ms));
            custom.setVisibility(View.VISIBLE);
            field.requestFocus();
        });
        field.addTextChangedListener(new TextWatcher() {
            @Override public void beforeTextChanged(CharSequence s, int a, int b, int c) { }
            @Override public void onTextChanged(CharSequence s, int a, int b, int c) { }
            @Override public void afterTextChanged(Editable s) {
                int ms = s.length() == 0 ? -1 : Integer.parseInt(s.toString());
                if (ms >= Store.MIN_MS && ms <= Store.MAX_MS) store.chosenMs(ms);
                advise(ms == 0 ? -1 : ms);
            }
        });

        Switch sound = new Switch(this);
        sound.setText("Alarm sound and vibration");
        sound.setTextSize(18);
        sound.setMinHeight(Ui.dp(this, 56));
        sound.setChecked(store.sound());
        sound.setOnCheckedChangeListener((v, on) -> store.sound(on));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, -2);
        lp.topMargin = Ui.dp(this, 16);
        col.addView(sound, lp);
        Ui.text(col, "Works while the readings are on screen. The PC's own alert and automatic "
                + "shutdown don't depend on this phone.", 14, Ui.DIM, 2);

        Store.Pc pc = store.pc();
        if (pc != null) {
            Ui.text(col, "Connected PC", 18, Ui.FG, 28);
            Ui.text(col, pc.name + "  ·  " + pc.host, 16, Ui.DIM, 2);
            Ui.button(col, "Forget this PC", false, 12, v -> new AlertDialog.Builder(this)
                    .setTitle("Forget " + pc.name + "?")
                    .setMessage("To connect again you'll need the code shown on the PC.")
                    .setPositiveButton("Forget", (d, w) -> {
                        store.forget();
                        startActivity(new Intent(this, MainActivity.class).addFlags(
                                Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TASK));
                    })
                    .setNegativeButton("Cancel", null).show());
        }
        Ui.text(col, "Version " + Updates.current(this), 18, Ui.FG, 28);
        String newer = Updates.available(this, store);
        if (newer != null)
            Ui.button(col, "Get version " + newer, false, 8, v -> Updates.open(this));
        Switch updates = new Switch(this);
        updates.setText("Look for updates once a day");
        updates.setTextSize(18);
        updates.setMinHeight(Ui.dp(this, 56));
        updates.setChecked(store.updates());
        updates.setOnCheckedChangeListener((v, on) -> store.updates(on));
        col.addView(updates, new LinearLayout.LayoutParams(-1, -2));
        Ui.text(col, "Asks github.com for the newest version number. Nothing about you or your "
                + "readings is sent.", 14, Ui.DIM, 2);
        Ui.button(col, "Done", true, 28, v -> finish());
    }

    private RadioButton option(RadioGroup group, String text) {
        RadioButton r = new RadioButton(this);
        r.setId(View.generateViewId());
        r.setText(text);
        r.setTextSize(16);
        r.setMinHeight(Ui.dp(this, 48));
        group.addView(r, new RadioGroup.LayoutParams(-1, -2));
        return r;
    }

    private void advise(int ms) {
        int pc = store.pcMs();
        boolean valid = ms >= Store.MIN_MS && ms <= Store.MAX_MS;
        String s;
        if (ms == 0) s = "Follows the PC when you change its interval there."
                + (pc < 500 ? " ⚠ At " + pc + " ms this uses more battery on this phone." : "");
        else if (!valid) s = "Enter a number from " + Store.MIN_MS + " to " + Store.MAX_MS
                + ". Until then the last valid value is used.";
        else {
            s = "The PC measures every " + pc + " ms; you can change that in its tray window.";
            if (ms < pc) s = "This is faster than the PC measures (every " + pc + " ms), so you'd "
                    + "see repeated values. Set the PC's interval first, in its tray window.";
            if (ms < 500) s = "⚠ Uses more battery on this phone and a little CPU time on the PC. " + s;
            if (ms > 1000) s = "Saves battery, but the alarm on this phone can come that much "
                    + "later. " + s;
        }
        advice.setText(s);
        advice.setTextColor(ms == 0 ? (pc < 500 ? Ui.AMBER : Ui.DIM) : !valid || ms < 500 ? Ui.AMBER : Ui.DIM);
    }
}
