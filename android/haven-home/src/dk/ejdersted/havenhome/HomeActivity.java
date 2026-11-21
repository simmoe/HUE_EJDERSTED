package dk.ejdersted.havenhome;

import android.app.Activity;
import android.content.ComponentName;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;

public class HomeActivity extends Activity {
    private static final String KIOSK = "https://kolonihave-pi.tail7947c4.ts.net:8443";

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        LinearLayout column = new LinearLayout(this);
        column.setOrientation(LinearLayout.VERTICAL);
        column.setBackgroundColor(Color.BLACK);
        column.setGravity(Gravity.CENTER);
        int pad = dp(28);
        column.setPadding(pad, pad, pad, pad);
        column.addView(link("Trådløs fejlretning", v -> openDebug()));
        column.addView(link("Kiosk", v -> openKiosk()));
        column.addView(link("Kamera", v -> openCamera()));
        setContentView(column);
    }

    private Button link(String label, View.OnClickListener tap) {
        Button button = new Button(this);
        button.setText(label);
        button.setAllCaps(false);
        button.setTextColor(Color.WHITE);
        button.setTextSize(TypedValue.COMPLEX_UNIT_SP, 28);
        button.setTypeface(Typeface.DEFAULT);
        button.setBackgroundColor(Color.BLACK);
        button.setGravity(Gravity.CENTER);
        button.setOnClickListener(tap);
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT);
        params.topMargin = dp(8);
        params.bottomMargin = dp(8);
        button.setLayoutParams(params);
        button.setMinHeight(dp(72));
        return button;
    }

    private void openDebug() {
        String[] activities = {
                "com.android.settings.Settings$WirelessDebuggingActivity",
                "com.android.settings.development.WirelessDebuggingActivity",
        };
        for (String name : activities) {
            Intent intent = new Intent();
            intent.setComponent(new ComponentName("com.android.settings", name));
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            try {
                startActivity(intent);
                return;
            } catch (RuntimeException ignored) {
            }
        }
        startActivity(new Intent(android.provider.Settings.ACTION_APPLICATION_DEVELOPMENT_SETTINGS)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
    }

    private void openKiosk() {
        Intent intent = new Intent(Intent.ACTION_VIEW, Uri.parse(KIOSK));
        intent.setPackage("com.android.chrome");
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        startActivity(intent);
    }

    private void openCamera() {
        Intent service = new Intent();
        service.setComponent(new ComponentName(
                "dk.ejdersted.gardencamera",
                "dk.ejdersted.gardencamera.PublisherService"));
        if (Build.VERSION.SDK_INT >= 26) {
            startForegroundService(service);
        } else {
            startService(service);
        }
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }
}
