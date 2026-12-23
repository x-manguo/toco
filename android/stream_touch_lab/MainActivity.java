package dev.autophone.streamtouchlab;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Color;
import android.os.Bundle;
import android.view.Gravity;
import android.widget.Button;
import android.widget.LinearLayout;

public class MainActivity extends Activity {
    private StreamBenchView benchView;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        LabState.activeActivity = this;
        applyIntent(getIntent());

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(Color.rgb(15, 23, 42));
        root.setPadding(0, 76, 0, 0);

        // Top mode switch bar
        LinearLayout tabs = new LinearLayout(this);
        tabs.setOrientation(LinearLayout.HORIZONTAL);
        tabs.setGravity(Gravity.CENTER);
        tabs.setPadding(24, 8, 24, 8);

        Button btnRadial = new Button(this);
        btnRadial.setText("环形菜单");
        btnRadial.setOnClickListener(v -> {
            LabState.mode = "radial";
            benchView.resetBench();
        });

        Button btnSlider = new Button(this);
        btnSlider.setText("变速滑块");
        btnSlider.setOnClickListener(v -> {
            LabState.mode = "slider";
            benchView.resetBench();
        });

        Button btnRotate = new Button(this);
        btnRotate.setText("旋转");
        btnRotate.setOnClickListener(v -> {
            LabState.mode = "rotate";
            LabState.rotateInvert = false;
            LabState.rotateStartProgress = 0.0f;
            LabState.rotateStartAngleDeg = -36f;
            benchView.resetBench();
        });

        Button btnDesktop = new Button(this);
        btnDesktop.setText("桌面拖");
        btnDesktop.setOnClickListener(v -> {
            LabState.mode = "desktop";
            benchView.resetBench();
        });

        Button btnReset = new Button(this);
        btnReset.setText("重置");
        btnReset.setOnClickListener(v -> benchView.resetBench());

        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
        lp.setMargins(4, 0, 4, 0);
        tabs.addView(btnRadial, lp);
        tabs.addView(btnSlider, lp);
        tabs.addView(btnRotate, lp);
        tabs.addView(btnDesktop, lp);
        tabs.addView(btnReset, lp);

        benchView = new StreamBenchView(this);
        root.addView(tabs);
        root.addView(benchView, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                0,
                1f
        ));
        setContentView(root);
        benchView.resetBench();
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        applyIntent(intent);
        if (benchView != null) {
            benchView.resetBench();
        }
    }

    private void applyIntent(Intent intent) {
        if (intent == null) return;
        String m = intent.getStringExtra("mode");
        if ("radial".equals(m) || "slider".equals(m) || "rotate".equals(m) || "desktop".equals(m)) {
            LabState.mode = m;
        }
        String inv = intent.getStringExtra("invert");
        if (inv != null) {
            LabState.rotateInvert = "true".equalsIgnoreCase(inv) || "1".equals(inv);
        } else if ("rotate".equals(m)) {
            LabState.rotateInvert = false;
        }
        String sp = intent.getStringExtra("start_progress");
        if (sp != null) {
            try {
                LabState.rotateStartProgress = Math.max(0f, Math.min(1f, Float.parseFloat(sp)));
            } catch (NumberFormatException ignored) {
            }
        } else if ("rotate".equals(m)) {
            LabState.rotateStartProgress = 0.0f;
        }
        String sa = intent.getStringExtra("start_angle");
        if (sa != null) {
            try {
                LabState.rotateStartAngleDeg = Float.parseFloat(sa);
            } catch (NumberFormatException ignored) {
            }
        } else if ("rotate".equals(m)) {
            LabState.rotateStartAngleDeg = LabState.rotateInvert ? 26f : -36f;
        }
        String targetOpt = intent.getStringExtra("target_option");
        if (targetOpt != null && !targetOpt.isEmpty()) {
            LabState.targetOption = targetOpt;
        }
        String curve = intent.getStringExtra("curve");
        if ("quad".equals(curve) || "scurve".equals(curve)) {
            LabState.curveType = curve;
        }
        String tNormStr = intent.getStringExtra("target_norm");
        if (tNormStr != null) {
            try {
                float v = Float.parseFloat(tNormStr);
                if (v >= 0.15f && v <= 0.90f) {
                    LabState.targetNorm = v;
                }
            } catch (NumberFormatException ignored) {
            }
        }
    }

    public void resetCurrentBench() {
        if (benchView != null) {
            benchView.resetBench();
        }
    }

    @Override
    protected void onDestroy() {
        if (LabState.activeActivity == this) {
            LabState.activeActivity = null;
        }
        super.onDestroy();
    }
}
