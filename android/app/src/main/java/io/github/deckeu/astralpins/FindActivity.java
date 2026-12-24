package io.github.deckeu.astralpins;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.os.Bundle;
import android.text.InputType;
import android.view.View;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.IOException;
import java.util.HashMap;
import java.util.Map;

/** Setup, step 1: turn on phone access on the PC and pick the PC that answers. */
public class FindActivity extends Activity {
    private final Map<String, TextView> shown = new HashMap<>();
    private LinearLayout list;
    private TextView status, tips;
    private volatile Thread searching;

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        LinearLayout col = Ui.page(this);
        Ui.heading(col, "Step 1 of 2", "Find your PC");
        Ui.text(col, "On the PC, click the astral-pins icon in the system tray, then the green "
                + "button “Turn on phone app”.", 18, Ui.FG, 12);
        status = Ui.text(col, "Searching your network…", 16, Ui.FG, 28);
        list = new LinearLayout(this);
        list.setOrientation(LinearLayout.VERTICAL);
        col.addView(list, new LinearLayout.LayoutParams(-1, -2));
        tips = Ui.text(col, "No PC is answering yet. Most often phone access is still off: the PC must "
                + "say “Phone app is on”. If it does, check that:\n"
                + "•  this phone uses the same network's Wi-Fi, not a guest network, a VPN or "
                + "mobile data\n"
                + "•  on Windows, the firewall allows astral-pins (choose Allow when it asks)",
                15, Ui.DIM, 20);
        tips.setVisibility(View.GONE);
        Ui.button(col, "Enter the address myself", false, 28, v -> askAddress());
    }

    @Override protected void onStart() {
        super.onStart();
        Thread t = new Thread(() -> search(Thread.currentThread()), "find");
        searching = t;
        t.start();
    }

    @Override protected void onStop() {
        super.onStop();
        searching = null;
    }

    private void search(Thread me) {
        for (int round = 1; searching == me; round++) {
            try {
                Net.find(2000, (address, json) -> {
                    try {
                        JSONObject o = new JSONObject(json);
                        if (o.getInt("astral_pins") != 1) return;
                        String name = o.getString("name"), id = o.getString("id");
                        int port = o.getInt("port");
                        runOnUiThread(() -> add(id, name, address, port));
                    } catch (JSONException ignored) { }     // some other program answered
                });
            } catch (IOException e) {               // no network; try again
                try { Thread.sleep(2000); } catch (InterruptedException x) { return; }
            }
            if (round == 1) runOnUiThread(() -> {
                if (shown.isEmpty()) tips.setVisibility(View.VISIBLE);
            });
        }
    }

    private void add(String id, String name, String address, int port) {
        TextView b = shown.get(id);
        if (b == null) {
            b = Ui.button(list, "", false, 12, null);
            shown.put(id, b);
            tips.setVisibility(View.GONE);
            status.setText(shown.size() == 1 ? "Found this PC. Tap it to connect:"
                    : "Found these PCs. Tap the one you play on:");
        }
        b.setText(name + "\n" + address);
        b.setOnClickListener(v -> next(name, address, port));
    }

    private void next(String name, String host, int port) {
        startActivity(new Intent(this, CodeActivity.class).putExtra("name", name)
                .putExtra("host", host).putExtra("port", port));
    }

    private void askAddress() {
        EditText in = new EditText(this);
        in.setHint("192.168.1.20");
        in.setSingleLine();
        in.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        FrameLayout box = new FrameLayout(this);
        int m = Ui.dp(this, 22);
        box.setPadding(m, m / 2, m, 0);
        box.addView(in);
        new AlertDialog.Builder(this).setTitle("IP address of the PC").setView(box)
                .setPositiveButton("Next", (d, w) -> {
                    String s = in.getText().toString().trim();
                    if (s.matches("[A-Za-z0-9.-]{1,100}")) next(s, s, Net.PORT);
                    else if (!s.isEmpty()) new AlertDialog.Builder(this)
                            .setMessage("Enter just the address, for example 192.168.1.20.")
                            .setPositiveButton("OK", null).show();
                })
                .setNegativeButton("Cancel", null).show();
    }
}
