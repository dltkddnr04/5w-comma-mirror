package com.nemesis.viewer;

import android.app.Activity;
import android.content.SharedPreferences;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Color;
import android.graphics.Typeface;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.Proxy;
import java.net.URL;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Standard user-launched video viewer. It has no remote-input or vehicle-control path. */
public final class MainActivity extends Activity {
    private static final String PREFS = "viewer_settings";
    private static final String PREF_HOST = "host";
    private static final String PREF_PORT = "port";
    private static final String PREF_TOKEN_CLEANUP = "preview3_token_cleanup";
    private static final String DEFAULT_PORT = "8765";
    private static final int MAX_JPEG_BYTES = 8 * 1024 * 1024;
    private static final long FRAME_POLL_MS = 33L;
    private static final long EMPTY_BACKOFF_MS = 200L;
    private static final long ERROR_BACKOFF_MS = 500L;
    private static final long DISCOVERY_RETRY_MS = 5000L;
    private static final long STALE_AFTER_MS = 1500L;
    private static final long MAX_DECODE_PIXELS = 4_000_000L;

    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService network = Executors.newSingleThreadExecutor();
    private FrameLayout root;
    private LinearLayout videoPane;
    private FrameLayout imageArea;
    private LinearLayout leftRail;
    private ImageView frameView;
    private TextView placeholder;
    private TextView connectionStatus;
    private TextView frameDiagnostics;
    private FrameLayout settingsPanel;
    private FrameLayout diagnosticsPanel;
    private EditText hostInput;
    private EditText portInput;
    private boolean resumed;
    private boolean destroyed;
    private boolean running;
    private boolean discovering;
    private long generation;
    private long nextDiscoveryAt;
    private long lastSequence;
    private String streamEpoch;
    private String lastEtag;
    private long lastFrameAt;
    private long priorFrameAt;
    private long framesShown;
    private long totalFrameBytes;
    private long gaps;
    private long duplicates;
    private long networkErrors;
    private float frameAspect;

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        buildUi();
        loadSettings();
        applyImmersiveMode();
    }

    private void buildUi() {
        root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);

        videoPane = new LinearLayout(this);
        videoPane.setOrientation(LinearLayout.HORIZONTAL);
        videoPane.setBackgroundColor(Color.BLACK);
        root.addView(videoPane, new FrameLayout.LayoutParams(-1, -1));

        leftRail = new LinearLayout(this);
        leftRail.setId(R.id.left_controls);
        leftRail.setOrientation(LinearLayout.VERTICAL);
        leftRail.setGravity(Gravity.TOP | Gravity.CENTER_HORIZONTAL);
        leftRail.setPadding(dp(4), dp(8), dp(4), dp(8));
        leftRail.setBackgroundColor(Color.rgb(24, 31, 40));
        videoPane.addView(leftRail, new LinearLayout.LayoutParams(dp(72), -1));

        TextView title = new TextView(this);
        title.setText("5W\nComma");
        title.setGravity(Gravity.CENTER);
        title.setTextSize(14);
        title.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        title.setTextColor(Color.WHITE);
        leftRail.addView(title, new LinearLayout.LayoutParams(-1, dp(58)));

        connectionStatus = new TextView(this);
        connectionStatus.setId(R.id.connection_status);
        connectionStatus.setText("Starting…");
        connectionStatus.setTextSize(11);
        connectionStatus.setTextColor(Color.rgb(197, 207, 219));
        connectionStatus.setGravity(Gravity.CENTER);
        leftRail.addView(connectionStatus, new LinearLayout.LayoutParams(-1, dp(62)));

        addRailButton(leftRail, R.id.video_back, "Back", v -> onBackPressed());
        addRailButton(leftRail, R.id.open_settings, "Settings", v -> showPanel(settingsPanel));
        addRailButton(leftRail, R.id.open_diagnostics, "Info", v -> {
            refreshDiagnostics();
            showPanel(diagnosticsPanel);
        });
        addRailButton(leftRail, R.id.reconnect, "Reconnect", v -> restartConnection());

        imageArea = new FrameLayout(this);
        imageArea.setId(R.id.video_surface);
        imageArea.setBackgroundColor(Color.BLACK);
        videoPane.addView(imageArea, new LinearLayout.LayoutParams(0, -1, 1f));
        frameView = new ImageView(this);
        frameView.setId(R.id.frame_image);
        frameView.setScaleType(ImageView.ScaleType.FIT_CENTER);
        frameView.setAdjustViewBounds(false);
        frameView.setVisibility(View.GONE);
        imageArea.addView(frameView, new FrameLayout.LayoutParams(-1, -1));
        placeholder = new TextView(this);
        placeholder.setId(R.id.frame_placeholder);
        placeholder.setText("Waiting for video…");
        placeholder.setTextSize(16);
        placeholder.setTextColor(Color.rgb(220, 225, 232));
        placeholder.setGravity(Gravity.CENTER);
        imageArea.addView(placeholder, new FrameLayout.LayoutParams(-1, -1));
        root.addOnLayoutChangeListener((v, left, top, right, bottom, oldLeft, oldTop, oldRight, oldBottom) -> updateRailWidth());
        settingsPanel = buildSettingsPanel();
        settingsPanel.setId(R.id.settings_panel);
        settingsPanel.setVisibility(View.GONE);
        root.addView(settingsPanel, new FrameLayout.LayoutParams(-1, -1));

        diagnosticsPanel = buildDiagnosticsPanel();
        diagnosticsPanel.setId(R.id.diagnostics_panel);
        diagnosticsPanel.setVisibility(View.GONE);
        root.addView(diagnosticsPanel, new FrameLayout.LayoutParams(-1, -1));

        setContentView(root);
    }

    private void addRailButton(LinearLayout rail, int id, String label, View.OnClickListener listener) {
        Button button = new Button(this);
        button.setId(id);
        button.setText(label);
        button.setTextSize(11);
        button.setMinWidth(0);
        button.setPadding(dp(2), 0, dp(2), 0);
        button.setOnClickListener(listener);
        rail.addView(button, new LinearLayout.LayoutParams(-1, dp(54)));
    }

    private void updateRailWidth() {
        if (root == null || leftRail == null || root.getWidth() <= 0 || root.getHeight() <= 0) return;
        int minimum = dp(72);
        int naturalSpare = frameAspect > 0
                ? root.getWidth() - Math.round(root.getHeight() * frameAspect)
                : 0;
        int maximum = Math.min(dp(240), Math.round(root.getWidth() * 0.35f));
        int width = naturalSpare >= minimum ? Math.min(maximum, naturalSpare) : minimum;
        width = Math.max(minimum, width);
        LinearLayout.LayoutParams params = (LinearLayout.LayoutParams) leftRail.getLayoutParams();
        if (params.width != width) {
            params.width = width;
            leftRail.setLayoutParams(params);
        }
    }

    private FrameLayout buildSettingsPanel() {
        FrameLayout panel = new FrameLayout(this);
        panel.setBackgroundColor(Color.rgb(244, 246, 248));
        ScrollView scroll = new ScrollView(this);
        LinearLayout content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(dp(24), dp(20), dp(24), dp(20));
        scroll.addView(content);
        panel.addView(scroll, new FrameLayout.LayoutParams(-1, -1));

        TextView heading = heading("Video settings");
        content.addView(heading, new LinearLayout.LayoutParams(-1, -2));
        TextView help = new TextView(this);
        help.setText("The viewer connects automatically. You can discover a server or set a private IPv4 address and port.");
        help.setTextSize(14);
        help.setTextColor(Color.rgb(77, 91, 108));
        LinearLayout.LayoutParams helpLp = new LinearLayout.LayoutParams(-1, -2);
        helpLp.bottomMargin = dp(18);
        content.addView(help, helpLp);

        addFormLabel(content, "Private IPv4 address");
        hostInput = input("10.0.2.2");
        hostInput.setId(R.id.server_host);
        content.addView(hostInput, fieldParams());
        addFormLabel(content, "Viewer port");
        portInput = input(DEFAULT_PORT);
        portInput.setId(R.id.server_port);
        portInput.setInputType(android.text.InputType.TYPE_CLASS_NUMBER);
        content.addView(portInput, fieldParams());

        Button save = new Button(this);
        save.setId(R.id.save_settings);
        save.setText("Save and return to video");
        save.setOnClickListener(v -> saveAndReconnect());
        content.addView(save, buttonParams());
        Button discover = new Button(this);
        discover.setId(R.id.discover_server);
        discover.setText("Discover and connect");
        discover.setOnClickListener(v -> {
            saveSettings();
            stopPolling();
            showVideo();
            discoverAndConnect();
        });
        content.addView(discover, buttonParams());
        Button back = new Button(this);
        back.setId(R.id.settings_back);
        back.setText("Back to video");
        back.setOnClickListener(v -> showVideo());
        content.addView(back, buttonParams());
        return panel;
    }

    private FrameLayout buildDiagnosticsPanel() {
        FrameLayout panel = new FrameLayout(this);
        panel.setBackgroundColor(Color.rgb(244, 246, 248));
        LinearLayout content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(dp(24), dp(20), dp(24), dp(20));
        panel.addView(content, new FrameLayout.LayoutParams(-1, -1));
        TextView heading = heading("Diagnostics");
        content.addView(heading, new LinearLayout.LayoutParams(-1, -2));
        frameDiagnostics = new TextView(this);
        frameDiagnostics.setId(R.id.frame_diagnostics);
        frameDiagnostics.setTextSize(14);
        frameDiagnostics.setTextColor(Color.rgb(48, 61, 77));
        frameDiagnostics.setGravity(Gravity.TOP | Gravity.START);
        frameDiagnostics.setPadding(0, dp(14), 0, dp(14));
        content.addView(frameDiagnostics, new LinearLayout.LayoutParams(-1, 0, 1f));
        Button back = new Button(this);
        back.setId(R.id.diagnostics_back);
        back.setText("Back to video");
        back.setOnClickListener(v -> showVideo());
        content.addView(back, buttonParams());
        return panel;
    }

    private TextView heading(String text) {
        TextView view = new TextView(this);
        view.setText(text);
        view.setTextSize(24);
        view.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        view.setTextColor(Color.rgb(23, 36, 53));
        view.setPadding(0, 0, 0, dp(10));
        return view;
    }

    private void addFormLabel(LinearLayout parent, String label) {
        TextView view = new TextView(this);
        view.setText(label);
        view.setTextSize(13);
        view.setTextColor(Color.rgb(66, 79, 96));
        parent.addView(view, new LinearLayout.LayoutParams(-1, dp(22)));
    }

    private EditText input(String hint) {
        EditText edit = new EditText(this);
        edit.setSingleLine(true);
        edit.setTextSize(15);
        edit.setHint(hint);
        edit.setPadding(dp(10), 0, dp(10), 0);
        edit.setBackgroundColor(Color.WHITE);
        return edit;
    }

    private LinearLayout.LayoutParams fieldParams() {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, dp(48));
        lp.bottomMargin = dp(14);
        return lp;
    }

    private LinearLayout.LayoutParams buttonParams() {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, dp(50));
        lp.topMargin = dp(8);
        return lp;
    }

    private int dp(float value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private void loadSettings() {
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        hostInput.setText(prefs.getString(PREF_HOST, ""));
        portInput.setText(prefs.getString(PREF_PORT, DEFAULT_PORT));
        if (!prefs.getBoolean(PREF_TOKEN_CLEANUP, false)) {
            prefs.edit().remove("token").putBoolean(PREF_TOKEN_CLEANUP, true).apply();
        }
    }

    private void saveSettings() {
        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                .putString(PREF_HOST, hostInput.getText().toString().trim())
                .putString(PREF_PORT, portInput.getText().toString().trim())
                .apply();
    }

    private void saveAndReconnect() {
        saveSettings();
        showVideo();
        restartConnection();
    }

    private void showPanel(View panel) {
        videoPane.setVisibility(View.GONE);
        settingsPanel.setVisibility(panel == settingsPanel ? View.VISIBLE : View.GONE);
        diagnosticsPanel.setVisibility(panel == diagnosticsPanel ? View.VISIBLE : View.GONE);
    }

    private void showVideo() {
        settingsPanel.setVisibility(View.GONE);
        diagnosticsPanel.setVisibility(View.GONE);
        videoPane.setVisibility(View.VISIBLE);
        applyImmersiveMode();
    }

    private void applyImmersiveMode() {
        if (Build.VERSION.SDK_INT >= 19) {
            int flags = View.SYSTEM_UI_FLAG_FULLSCREEN
                    | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                    | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                    | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                    | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                    | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION;
            getWindow().getDecorView().setSystemUiVisibility(flags);
        }
    }

    @Override public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus && videoPane != null && videoPane.getVisibility() == View.VISIBLE) applyImmersiveMode();
    }

    @Override public void onBackPressed() {
        if (settingsPanel != null && settingsPanel.getVisibility() == View.VISIBLE) {
            showVideo();
            return;
        }
        if (diagnosticsPanel != null && diagnosticsPanel.getVisibility() == View.VISIBLE) {
            showVideo();
            return;
        }
        super.onBackPressed();
    }

    @Override protected void onResume() {
        super.onResume();
        resumed = true;
        applyImmersiveMode();
        if (!running) startAutoConnection();
    }

    @Override protected void onPause() {
        resumed = false;
        running = false;
        discovering = false;
        generation++;
        main.removeCallbacksAndMessages(null);
        lastEtag = null;
        lastSequence = 0;
        streamEpoch = null;
        clearFrame("Paused · video hidden");
        super.onPause();
    }

    @Override protected void onDestroy() {
        destroyed = true;
        network.shutdownNow();
        super.onDestroy();
    }

    private void startAutoConnection() {
        if (!resumed || destroyed || running || discovering) return;
        Config saved = readSavedConfig();
        if (saved == null) {
            discoverAndConnect();
        } else {
            beginPolling(saved);
        }
    }

    private Config readSavedConfig() {
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        String host = prefs.getString(PREF_HOST, "").trim();
        String textPort = prefs.getString(PREF_PORT, DEFAULT_PORT).trim();
        if (!isAllowedPrivateIpv4(host)) return null;
        int port;
        try { port = Integer.parseInt(textPort); }
        catch (NumberFormatException e) { return null; }
        if (port < 1 || port > 65535) return null;
        return new Config(host, port);
    }

    private void beginPolling(Config config) {
        if (!resumed || destroyed) return;
        generation++;
        running = true;
        discovering = false;
        lastSequence = 0;
        streamEpoch = null;
        lastEtag = null;
        lastFrameAt = 0;
        priorFrameAt = 0;
        framesShown = 0;
        totalFrameBytes = 0;
        gaps = 0;
        duplicates = 0;
        networkErrors = 0;
        nextDiscoveryAt = 0;
        updateStatus("Connecting · " + config.host + ":" + config.port);
        clearFrame("Connecting to video…");
        requestFrame(generation, config);
    }

    private void restartConnection() {
        stopPolling();
        Config config = readConfigFromInputs();
        if (config == null) {
            discoverAndConnect();
        } else {
            saveSettings();
            beginPolling(config);
        }
    }

    private Config readConfigFromInputs() {
        String host = hostInput.getText().toString().trim();
        String portText = portInput.getText().toString().trim();
        if (host.isEmpty()) return null;
        if (!isAllowedPrivateIpv4(host)) {
            setError("Enter a private IPv4 address or leave it blank to discover");
            return null;
        }
        final int port;
        try { port = Integer.parseInt(portText); }
        catch (NumberFormatException e) {
            setError("Port must be between 1 and 65535");
            return null;
        }
        if (port < 1 || port > 65535) {
            setError("Port must be between 1 and 65535");
            return null;
        }
        return new Config(host, port);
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

    private void discoverAndConnect() {
        if (!resumed || destroyed || discovering || running) return;
        discovering = true;
        final long discoveryGeneration = ++generation;
        updateStatus("Searching local network…");
        network.execute(() -> {
            Discovery.Result found = null;
            String failure = null;
            try { found = Discovery.discover(); }
            catch (Exception e) { failure = e.getMessage(); }
            final Discovery.Result result = found;
            final String message = failure;
            main.post(() -> {
                if (destroyed || discoveryGeneration != generation) return;
                discovering = false;
                if (!resumed) return;
                if (result == null) {
                    updateStatus("Waiting for server · retrying");
                    clearFrame(message == null ? "No server found · retrying discovery" : "Discovery error · retrying");
                    main.postDelayed(this::startAutoConnection, DISCOVERY_RETRY_MS);
                    return;
                }
                hostInput.setText(result.host);
                portInput.setText(Integer.toString(result.port));
                saveSettings();
                beginPolling(new Config(result.host, result.port));
            });
        });
    }

    private void requestFrame(long requestGeneration, Config config) {
        if (!running || !resumed || requestGeneration != generation) return;
        final long requestStartedAt = android.os.SystemClock.uptimeMillis();
        final boolean mayDiscover = requestStartedAt >= nextDiscoveryAt
                && !config.host.equals("127.0.0.1");
        final long sequenceBefore = lastSequence;
        final String epochBefore = streamEpoch;
        final String etagBefore = lastEtag;
        network.execute(() -> {
            final FrameResult result = fetch(config, sequenceBefore, epochBefore, etagBefore);
            Discovery.Result replacement = null;
            if (mayDiscover && result.transportFailure) {
                try { replacement = Discovery.discover(); }
                catch (Exception ignored) { }
            }
            final Discovery.Result found = replacement;
            main.post(() -> {
                if (!running || !resumed || requestGeneration != generation) {
                    if (result.bitmap != null) result.bitmap.recycle();
                    return;
                }
                handleResult(result, requestGeneration);
                if (result.transportFailure && mayDiscover)
                    nextDiscoveryAt = android.os.SystemClock.uptimeMillis() + DISCOVERY_RETRY_MS;
                if (found != null && (!found.host.equals(config.host) || found.port != config.port)) {
                    hostInput.setText(found.host);
                    portInput.setText(Integer.toString(found.port));
                    saveSettings();
                    updateStatus("Reconnected · " + found.host + ":" + found.port);
                    requestFrame(requestGeneration, new Config(found.host, found.port));
                    return;
                }
                long elapsed = android.os.SystemClock.uptimeMillis() - requestStartedAt;
                long delay;
                if (result.bitmap != null || result.unchanged)
                    delay = Math.max(0L, FRAME_POLL_MS - elapsed);
                else if (result.unavailable)
                    delay = EMPTY_BACKOFF_MS;
                else
                    delay = ERROR_BACKOFF_MS;
                if (result.transportFailure && nextDiscoveryAt > android.os.SystemClock.uptimeMillis())
                    delay = Math.max(delay, nextDiscoveryAt - android.os.SystemClock.uptimeMillis());
                main.postDelayed(() -> requestFrame(requestGeneration, config), delay);
            });
        });
    }

    private FrameResult fetch(Config config, long sequenceBefore, String epochBefore, String etagBefore) {
        HttpURLConnection connection = null;
        try {
            URL url = new URL("http://" + config.host + ":" + config.port + "/v1/frame");
            connection = (HttpURLConnection) url.openConnection(Proxy.NO_PROXY);
            connection.setRequestMethod("GET");
            connection.setConnectTimeout(2500);
            connection.setReadTimeout(2500);
            connection.setInstanceFollowRedirects(false);
            connection.setUseCaches(false);
            connection.setRequestProperty("Accept", "image/jpeg");
            if (etagBefore != null && !etagBefore.isEmpty()) connection.setRequestProperty("If-None-Match", etagBefore);
            int code = connection.getResponseCode();
            if (code == HttpURLConnection.HTTP_NOT_MODIFIED) return FrameResult.unchanged("Frame unchanged");
            if (code == HttpURLConnection.HTTP_NO_CONTENT) return FrameResult.unavailable("No fresh frame (204)");
            if (code == HttpURLConnection.HTTP_NOT_FOUND) return FrameResult.transportError("HTTP 404");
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
            if (!newEpoch && sequence < sequenceBefore) return FrameResult.error("Stale frame sequence " + sequence);
            String etag = connection.getHeaderField("ETag");
            if (!newEpoch && sequence == sequenceBefore && sequenceBefore > 0)
                return FrameResult.unchanged("Duplicate frame sequence", epoch, etag);
            long ageMs = 0;
            String ageHeader = connection.getHeaderField("X-Frame-Age-Ms");
            if (ageHeader != null) {
                try { ageMs = Long.parseLong(ageHeader); }
                catch (NumberFormatException e) { return FrameResult.error("Invalid X-Frame-Age-Ms"); }
            }
            if (ageMs < 0) return FrameResult.error("Invalid X-Frame-Age-Ms");
            if (ageMs >= STALE_AFTER_MS) return FrameResult.unavailable("Frame expired before display");
            long ageObservedAt = android.os.SystemClock.uptimeMillis();
            int length = connection.getContentLength();
            if (length > MAX_JPEG_BYTES) return FrameResult.error("Frame exceeds 8 MiB limit");
            byte[] bytes = readBounded(connection.getInputStream());
            BitmapFactory.Options bounds = new BitmapFactory.Options();
            bounds.inJustDecodeBounds = true;
            BitmapFactory.decodeByteArray(bytes, 0, bytes.length, bounds);
            if (bounds.outWidth <= 0 || bounds.outHeight <= 0
                    || (long) bounds.outWidth * bounds.outHeight > 40_000_000L)
                return FrameResult.error("Invalid or oversized JPEG dimensions");
            BitmapFactory.Options decode = new BitmapFactory.Options();
            decode.inSampleSize = sampleSize(bounds.outWidth, bounds.outHeight);
            Bitmap bitmap = BitmapFactory.decodeByteArray(bytes, 0, bytes.length, decode);
            if (bitmap == null) return FrameResult.error("Could not decode JPEG frame");
            ageMs += android.os.SystemClock.uptimeMillis() - ageObservedAt;
            if (ageMs >= STALE_AFTER_MS) {
                bitmap.recycle();
                return FrameResult.unavailable("Frame expired before display");
            }
            return FrameResult.frame(bitmap, sequence, bytes.length, epoch, etag, ageMs,
                    (float) bounds.outWidth / (float) bounds.outHeight);
        } catch (Exception e) {
            String message = e.getMessage();
            return FrameResult.transportError(message == null ? e.getClass().getSimpleName() : message);
        } finally {
            if (connection != null) connection.disconnect();
        }
    }

    static int sampleSize(int width, int height) {
        int sample = 1;
        while ((long) (width / sample) * (height / sample) > MAX_DECODE_PIXELS) sample *= 2;
        return sample;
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

    private void handleResult(FrameResult result, long requestGeneration) {
        if (result.bitmap != null) {
            Bitmap old = frameView.getDrawable() == null ? null
                    : ((android.graphics.drawable.BitmapDrawable) frameView.getDrawable()).getBitmap();
            frameView.setImageBitmap(result.bitmap);
            frameView.setVisibility(View.VISIBLE);
            placeholder.setVisibility(View.GONE);
            frameAspect = result.aspect;
            updateRailWidth();
            lastSequence = result.sequence;
            if (result.epoch != null && !result.epoch.isEmpty()) streamEpoch = result.epoch;
            lastEtag = result.etag;
            lastFrameAt = android.os.SystemClock.uptimeMillis() - result.ageMs;
            final long sequence = result.sequence;
            final String epoch = streamEpoch;
            main.postDelayed(() -> {
                if (running && resumed && generation == requestGeneration
                        && lastSequence == sequence && equal(streamEpoch, epoch)
                        && android.os.SystemClock.uptimeMillis() - lastFrameAt >= STALE_AFTER_MS
                        && frameView.getVisibility() == View.VISIBLE) {
                    clearFrame("Frame expired · waiting for update");
                    updateStatus("Waiting for fresh video");
                }
            }, Math.max(1L, STALE_AFTER_MS - result.ageMs));
            framesShown++;
            totalFrameBytes += result.bytes;
            long interval = priorFrameAt == 0 ? 0 : lastFrameAt - priorFrameAt;
            priorFrameAt = lastFrameAt;
            updateDiagnostics("Frame " + result.sequence + " · " + result.bytes + " B", interval);
            updateStatus("Live · " + result.sequence);
            if (old != null && old != result.bitmap && !old.isRecycled()) old.recycle();
        } else if (result.unchanged) {
            duplicates++;
            if (result.etag != null) lastEtag = result.etag;
            updateDiagnostics("Unchanged frame · " + result.message, -1);
        } else if (result.unavailable) {
            gaps++;
            updateStatus("Waiting for fresh video");
            updateDiagnostics(result.message, -1);
        } else {
            networkErrors++;
            if (result.transportFailure) {
                clearFrame("Connection lost · reconnecting");
                updateStatus("Connection lost · retrying");
            } else {
                clearFrame(result.message);
                updateStatus(result.message);
            }
            updateDiagnostics(result.message, -1);
        }
    }

    private void updateDiagnostics(String event, long intervalMs) {
        String interval = intervalMs < 0 ? "n/a" : intervalMs + " ms";
        String text = event
                + "\nFrames shown: " + framesShown
                + "\nJPEG bytes total: " + totalFrameBytes
                + "\nUnchanged/304: " + duplicates + " · empty/204: " + gaps
                + "\nNetwork errors: " + networkErrors + " · frame interval: " + interval
                + "\nEndpoint: " + hostInput.getText().toString().trim() + ":" + portInput.getText().toString().trim();
        frameDiagnostics.setText(text);
    }

    private void refreshDiagnostics() {
        updateDiagnostics(connectionStatus.getText().toString(), -1);
    }

    private void updateStatus(String message) {
        connectionStatus.setText(message);
        refreshDiagnostics();
    }

    private void setError(String message) {
        updateStatus(message);
        showPanel(settingsPanel);
    }

    private void clearFrame(String message) {
        Bitmap old = frameView.getDrawable() == null ? null
                : ((android.graphics.drawable.BitmapDrawable) frameView.getDrawable()).getBitmap();
        frameView.setImageDrawable(null);
        frameView.setVisibility(View.GONE);
        frameAspect = 0f;
        updateRailWidth();
        placeholder.setText(message);
        placeholder.setVisibility(View.VISIBLE);
        if (old != null && !old.isRecycled()) old.recycle();
    }

    private void stopPolling() {
        running = false;
        discovering = false;
        generation++;
        main.removeCallbacksAndMessages(null);
        clearFrame("Video paused");
    }

    private void restartConnection() {
        stopPolling();
        Config config = readConfigFromInputs();
        if (config == null) {
            if (hostInput.getText().toString().trim().isEmpty()) discoverAndConnect();
            return;
        }
        saveSettings();
        beginPolling(config);
    }

    private static boolean equal(String a, String b) {
        return a == null ? b == null : a.equals(b);
    }

    private static final class Config {
        final String host;
        final int port;
        Config(String host, int port) { this.host = host; this.port = port; }
    }

    private static final class FrameResult {
        final Bitmap bitmap;
        final long sequence;
        final long ageMs;
        final float aspect;
        final int bytes;
        final String message;
        final String epoch;
        final String etag;
        final boolean unavailable;
        final boolean unchanged;
        final boolean transportFailure;
        private FrameResult(Bitmap bitmap, long sequence, int bytes, long ageMs, float aspect, String message,
                            String epoch, String etag, boolean unavailable, boolean unchanged,
                            boolean transportFailure) {
            this.bitmap = bitmap; this.sequence = sequence; this.bytes = bytes; this.ageMs = ageMs;
            this.aspect = aspect; this.message = message;
            this.epoch = epoch; this.etag = etag; this.unavailable = unavailable;
            this.unchanged = unchanged; this.transportFailure = transportFailure;
        }
        static FrameResult frame(Bitmap bitmap, long sequence, int bytes, String epoch, String etag,
                                 long ageMs, float aspect) {
            return new FrameResult(bitmap, sequence, bytes, ageMs, aspect, null, epoch, etag, false, false, false);
        }
        static FrameResult unchanged(String message) {
            return new FrameResult(null, 0, 0, 0, 0f, message, null, null, false, true, false);
        }
        static FrameResult unchanged(String message, String epoch, String etag) {
            return new FrameResult(null, 0, 0, 0, 0f, message, epoch, etag, false, true, false);
        }
        static FrameResult unavailable(String message) {
            return new FrameResult(null, 0, 0, 0, 0f, message, null, null, true, false, false);
        }
        static FrameResult error(String message) {
            return new FrameResult(null, 0, 0, 0, 0f, "Frame unavailable: " + message, null, null, false, false, false);
        }
        static FrameResult transportError(String message) {
            return new FrameResult(null, 0, 0, 0, 0f, "Connection error: " + message, null, null, false, false, true);
        }
    }
}
