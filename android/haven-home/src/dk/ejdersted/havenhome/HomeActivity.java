package dk.ejdersted.havenhome;

import android.app.Activity;
import android.content.ComponentName;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;

import javax.net.ssl.HttpsURLConnection;

/**
 * Black home screen for the garden kiosk phone. Every link says what it is doing
 * underneath, and the debugging and camera links ask the hub whether it worked.
 */
public class HomeActivity extends Activity {
    private static final String HUB_NAME = "kolonihave-pi.tail7947c4.ts.net";
    private static final String HUB = "https://" + HUB_NAME + ":8443";
    // Same Pi on the garden LAN. Works when the phone's Tailscale is down.
    private static final String HUB_LAN = "https://192.168.8.133:8443";
    private static final int GREEN = Color.rgb(120, 220, 140);
    private static final int GREY = Color.rgb(170, 170, 170);
    private static final int RED = Color.rgb(255, 140, 120);

    private final Handler main = new Handler(Looper.getMainLooper());
    private boolean wide;
    private TextView debugStatus;
    private TextView kioskStatus;
    private TextView cameraStatus;
    private TextView tailscaleStatus;
    private TextView rotationStatus;
    // Lock to landscape once per app start, not every time the activity is rebuilt.
    private static boolean rotationApplied;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        // Lying on its side the phone is too short for three stacked links: put them in a row.
        // Go by the real screen shape: Samsung ignores the landscape request for a home app.
        android.util.DisplayMetrics m = getResources().getDisplayMetrics();
        wide = m.widthPixels > m.heightPixels;
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(wide ? LinearLayout.HORIZONTAL : LinearLayout.VERTICAL);
        row.setBackgroundColor(Color.BLACK);
        row.setGravity(Gravity.CENTER);
        int pad = dp(20);
        row.setPadding(pad, pad, pad, pad);
        debugStatus = status();
        kioskStatus = status();
        cameraStatus = status();
        tailscaleStatus = status();
        rotationStatus = status();
        if (!rotationApplied) {
            rotationApplied = true;
            setRotation(1);
        }
        row.addView(cell("Trådløs\nfejlretning", debugStatus, v -> openDebug()));
        row.addView(cell("Kiosk", kioskStatus, v -> openKiosk()));
        row.addView(cell("Kamera", cameraStatus, v -> openCamera()));
        row.addView(cell("Tailscale", tailscaleStatus, v -> openTailscale()));
        row.addView(cell("Rotation", rotationStatus, v -> toggleRotation()));
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.setBackgroundColor(Color.BLACK);
        scroll.addView(row, new ScrollView.LayoutParams(
                ScrollView.LayoutParams.MATCH_PARENT, ScrollView.LayoutParams.MATCH_PARENT));
        setContentView(scroll);
    }

    @Override
    protected void onResume() {
        super.onResume();
        kioskStatus.setText("");
        checkDebug(false);
        checkCamera(0);
        checkTailscale();
        showRotation();
    }

    private LinearLayout cell(String label, TextView status, View.OnClickListener tap) {
        LinearLayout cell = new LinearLayout(this);
        cell.setOrientation(LinearLayout.VERTICAL);
        cell.setGravity(Gravity.CENTER);
        cell.addView(link(label, tap));
        cell.addView(status);
        LinearLayout.LayoutParams params = wide
                ? new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                : new LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.MATCH_PARENT,
                        LinearLayout.LayoutParams.WRAP_CONTENT);
        params.setMargins(dp(8), dp(8), dp(8), dp(8));
        cell.setLayoutParams(params);
        return cell;
    }

    private Button link(String label, View.OnClickListener tap) {
        Button button = new Button(this);
        button.setText(label);
        button.setAllCaps(false);
        button.setTextColor(Color.WHITE);
        button.setTextSize(TypedValue.COMPLEX_UNIT_SP, 21);
        button.setTypeface(Typeface.DEFAULT);
        button.setBackgroundColor(Color.rgb(28, 28, 28));
        button.setGravity(Gravity.CENTER);
        button.setOnClickListener(tap);
        button.setMinHeight(dp(72));
        button.setPadding(dp(4), dp(8), dp(4), dp(8));
        return button;
    }

    private TextView status() {
        TextView text = new TextView(this);
        text.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        text.setTextColor(GREY);
        text.setGravity(Gravity.CENTER);
        text.setPadding(0, dp(10), 0, 0);
        text.setMinLines(2);
        return text;
    }

    private void say(TextView view, String text, int color) {
        main.post(() -> {
            view.setText(text);
            view.setTextColor(color);
        });
    }

    // ── Trådløs fejlretning ────────────────────────────────────────────────

    private void openDebug() {
        checkDebug(true);
    }

    /** Ask the hub whether it has adb to this phone; open the setting only when it has not. */
    private void checkDebug(boolean tapped) {
        say(debugStatus, "Tjekker forbindelsen…", GREY);
        new Thread(() -> {
            JSONObject body = get("/api/kiosk/status");
            if (body != null && body.optBoolean("adb")) {
                say(debugStatus, "OK: hubben har forbindelse", GREEN);
                return;
            }
            if (body == null) {
                say(debugStatus, "Kan ikke nå hubben", RED);
            } else {
                say(debugStatus, tapped
                        ? "Slå det til. Hubben finder telefonen inden for et par minutter."
                        : "Ingen forbindelse. Tryk for at slå det til.", RED);
            }
            if (tapped) {
                main.post(this::openDebugSettings);
            }
        }).start();
    }

    private void openDebugSettings() {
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

    // ── Kiosk ──────────────────────────────────────────────────────────────

    private void openKiosk() {
        say(kioskStatus, "Åbner kiosken…", GREY);
        try {
            Intent intent = new Intent(Intent.ACTION_VIEW, Uri.parse(HUB));
            // The installed web app runs fullscreen; a Chrome tab shows the address bar.
            intent.setPackage(webApp() != null ? webApp() : "com.android.chrome");
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            startActivity(intent);
        } catch (RuntimeException e) {
            say(kioskStatus, "Chrome kunne ikke åbnes", RED);
        }
    }

    /** Chrome's installed copy of the kiosk page (org.chromium.webapk.*), if any. */
    private String webApp() {
        Intent view = new Intent(Intent.ACTION_VIEW, Uri.parse(HUB));
        for (android.content.pm.ResolveInfo info : getPackageManager().queryIntentActivities(view, 0)) {
            String pkg = info.activityInfo.packageName;
            if (pkg.startsWith("org.chromium.webapk.")) return pkg;
        }
        return null;
    }

    // ── Kamera ─────────────────────────────────────────────────────────────

    /**
     * Start the camera app's own activity. Starting its camera service directly from
     * here is refused by Android (a camera service needs its own app in front).
     */
    private void openCamera() {
        say(cameraStatus, "Starter kameraet…", GREY);
        try {
            Intent intent = new Intent();
            intent.setComponent(new ComponentName(
                    "dk.ejdersted.gardencamera", "dk.ejdersted.gardencamera.MainActivity"));
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            startActivity(intent);
        } catch (RuntimeException e) {
            say(cameraStatus, "Kamera-appen mangler", RED);
            return;
        }
        checkCamera(8000);
    }

    private void checkCamera(long delayMs) {
        main.postDelayed(() -> new Thread(() -> {
            JSONObject body = get("/api/camera/status");
            if (body == null) {
                say(cameraStatus, "Kan ikke nå hubben", RED);
                return;
            }
            double age = body.optDouble("age", Double.NaN);
            if (body.optBoolean("available") && age < 60) {
                say(cameraStatus, "OK: billede for " + Math.round(age) + " s siden", GREEN);
            } else if (Double.isNaN(age)) {
                say(cameraStatus, "Intet billede hos hubben", RED);
            } else {
                say(cameraStatus, "Seneste billede er " + ago(age) + " gammelt", RED);
            }
        }).start(), delayMs);
    }

    private static String ago(double seconds) {
        long s = Math.round(seconds);
        if (s < 120) return s + " s";
        if (s < 7200) return (s / 60) + " min";
        if (s < 172800) return (s / 3600) + " t";
        return (s / 86400) + " dage";
    }

    // ── Tailscale ──────────────────────────────────────────────────────────

    /** The kiosk page uses the hub's ts.net name, so it only loads while Tailscale is up. */
    private void checkTailscale() {
        say(tailscaleStatus, "Tjekker…", GREY);
        new Thread(() -> {
            if (get(HUB + "/api/kiosk/status", false) != null) {
                say(tailscaleStatus, "OK: kiosken kan nå hubben", GREEN);
            } else {
                say(tailscaleStatus, "Nede. Tryk for at åbne Tailscale.", RED);
            }
        }).start();
    }

    private void openTailscale() {
        Intent intent = getPackageManager().getLaunchIntentForPackage("com.tailscale.ipn");
        if (intent == null) {
            say(tailscaleStatus, "Tailscale-appen mangler", RED);
            return;
        }
        say(tailscaleStatus, "Åbner Tailscale. Tjek at der står Connected.", GREY);
        startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
    }

    // ── Rotation ───────────────────────────────────────────────────────────

    /** 1 = lying on its side (the kiosk), 0 = upright. Auto-rotate stays off. */
    private boolean setRotation(int rotation) {
        if (!android.provider.Settings.System.canWrite(this)) {
            return false;
        }
        android.content.ContentResolver r = getContentResolver();
        android.provider.Settings.System.putInt(r, android.provider.Settings.System.ACCELEROMETER_ROTATION, 0);
        android.provider.Settings.System.putInt(r, android.provider.Settings.System.USER_ROTATION, rotation);
        return true;
    }

    private void toggleRotation() {
        int now = android.provider.Settings.System.getInt(
                getContentResolver(), android.provider.Settings.System.USER_ROTATION, 1);
        if (!setRotation(now == 1 ? 0 : 1)) {
            say(rotationStatus, "Giv appen lov til at ændre indstillinger", RED);
            startActivity(new Intent(android.provider.Settings.ACTION_MANAGE_WRITE_SETTINGS,
                    Uri.parse("package:" + getPackageName())).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        }
    }

    private void showRotation() {
        int now = android.provider.Settings.System.getInt(
                getContentResolver(), android.provider.Settings.System.USER_ROTATION, 1);
        say(rotationStatus, now == 0 ? "Stående. Tryk for liggende." : "Liggende. Tryk for stående.", GREY);
    }

    // ── Hub ────────────────────────────────────────────────────────────────

    /** LAN first: it needs no Tailscale. The hub's certificate is for its ts.net name. */
    private static JSONObject get(String path) {
        JSONObject body = get(HUB_LAN + path, true);
        return body != null ? body : get(HUB + path, false);
    }

    private static JSONObject get(String url, boolean lan) {
        HttpURLConnection conn = null;
        try {
            conn = (HttpURLConnection) new URL(url).openConnection();
            if (lan && conn instanceof HttpsURLConnection) {
                ((HttpsURLConnection) conn).setHostnameVerifier((host, session) ->
                        HttpsURLConnection.getDefaultHostnameVerifier().verify(HUB_NAME, session));
            }
            conn.setConnectTimeout(5000);
            conn.setReadTimeout(8000);
            if (conn.getResponseCode() != 200) return null;
            try (InputStream in = conn.getInputStream()) {
                ByteArrayOutputStream out = new ByteArrayOutputStream();
                byte[] buf = new byte[4096];
                for (int n; (n = in.read(buf)) > 0; ) out.write(buf, 0, n);
                return new JSONObject(out.toString("UTF-8"));
            }
        } catch (Exception e) {
            return null;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }
}
