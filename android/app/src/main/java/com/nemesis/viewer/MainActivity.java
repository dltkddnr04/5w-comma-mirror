package com.nemesis.viewer;

import android.app.Activity;
import android.content.SharedPreferences;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Color;
import android.graphics.Typeface;
import android.os.Bundle;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.app.AlertDialog;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.Proxy;
import java.net.URL;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Plain, user-launched viewer for an authorized local frame service. */
public final class MainActivity extends Activity {
    private static final String PREFS = "viewer_settings";
    private static final int MAX_JPEG_BYTES = 8 * 1024 * 1024;
    private static final long FRAME_POLL_MS = 33L;
    private static final long EMPTY_BACKOFF_MS = 200L;
    private static final long ERROR_BACKOFF_MS = 500L;
    private static final long STALE_AFTER_MS = 1500L;
    private static final long DISCOVERY_RETRY_MS = 5000L;

    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService network = Executors.newSingleThreadExecutor();
    private EditText hostInput;
    private EditText portInput;
    private EditText tokenInput;
    private TextView diagnostic;
    private TextView placeholder;
    private ImageView frameView;
    private Button connectButton;
    private Button fullscreenButton;
    private Button discoverButton;
    private boolean discovering;
    private boolean destroyed;
    private LinearLayout settingsScroll;
    private ScrollView settingsViewport;
    private TextView titleView;
    private TextView subtitleView;
    private LinearLayout fullscreenToolbar;
    private boolean fullscreen;
    private android.widget.CheckBox parkedCheck;
    private boolean connected;
    private boolean resumed;
    private long generation;
    private long nextDiscoveryAt;
    private long lastSequence;
    private String streamEpoch;
    private long lastFrameAt;
    private long priorFrameAt;
    private long framesShown;
    private long totalFrameBytes;
    private long emptyResponses;
    private long networkErrors;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        if (Build.VERSION.SDK_INT >= 21) getWindow().setStatusBarColor(Color.rgb(244, 246, 248));
        if (Build.VERSION.SDK_INT >= 23) getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR);
        buildUi();
        loadSettings();
    }

    private void buildUi() {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(Color.rgb(244, 246, 248));
        root.setPadding(dp(16), dp(10), dp(16), dp(12));

        titleView = new TextView(this);
        titleView.setText("5W Comma Mirror");
        titleView.setTextSize(22);
        titleView.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        titleView.setTextColor(Color.rgb(23, 36, 53));
        root.addView(titleView, new LinearLayout.LayoutParams(-1, -2));

        subtitleView = new TextView(this);
        subtitleView.setText("Manual parked confirmation required; hardware park state is not verified.");
        subtitleView.setTextSize(13);
        subtitleView.setTextColor(Color.rgb(90, 103, 119));
        LinearLayout.LayoutParams subLp = new LinearLayout.LayoutParams(-1, -2);
        subLp.bottomMargin = dp(8);
        root.addView(subtitleView, subLp);

        settingsScroll = new LinearLayout(this);
        settingsScroll.setOrientation(LinearLayout.VERTICAL);
        settingsViewport = new ScrollView(this);
        settingsViewport.setFillViewport(false);
        LinearLayout settings = new LinearLayout(this);
        settings.setOrientation(LinearLayout.VERTICAL);
        addLabel(settings, "Private IPv4 address");
        hostInput = input("192.168.1.20", false);
        hostInput.setId(R.id.server_host);
        settings.addView(hostInput, fieldParams());
        addLabel(settings, "Port");
        portInput = input("8080", false);
        portInput.setId(R.id.server_port);
        portInput.setInputType(android.text.InputType.TYPE_CLASS_NUMBER);
        settings.addView(portInput, fieldParams());
        addLabel(settings, "Bearer token");
        tokenInput = input("", true);
        tokenInput.setId(R.id.bearer_token);
        tokenInput.setSingleLine(true);
        settings.addView(tokenInput, fieldParams());

        LinearLayout buttons = new LinearLayout(this);
        buttons.setOrientation(LinearLayout.HORIZONTAL);
        buttons.setGravity(Gravity.CENTER_VERTICAL);
        Button saveButton = new Button(this);
        saveButton.setId(R.id.save_settings);
        saveButton.setText("Save settings");
        saveButton.setOnClickListener(v -> saveSettings(true));
        buttons.addView(saveButton, new LinearLayout.LayoutParams(0, dp(48), 1));
        connectButton = new Button(this);
        connectButton.setId(R.id.connect_toggle);
        connectButton.setText("Connect");
        connectButton.setOnClickListener(v -> toggleConnection());
        LinearLayout.LayoutParams connectLp = new LinearLayout.LayoutParams(0, dp(48), 1);
        connectLp.leftMargin = dp(8);
        buttons.addView(connectButton, connectLp);
        settings.addView(buttons);
        discoverButton = new Button(this);
        discoverButton.setId(R.id.discover_server);
        discoverButton.setText("Discover server");
        discoverButton.setOnClickListener(v -> discoverServer(false));
        settings.addView(discoverButton, new LinearLayout.LayoutParams(-1, dp(42)));
        fullscreenButton = new Button(this);
        fullscreenButton.setId(R.id.fullscreen_toggle);
        fullscreenButton.setText("Full screen");
        fullscreenButton.setEnabled(false);
        fullscreenButton.setOnClickListener(v -> setFullscreen(true));
        settings.addView(fullscreenButton, new LinearLayout.LayoutParams(-1, dp(42)));
        parkedCheck = new android.widget.CheckBox(this);
        parkedCheck.setId(R.id.parked_confirmation);
        parkedCheck.setText("I confirm the vehicle is parked");
        parkedCheck.setTextSize(13);
        parkedCheck.setTextColor(Color.rgb(66, 79, 96));
        settings.addView(parkedCheck, new LinearLayout.LayoutParams(-1, dp(42)));
        settingsScroll.addView(settings);
        settingsViewport.addView(settingsScroll);
        root.addView(settingsViewport, new LinearLayout.LayoutParams(-1, -2));

        fullscreenToolbar = new LinearLayout(this);
        fullscreenToolbar.setOrientation(LinearLayout.HORIZONTAL);
        fullscreenToolbar.setGravity(Gravity.CENTER_VERTICAL);
        Button backButton = new Button(this);
        backButton.setId(R.id.fullscreen_back);
        backButton.setText("Back");
        backButton.setOnClickListener(v -> setFullscreen(false));
        fullscreenToolbar.addView(backButton, new LinearLayout.LayoutParams(0, dp(42), 1));
        Button settingsButton = new Button(this);
        settingsButton.setId(R.id.fullscreen_settings);
        settingsButton.setText("Settings");
        settingsButton.setOnClickListener(v -> setFullscreen(false));
        LinearLayout.LayoutParams toolbarButtonLp = new LinearLayout.LayoutParams(0, dp(42), 1);
        toolbarButtonLp.leftMargin = dp(4);
        fullscreenToolbar.addView(settingsButton, toolbarButtonLp);
        Button diagnosticsButton = new Button(this);
        diagnosticsButton.setId(R.id.fullscreen_diagnostics);
        diagnosticsButton.setText("Diagnostics");
        diagnosticsButton.setOnClickListener(v -> new AlertDialog.Builder(this)
                .setTitle("Frame diagnostics")
                .setMessage(diagnostic.getText())
                .setPositiveButton("OK", null)
                .show());
        LinearLayout.LayoutParams diagnosticsLp = new LinearLayout.LayoutParams(0, dp(42), 1);
        diagnosticsLp.leftMargin = dp(4);
        fullscreenToolbar.addView(diagnosticsButton, diagnosticsLp);
        fullscreenToolbar.setVisibility(View.GONE);
        root.addView(fullscreenToolbar, new LinearLayout.LayoutParams(-1, dp(46)));

        FrameLayout imageContainer = new FrameLayout(this);
        imageContainer.setBackgroundColor(Color.rgb(20, 27, 35));
        LinearLayout.LayoutParams imageLp = new LinearLayout.LayoutParams(-1, 0, 1f);
        imageLp.topMargin = dp(10);
        imageLp.bottomMargin = dp(8);
        root.addView(imageContainer, imageLp);
        frameView = new ImageView(this);
        frameView.setId(R.id.frame_image);
        frameView.setScaleType(ImageView.ScaleType.FIT_CENTER);
        frameView.setAdjustViewBounds(false);
        imageContainer.addView(frameView, new FrameLayout.LayoutParams(-1, -1));
        placeholder = new TextView(this);
        placeholder.setId(R.id.frame_placeholder);
        placeholder.setText("No frame available");
        placeholder.setTextSize(15);
        placeholder.setTextColor(Color.rgb(218, 225, 233));
        placeholder.setGravity(Gravity.CENTER);
        imageContainer.addView(placeholder, new FrameLayout.LayoutParams(-1, -1));

        diagnostic = new TextView(this);
        diagnostic.setId(R.id.diagnostics);
        diagnostic.setText("Disconnected");
        diagnostic.setTextSize(12);
        diagnostic.setTextColor(Color.rgb(66, 79, 96));
        diagnostic.setGravity(Gravity.CENTER_VERTICAL);
        diagnostic.setMaxLines(2);
        root.addView(diagnostic, new LinearLayout.LayoutParams(-1, dp(42)));
        setContentView(root);
    }

    private void addLabel(LinearLayout parent, String label) {
        TextView view = new TextView(this);
        view.setText(label);
        view.setTextSize(12);
        view.setTextColor(Color.rgb(66, 79, 96));
        parent.addView(view, new LinearLayout.LayoutParams(-1, dp(20)));
    }

    private EditText input(String hint, boolean password) {
        EditText edit = new EditText(this);
        edit.setSingleLine(true);
        edit.setTextSize(14);
        edit.setHint(hint);
        edit.setPadding(dp(10), 0, dp(10), 0);
        edit.setBackgroundColor(Color.WHITE);
        if (password) edit.setInputType(android.text.InputType.TYPE_CLASS_TEXT
                | android.text.InputType.TYPE_TEXT_VARIATION_PASSWORD);
        return edit;
    }

    private LinearLayout.LayoutParams fieldParams() {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, dp(44));
        lp.bottomMargin = dp(5);
        return lp;
    }

    private int dp(float value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private void loadSettings() {
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        hostInput.setText(prefs.getString("host", ""));
        portInput.setText(prefs.getString("port", "8765"));
        tokenInput.setText(prefs.getString("token", ""));
    }

    private void discoverServer(boolean connectAfter) {
        if (connected || discovering) return;
        String token = tokenInput.getText().toString().trim();
        if (token.isEmpty()) {
            setDiagnostic("Enter the bearer token before discovery; manual host and port entry is available");
            return;
        }
        discovering = true;
        discoverButton.setEnabled(false);
        connectButton.setEnabled(false);
        setDiagnostic("Searching the local network · you can also enter host and port manually");
        network.execute(() -> {
            Discovery.Result result = null;
            String error = null;
            try { result = Discovery.discover(token); }
            catch (Exception e) { error = e.getMessage() == null ? "Discovery failed" : e.getMessage(); }
            final Discovery.Result found = result;
            final String failure = error;
            main.post(() -> {
                if (destroyed) return;
                discovering = false;
                connectButton.setEnabled(true);
                discoverButton.setEnabled(!connected);
                if (!resumed || !token.equals(tokenInput.getText().toString().trim())) return;
                if (found == null) {
                    setDiagnostic(failure == null
                            ? "No server found · enter private IPv4 and port manually"
                            : "Discovery failed · enter host and port manually (" + failure + ")");
                    return;
                }
                hostInput.setText(found.host);
                portInput.setText(Integer.toString(found.port));
                saveSettings(false);
                setDiagnostic("Discovered " + found.host + ":" + found.port + " · settings saved");
                if (connectAfter && parkedCheck.isChecked()) toggleConnection();
            });
        });
    }

    private void saveSettings(boolean showMessage) {
        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                .putString("host", hostInput.getText().toString().trim())
                .putString("port", portInput.getText().toString().trim())
                .putString("token", tokenInput.getText().toString().trim())
                .apply();
        if (showMessage) setDiagnostic("Settings saved on this device");
    }

    private void toggleConnection() {
        if (connected) {
            stopConnection("Disconnected");
            return;
        }
        if (!parkedCheck.isChecked()) {
            clearFrame("Confirm the vehicle is parked before connecting");
            return;
        }
        if (hostInput.getText().toString().trim().isEmpty()) {
            discoverServer(true);
            return;
        }
        final Config config;
        try {
            config = readConfig();
        } catch (IllegalArgumentException error) {
            clearFrame(error.getMessage());
            return;
        }
        saveSettings(false);
        connected = true;
        fullscreenButton.setEnabled(true);
        generation++;
        lastSequence = 0;
        streamEpoch = null;
        lastFrameAt = 0;
        priorFrameAt = 0;
        framesShown = 0;
        totalFrameBytes = 0;
        emptyResponses = 0;
        networkErrors = 0;
        nextDiscoveryAt = 0;
        connectButton.setText("Disconnect");
        discoverButton.setEnabled(false);
        setDiagnostic("Connecting to " + config.host + ":" + config.port);
        requestFrame(generation, config);
    }

    private Config readConfig() {
        String host = hostInput.getText().toString().trim();
        String portText = portInput.getText().toString().trim();
        String token = tokenInput.getText().toString().trim();
        if (!isAllowedPrivateIpv4(host)) throw new IllegalArgumentException("Enter a private IPv4 address (or 127.0.0.1)");
        final int port;
        try { port = Integer.parseInt(portText); }
        catch (NumberFormatException e) { throw new IllegalArgumentException("Port must be a number from 1 to 65535"); }
        if (port < 1 || port > 65535) throw new IllegalArgumentException("Port must be a number from 1 to 65535");
        if (token.isEmpty()) throw new IllegalArgumentException("Enter the bearer token");
        if (token.indexOf('\r') >= 0 || token.indexOf('\n') >= 0) throw new IllegalArgumentException("Token cannot contain line breaks");
        return new Config(host, port, token);
    }

    private boolean isAllowedPrivateIpv4(String host) {
        String[] parts = host.split("\\.", -1);
        if (parts.length != 4) return false;
        int[] octets = new int[4];
        try {
            for (int i = 0; i < 4; i++) {
                if (parts[i].isEmpty() || (parts[i].length() > 1 && parts[i].charAt(0) == '0')) return false;
                octets[i] = Integer.parseInt(parts[i]);
                if (octets[i] < 0 || octets[i] > 255) return false;
            }
        } catch (NumberFormatException e) { return false; }
        return octets[0] == 10
                || (octets[0] == 127 && octets[1] == 0 && octets[2] == 0 && octets[3] == 1)
                || (octets[0] == 172 && octets[1] >= 16 && octets[1] <= 31)
                || (octets[0] == 192 && octets[1] == 168);
    }

    private void requestFrame(long requestGeneration, Config config) {
        if (!connected || !resumed || requestGeneration != generation) return;
        final long requestStartedAt = android.os.SystemClock.uptimeMillis();
        final boolean canDiscover = requestStartedAt >= nextDiscoveryAt && !config.host.equals("127.0.0.1");
        final long sequenceBefore = lastSequence;
        final String epochBefore = streamEpoch;
        network.execute(() -> {
            final FrameResult result = fetch(config, sequenceBefore, epochBefore);
            Discovery.Result candidate = null;
            final boolean discover = canDiscover && result.transportFailure;
            if (discover) {
                try { candidate = Discovery.discover(config.token); }
                catch (Exception ignored) { }
            }
            final Discovery.Result found = candidate;
            main.post(() -> {
                if (!connected || !resumed || requestGeneration != generation) {
                    if (result.bitmap != null) result.bitmap.recycle();
                    return;
                }
                handleResult(result, requestGeneration);
                if (discover) nextDiscoveryAt = android.os.SystemClock.uptimeMillis() + DISCOVERY_RETRY_MS;
                if (found != null && (!found.host.equals(config.host) || found.port != config.port)) {
                    hostInput.setText(found.host);
                    portInput.setText(Integer.toString(found.port));
                    getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                            .putString("host", found.host).putString("port", Integer.toString(found.port)).apply();
                    setDiagnostic("Reconnecting to discovered address " + found.host);
                    requestFrame(requestGeneration, new Config(found.host, found.port, config.token));
                    return;
                }
                long elapsed = android.os.SystemClock.uptimeMillis() - requestStartedAt;
                long delay = result.bitmap != null ? Math.max(0L, FRAME_POLL_MS - elapsed)
                        : (result.unavailable ? EMPTY_BACKOFF_MS : ERROR_BACKOFF_MS);
                main.postDelayed(() -> requestFrame(requestGeneration, config), delay);
            });
        });
    }

    private FrameResult fetch(Config config, long sequenceBefore, String epochBefore) {
        HttpURLConnection connection = null;
        try {
            URL url = new URL("http://" + config.host + ":" + config.port + "/v1/frame");
            connection = (HttpURLConnection) url.openConnection(Proxy.NO_PROXY);
            connection.setRequestMethod("GET");
            connection.setConnectTimeout(3000);
            connection.setReadTimeout(5000);
            connection.setInstanceFollowRedirects(false);
            connection.setUseCaches(false);
            connection.setRequestProperty("Authorization", "Bearer " + config.token);
            connection.setRequestProperty("Accept", "image/jpeg");
            int code = connection.getResponseCode();
            if (code == HttpURLConnection.HTTP_NO_CONTENT) return FrameResult.unavailable("Server reports no frame (204)");
            if (code != HttpURLConnection.HTTP_OK) return FrameResult.error("HTTP " + code);
            String contentType = connection.getContentType();
            if (contentType == null || !contentType.toLowerCase(Locale.US).startsWith("image/jpeg"))
                return FrameResult.error("Expected image/jpeg response");
            long sequence;
            try { sequence = Long.parseLong(connection.getHeaderField("X-Frame-Sequence")); }
            catch (Exception e) { return FrameResult.error("Missing or invalid X-Frame-Sequence"); }
            if (sequence <= 0) return FrameResult.error("Frame sequence must be positive");
            String epoch = connection.getHeaderField("X-Frame-Epoch");
            if (epoch != null) epoch = epoch.trim();
            boolean newEpoch = epoch != null && !epoch.isEmpty() && !epoch.equals(epochBefore);
            if (!newEpoch && sequence <= sequenceBefore) return FrameResult.error("Stale frame sequence " + sequence);
            if (newEpoch) sequenceBefore = 0;
            int length = connection.getContentLength();
            if (length > MAX_JPEG_BYTES) return FrameResult.error("Frame exceeds 8 MiB limit");
            byte[] bytes = readBounded(connection.getInputStream());
            BitmapFactory.Options bounds = new BitmapFactory.Options();
            bounds.inJustDecodeBounds = true;
            BitmapFactory.decodeByteArray(bytes, 0, bytes.length, bounds);
            if (bounds.outWidth <= 0 || bounds.outHeight <= 0 || (long) bounds.outWidth * bounds.outHeight > 40_000_000L)
                return FrameResult.error("Invalid or oversized JPEG dimensions");
            BitmapFactory.Options decode = new BitmapFactory.Options();
            decode.inSampleSize = sampleSize(bounds.outWidth, bounds.outHeight);
            Bitmap bitmap = BitmapFactory.decodeByteArray(bytes, 0, bytes.length, decode);
            if (bitmap == null) return FrameResult.error("Could not decode JPEG frame");
            return FrameResult.frame(bitmap, sequence, bytes.length, epoch);
        } catch (Exception e) {
            String message = e.getMessage();
            return FrameResult.transportError(message == null ? e.getClass().getSimpleName() : message);
        } finally {
            if (connection != null) connection.disconnect();
        }
    }

    private byte[] readBounded(InputStream input) throws Exception {
        try (InputStream in = input; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[8192];
            int total = 0;
            int count;
            while ((count = in.read(buffer)) != -1) {
                total += count;
                if (total > MAX_JPEG_BYTES) throw new IllegalArgumentException("Frame exceeds 8 MiB limit");
                out.write(buffer, 0, count);
            }
            return out.toByteArray();
        }
    }

    private int sampleSize(int width, int height) {
        int sample = 1;
        while ((long) (width / sample) * (height / sample) > 4_000_000L) sample *= 2;
        return sample;
    }

    private void handleResult(FrameResult result, long requestGeneration) {
        if (result.bitmap != null) {
            Bitmap old = frameView.getDrawable() == null ? null : ((android.graphics.drawable.BitmapDrawable) frameView.getDrawable()).getBitmap();
            frameView.setImageBitmap(result.bitmap);
            frameView.setVisibility(View.VISIBLE);
            placeholder.setVisibility(View.GONE);
            lastSequence = result.sequence;
            if (result.epoch != null && !result.epoch.isEmpty()) streamEpoch = result.epoch;
            lastFrameAt = android.os.SystemClock.uptimeMillis();
            final long frameSequence = result.sequence;
            main.postDelayed(() -> {
                if (connected && resumed && generation == requestGeneration
                        && lastSequence == frameSequence
                        && android.os.SystemClock.uptimeMillis() - lastFrameAt >= STALE_AFTER_MS
                        && frameView.getVisibility() == View.VISIBLE) {
                    clearFrame("Frame expired · waiting for update");
                }
            }, STALE_AFTER_MS);
            framesShown++;
            totalFrameBytes += result.bytes;
            long interval = priorFrameAt == 0 ? 0 : lastFrameAt - priorFrameAt;
            priorFrameAt = lastFrameAt;
            setDiagnostic(String.format(Locale.US, "Frame %d · %d B · shown %d / %d B · gaps %d · Δ %d ms",
                    result.sequence, result.bytes, framesShown, totalFrameBytes, emptyResponses, interval));
            if (old != null && old != result.bitmap && !old.isRecycled()) old.recycle();
        } else if (result.unavailable) {
            emptyResponses++;
            setDiagnostic("No frame (204) · gaps " + emptyResponses + " · last #" + lastSequence + " remains until expiry");
        } else {
            networkErrors++;
            clearFrame(result.message + " · errors " + networkErrors);
        }
    }

    private void clearFrame(String message) {
        Bitmap old = frameView.getDrawable() == null ? null : ((android.graphics.drawable.BitmapDrawable) frameView.getDrawable()).getBitmap();
        frameView.setImageDrawable(null);
        frameView.setVisibility(View.GONE);
        placeholder.setText(message);
        placeholder.setVisibility(View.VISIBLE);
        if (old != null && !old.isRecycled()) old.recycle();
        setDiagnostic(message);
    }

    private void stopConnection(String message) {
        connected = false;
        parkedCheck.setChecked(false);
        fullscreenButton.setEnabled(false);
        setFullscreen(false);
        generation++;
        main.removeCallbacksAndMessages(null);
        connectButton.setText("Connect");
        discoverButton.setEnabled(!discovering);
        clearFrame(message);
    }

    private void setDiagnostic(String message) {
        diagnostic.setText(message);
    }

    private void setFullscreen(boolean enabled) {
        fullscreen = enabled && connected;
        titleView.setVisibility(fullscreen ? View.GONE : View.VISIBLE);
        subtitleView.setVisibility(fullscreen ? View.GONE : View.VISIBLE);
        settingsViewport.setVisibility(fullscreen ? View.GONE : View.VISIBLE);
        fullscreenToolbar.setVisibility(fullscreen ? View.VISIBLE : View.GONE);
        fullscreenButton.setText(fullscreen ? "Exit full screen" : "Full screen");
        if (!fullscreen) fullscreenButton.setVisibility(View.VISIBLE);
    }

    @Override public void onBackPressed() {
        if (fullscreen) {
            setFullscreen(false);
            return;
        }
        super.onBackPressed();
    }

    @Override protected void onResume() {
        super.onResume();
        resumed = true;
        if (connected) {
            try {
                clearFrame("Reconnecting…");
                requestFrame(generation, readConfig());
            } catch (IllegalArgumentException error) {
                stopConnection(error.getMessage());
            }
        }
    }

    @Override protected void onPause() {
        resumed = false;
        generation++;
        main.removeCallbacksAndMessages(null);
        clearFrame("Paused · frame hidden");
        super.onPause();
    }

    @Override protected void onDestroy() {
        destroyed = true;
        network.shutdownNow();
        super.onDestroy();
    }

    private static final class Config {
        final String host; final int port; final String token;
        Config(String host, int port, String token) { this.host = host; this.port = port; this.token = token; }
    }

    private static final class FrameResult {
        final Bitmap bitmap; final long sequence; final int bytes; final String message;
        final String epoch; final boolean unavailable; final boolean transportFailure;
        private FrameResult(Bitmap bitmap, long sequence, int bytes, String message, String epoch, boolean unavailable, boolean transportFailure) {
            this.bitmap = bitmap; this.sequence = sequence; this.bytes = bytes;
            this.message = message; this.epoch = epoch; this.unavailable = unavailable;
            this.transportFailure = transportFailure;
        }
        static FrameResult frame(Bitmap bitmap, long sequence, int bytes, String epoch) {
            return new FrameResult(bitmap, sequence, bytes, null, epoch, false, false);
        }
        static FrameResult unavailable(String message) { return new FrameResult(null, 0, 0, message, null, true, false); }
        static FrameResult error(String message) { return new FrameResult(null, 0, 0, "Frame unavailable: " + message, null, false, false); }
        static FrameResult transportError(String message) { return new FrameResult(null, 0, 0, "Connection error: " + message, null, false, true); }
    }
}
