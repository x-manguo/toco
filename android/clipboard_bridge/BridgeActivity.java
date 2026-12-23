package dev.autophone.clipboardbridge;

import android.app.Activity;
import android.content.Intent;
import android.os.Bundle;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

public class BridgeActivity extends Activity {
    @Override
    public void onCreate(Bundle b) {
        super.onCreate(b);
        LinearLayout l = new LinearLayout(this);
        l.setPadding(32, 140, 32, 32);
        l.setOrientation(LinearLayout.VERTICAL);

        TextView t = new TextView(this);
        t.setText(
            "Clipboard / File Bridge · Toco LAN Bridge\n"
            + "Port 8765 · Bearer token required\n"
            + "HTTP writes work while this activity is in the background."
        );
        t.setTextSize(21);
        l.addView(t);

        Button start = new Button(this);
        start.setText("Start local bridge");
        start.setOnClickListener(v -> startForegroundService(new Intent(this, BridgeService.class)));
        l.addView(start);

        Button stop = new Button(this);
        stop.setText("Stop bridge");
        stop.setOnClickListener(v -> stopService(new Intent(this, BridgeService.class)));
        l.addView(stop);

        setContentView(l);
        startForegroundService(new Intent(this, BridgeService.class));
    }
}
