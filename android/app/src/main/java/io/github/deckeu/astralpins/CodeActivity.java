package io.github.deckeu.astralpins;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Typeface;
import android.os.Bundle;
import android.text.InputFilter;
import android.text.InputType;
import android.view.inputmethod.EditorInfo;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONException;

import java.io.IOException;

/** Setup, step 2: the pairing code. The PC is saved only once it has accepted the code. */
public class CodeActivity extends Activity {
    private EditText input;
    private TextView message, connect;
    private boolean busy;

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        LinearLayout col = Ui.page(this);
        Ui.heading(col, "Step 2 of 2", "Enter the code");
        Ui.text(col, "Type the 8-digit code that " + getIntent().getStringExtra("name")
                + " shows at the bottom of its tray window.", 16, Ui.DIM, 12);
        input = new EditText(this);
        input.setInputType(InputType.TYPE_CLASS_NUMBER);
        input.setKeyListener(android.text.method.DigitsKeyListener.getInstance("0123456789 "));
        input.setFilters(new InputFilter[]{new InputFilter.LengthFilter(9)});
        input.setHint("1234 5678");
        input.setTextSize(32);
        input.setTypeface(Typeface.MONOSPACE);
        input.setImeOptions(EditorInfo.IME_ACTION_DONE);
        input.setOnEditorActionListener((v, a, e) -> { connect(); return true; });
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, -2);
        lp.topMargin = Ui.dp(this, 20);
        col.addView(input, lp);
        message = Ui.text(col, "", 16, Ui.AMBER, 8);
        message.setAccessibilityLiveRegion(TextView.ACCESSIBILITY_LIVE_REGION_POLITE);
        connect = Ui.button(col, "Connect", true, 16, v -> connect());
        input.requestFocus();
    }

    private void connect() {
        String code = input.getText().toString().replace(" ", "");
        if (busy) return;
        if (code.length() != 8) {
            message.setText("The code has 8 digits.");
            return;
        }
        busy = true;
        connect.setText("Connecting…");
        message.setText("");
        String host = getIntent().getStringExtra("host");
        int port = getIntent().getIntExtra("port", Net.PORT);
        new Thread(() -> {
            String error;
            try {
                Net.Reply r = Net.state(host, port, code);
                if (r.status == 200) {
                    Reading s = Reading.parse(r.body);
                    runOnUiThread(() -> done(new Store.Pc(host, port, s.name, s.id, code)));
                    return;
                }
                error = r.status == 401 ? "That code isn't right. Check it on the PC."
                        : r.status == 429 ? "Too many wrong codes. Wait a minute and try again."
                        : "The PC answered with error " + r.status + ".";
            } catch (IOException e) {
                error = "The PC doesn't answer. Does it still say “Phone app is on”?";
            } catch (JSONException e) {
                error = "The PC's answer can't be read. Update astral-pins on both devices.";
            }
            String text = error;
            runOnUiThread(() -> {
                busy = false;
                connect.setText("Connect");
                message.setText(text);
            });
        }, "pair").start();
    }

    private void done(Store.Pc pc) {
        if (isDestroyed() || isFinishing()) return;
        new Store(this).save(pc);
        startActivity(new Intent(this, MainActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TASK));
    }
}
