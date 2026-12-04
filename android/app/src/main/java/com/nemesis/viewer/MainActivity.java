package com.nemesis.viewer;

import android.app.Activity;
import android.content.SharedPreferences;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Color;
import android.graphics.Typeface;
import android.media.MediaCodecInfo;
import android.media.MediaCodecList;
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

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.Proxy;
import java.net.URL;
import java.util.ArrayList;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Native read-only four-feed viewer. It exposes no remote-control path. */
public final class MainActivity extends Activity {
    private static final String PREFS = "viewer_settings";
    private static final String PREF_HOST = "host";
    private static final String PREF_PORT = "port";
    private static final String PREF_TOKEN_CLEANUP = "preview3_token_cleanup";
    private static final String DEFAULT_PORT = "8765";
    private static final String[] FEED_IDS = {"ui", "wide", "narrow", "driver"};
    private static final String[] FEED_LABELS = {
            "Comma UI", "Wide Road", "Narrow Road", "Driver Monitoring"
    };
    private static final int MAX_JPEG_BYTES = 8 * 1024 * 1024;
    private static final long PRIMARY_POLL_MS = 50L;
    private static final long SECONDARY_POLL_MS = 200L;
    private static final long EMPTY_BACKOFF_MS = 200L;
    private static final long ERROR_BACKOFF_MS = 500L;
    private static final long DISCOVERY_RETRY_MS = 5000L;
    private static final long METADATA_POLL_MS = 1000L;
    private static final long STALE_AFTER_MS = 1500L;
    private static final long MAX_DECODE_PIXELS = 4_000_000L;
    private static final int BG = 0xff090b0e;
    private static final int TILE_BG = 0xff242d37;
    private static final int ACCENT = Color.rgb(65, 153, 255);

    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService network = Executors.newSingleThreadExecutor();
    private final FeedState[] feeds = new FeedState[FEED_IDS.length];

    private FrameLayout root;
    private LinearLayout contentRow;
    private LinearLayout leftRail;
    private FrameLayout primaryPane;
    private ImageView primaryImage;
    private TextView primaryPlaceholder;
    private TextView primaryName;
    private TextView primaryStatus;
    private LinearLayout secondaryStrip;
    private FrameLayout fullscreenPanel;
    private ImageView fullscreenImage;
    private TextView fullscreenFeedName;
    private TextView fullscreenStatus;
    private FrameLayout settingsPanel;
    private FrameLayout diagnosticsPanel;
    private String connectionStatus = "Starting…";
    private TextView diagnosticsText;
    private EditText hostInput;
    private EditText portInput;

    private Config config;
    private String selectedFeedId = "ui";
    private boolean resumed;
    private boolean destroyed;
    private boolean running;
    private boolean discovering;
    private boolean metadataBusy;
    private boolean frameBusy;
    private boolean v2Supported = true;
    private boolean fullscreen;
    private long generation;
    private long nextDiscoveryAt;
    private int secondaryCursor;
    private long nextPrimaryAt;
    private long nextSecondaryAt;

    private long framesShown;
    private long totalFrameBytes;
    private long gaps;
    private long duplicates;
    private long networkErrors;
    private long nextDiagnosticsAt;
    private String h264Decoders;

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        initFeedStates();
        buildUi();
        loadSettings();
        applyImmersiveMode();
    }

    static String[] feedOrder() {
        return FEED_IDS.clone();
    }

    static int secondaryStripWidth(int availableWidthPx, float density) {
        int min = Math.round(112f * density);
        int width = Math.round(availableWidthPx * 424f / 1832f);
        width = Math.max(min, width);
        return Math.min(width, Math.max(min, availableWidthPx - Math.round(160f * density)));
    }

    private void initFeedStates() {
        for (int i = 0; i < FEED_IDS.length; i++) {
            feeds[i] = new FeedState(FEED_IDS[i], FEED_LABELS[i]);
        }
    }

    private void buildUi() {
        root = new FrameLayout(this);
        root.setBackgroundColor(BG);

        contentRow = new LinearLayout(this);
        contentRow.setOrientation(LinearLayout.HORIZONTAL);
        contentRow.setBackgroundColor(BG);
        root.addView(contentRow, new FrameLayout.LayoutParams(-1, -1));

        leftRail = createRail(contentRow);
        leftRail.setId(R.id.left_controls);
        addRailButton(leftRail, R.id.fullscreen_toggle, RailIconView.Icon.FULLSCREEN,
                "Fullscreen", v -> setFullscreen(true));
        addRailButton(leftRail, R.id.reconnect, RailIconView.Icon.CONNECTION,
                "Reconnect", v -> restartConnection());
        addRailButton(leftRail, R.id.open_diagnostics, RailIconView.Icon.INFO, "Diagnostics", v -> {
            showPanel(diagnosticsPanel);
            refreshDiagnostics();
        });
        addRailButton(leftRail, R.id.open_settings, RailIconView.Icon.SETTINGS,
                "Settings", v -> showPanel(settingsPanel));
        addRailButton(leftRail, R.id.video_back, RailIconView.Icon.BACK,
                "Return to home", v -> finish());

        primaryPane = new FrameLayout(this);
        primaryPane.setId(R.id.primary_surface);
        primaryPane.setBackgroundColor(BG);
        LinearLayout.LayoutParams primaryLp = new LinearLayout.LayoutParams(0, -1, 1f);
        primaryLp.setMargins(dp(4), 0, dp(4), 0);
        contentRow.addView(primaryPane, primaryLp);
        primaryImage = makeImageView(R.id.primary_image);
        primaryPane.addView(primaryImage, new FrameLayout.LayoutParams(-1, -1));
        primaryPlaceholder = makeOverlayText(R.id.primary_placeholder, "Waiting for Comma UI…");
        primaryPane.addView(primaryPlaceholder, new FrameLayout.LayoutParams(-1, -1));
        primaryName = makeTag(R.id.primary_feed_name, "Comma UI", Gravity.TOP | Gravity.LEFT);
        primaryPane.addView(primaryName, overlayParams(Gravity.TOP | Gravity.LEFT));
        primaryStatus = makeTag(R.id.primary_feed_status, "Connecting", Gravity.BOTTOM | Gravity.LEFT);
        primaryPane.addView(primaryStatus, overlayParams(Gravity.BOTTOM | Gravity.LEFT));

        secondaryStrip = new LinearLayout(this);
        secondaryStrip.setId(R.id.secondary_strip);
        secondaryStrip.setOrientation(LinearLayout.VERTICAL);
        secondaryStrip.setBackgroundColor(Color.rgb(12, 15, 20));
        contentRow.addView(secondaryStrip, new LinearLayout.LayoutParams(dp(180), -1));
        for (FeedState feed : feeds) buildTile(feed);
        renderSecondaryStrip();

        fullscreenPanel = new FrameLayout(this);
        fullscreenPanel.setId(R.id.fullscreen_panel);
        fullscreenPanel.setBackgroundColor(Color.BLACK);
        fullscreenPanel.setVisibility(View.GONE);
        LinearLayout fullscreenRow = new LinearLayout(this);
        fullscreenPanel.addView(fullscreenRow, new FrameLayout.LayoutParams(-1, -1));
        LinearLayout fullscreenRail = createRail(fullscreenRow);
        addRailButton(fullscreenRail, R.id.fullscreen_back, RailIconView.Icon.MULTIVIEW,
                "Multiview", v -> setFullscreen(false));
        addRailButton(fullscreenRail, R.id.open_diagnostics, RailIconView.Icon.INFO, "Diagnostics", v -> {
            showPanel(diagnosticsPanel);
            refreshDiagnostics();
        });
        addRailButton(fullscreenRail, R.id.open_settings, RailIconView.Icon.SETTINGS,
                "Settings", v -> showPanel(settingsPanel));
        addRailButton(fullscreenRail, R.id.video_back, RailIconView.Icon.BACK,
                "Return to home", v -> finish());
        FrameLayout fullscreenContent = new FrameLayout(this);
        fullscreenRow.addView(fullscreenContent, new LinearLayout.LayoutParams(0, -1, 1f));
        fullscreenImage = makeImageView(R.id.fullscreen_image);
        fullscreenContent.addView(fullscreenImage, new FrameLayout.LayoutParams(-1, -1));
        fullscreenFeedName = makeTag(R.id.fullscreen_feed_name, "Comma UI", Gravity.TOP | Gravity.LEFT);
        fullscreenContent.addView(fullscreenFeedName, overlayParams(Gravity.TOP | Gravity.LEFT));
        fullscreenStatus = makeTag(R.id.fullscreen_feed_status, "Waiting for frame", Gravity.BOTTOM | Gravity.LEFT);
        fullscreenContent.addView(fullscreenStatus, overlayParams(Gravity.BOTTOM | Gravity.LEFT));
        root.addView(fullscreenPanel, new FrameLayout.LayoutParams(-1, -1));

        settingsPanel = buildSettingsPanel();
        settingsPanel.setId(R.id.settings_panel);
        settingsPanel.setVisibility(View.GONE);
        root.addView(settingsPanel, new FrameLayout.LayoutParams(-1, -1));

        diagnosticsPanel = buildDiagnosticsPanel();
        diagnosticsPanel.setId(R.id.diagnostics_panel);
        diagnosticsPanel.setVisibility(View.GONE);
        root.addView(diagnosticsPanel, new FrameLayout.LayoutParams(-1, -1));

        root.addOnLayoutChangeListener((v, l, t, r, b, ol, ot, or, ob) -> updateSecondaryStripWidth());
        setContentView(root);
    }

    private void buildTile(FeedState feed) {
        FrameLayout tile = new FrameLayout(this);
        tile.setId(tileViewId(feed.id));
        tile.setBackgroundColor(TILE_BG);
        tile.setOnClickListener(v -> selectFeed(feed.id));
        feed.tile = tile;

        feed.tileImage = makeImageView(tileImageId(feed.id));
        tile.addView(feed.tileImage, new FrameLayout.LayoutParams(-1, -1));
        feed.tilePlaceholder = makeOverlayText(tilePlaceholderId(feed.id), "Waiting…");
        tile.addView(feed.tilePlaceholder, new FrameLayout.LayoutParams(-1, -1));
        feed.tileLabel = makeTag(tileLabelId(feed.id), feed.label, Gravity.TOP | Gravity.LEFT);
        tile.addView(feed.tileLabel, overlayParams(Gravity.TOP | Gravity.LEFT));
        feed.tileStatus = makeTag(tileStatusId(feed.id), "No frame", Gravity.BOTTOM | Gravity.LEFT);
        tile.addView(feed.tileStatus, overlayParams(Gravity.BOTTOM | Gravity.LEFT));
    }

    private void renderSecondaryStrip() {
        secondaryStrip.removeAllViews();
        int count = FEED_IDS.length - 1;
        for (int i = 0; i < FEED_IDS.length; i++) {
            FeedState feed = feeds[i];
            if (feed.id.equals(selectedFeedId)) continue;
            if (feed.tile.getParent() != null) ((android.view.ViewGroup) feed.tile.getParent()).removeView(feed.tile);
            LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, 0, 1f);
            lp.bottomMargin = secondaryStrip.getChildCount() == count - 1 ? 0 : dp(4);
            secondaryStrip.addView(feed.tile, lp);
        }
        if (secondaryStrip.getChildCount() != count) throw new IllegalStateException("Canonical secondary count changed");
    }

    private void updateSecondaryStripWidth() {
        if (root == null || secondaryStrip == null || root.getWidth() <= 0) return;
        float density = getResources().getDisplayMetrics().density;
        int available = root.getWidth() - dp(80) - dp(8);
        int width = secondaryStripWidth(available, density);
        LinearLayout.LayoutParams lp = (LinearLayout.LayoutParams) secondaryStrip.getLayoutParams();
        if (lp.width != width) {
            lp.width = width;
            secondaryStrip.setLayoutParams(lp);
        }
    }

    private int tileViewId(String id) {
        if ("ui".equals(id)) return R.id.tile_ui;
        if ("wide".equals(id)) return R.id.tile_wide;
        if ("narrow".equals(id)) return R.id.tile_narrow;
        return R.id.tile_driver;
    }

    private int tileImageId(String id) {
        if ("ui".equals(id)) return R.id.tile_ui_image;
        if ("wide".equals(id)) return R.id.tile_wide_image;
        if ("narrow".equals(id)) return R.id.tile_narrow_image;
        return R.id.tile_driver_image;
    }

    private int tilePlaceholderId(String id) {
        if ("ui".equals(id)) return R.id.tile_ui_placeholder;
        if ("wide".equals(id)) return R.id.tile_wide_placeholder;
        if ("narrow".equals(id)) return R.id.tile_narrow_placeholder;
        return R.id.tile_driver_placeholder;
    }

    private int tileLabelId(String id) {
        if ("ui".equals(id)) return R.id.tile_ui_label;
        if ("wide".equals(id)) return R.id.tile_wide_label;
        if ("narrow".equals(id)) return R.id.tile_narrow_label;
        return R.id.tile_driver_label;
    }

    private int tileStatusId(String id) {
        if ("ui".equals(id)) return R.id.tile_ui_status;
        if ("wide".equals(id)) return R.id.tile_wide_status;
        if ("narrow".equals(id)) return R.id.tile_narrow_status;
        return R.id.tile_driver_status;
    }

    private ImageView makeImageView(int id) {
        ImageView image = new ImageView(this);
        image.setId(id);
        image.setScaleType(ImageView.ScaleType.FIT_CENTER);
        image.setAdjustViewBounds(false);
        image.setBackgroundColor(Color.BLACK);
        return image;
    }

    private TextView makeOverlayText(int id, String text) {
        TextView view = new TextView(this);
        view.setId(id);
        view.setText(text);
        view.setTextSize(13);
        view.setTextColor(Color.rgb(207, 216, 228));
        view.setGravity(Gravity.CENTER);
        return view;
    }

    private TextView makeTag(int id, String text, int gravity) {
        TextView view = new TextView(this);
        view.setId(id);
        view.setText(text);
        view.setTextSize(12);
        view.setTextColor(Color.WHITE);
        view.setGravity(Gravity.CENTER_VERTICAL);
        view.setBackgroundColor(0x99070A0E);
        view.setPadding(dp(8), dp(3), dp(8), dp(3));
        return view;
    }

    private FrameLayout.LayoutParams overlayParams(int gravity) {
        FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams(-2, dp(30), gravity);
        lp.setMargins(dp(6), dp(6), dp(6), dp(6));
        return lp;
    }

    private LinearLayout createRail(LinearLayout row) {
        ScrollView scroll = new ScrollView(this);
        scroll.setVerticalScrollBarEnabled(false);
        scroll.setBackgroundColor(0xff181d24);
        row.addView(scroll, new LinearLayout.LayoutParams(dp(80), -1));
        LinearLayout rail = new LinearLayout(this);
        rail.setOrientation(LinearLayout.VERTICAL);
        rail.setPadding(dp(8), dp(8), dp(8), dp(8));
        scroll.addView(rail);
        return rail;
    }

    private void addRailButton(LinearLayout rail, int id, RailIconView.Icon icon,
                               String label, View.OnClickListener listener) {
        RailIconView button = new RailIconView(this, icon, label);
        button.setId(id);
        button.setOnClickListener(listener);
        rail.addView(button, new LinearLayout.LayoutParams(-1, dp(52)));
    }

    private void styleButton(Button button) {
        button.setTextColor(0xffe4eaf0);
        button.setBackgroundColor(0xff242d37);
        button.setMinHeight(dp(48));
    }

    private FrameLayout buildSettingsPanel() {
        FrameLayout panel = new FrameLayout(this);
        panel.setBackgroundColor(Color.rgb(13, 16, 22));
        ScrollView scroll = new ScrollView(this);
        LinearLayout content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(dp(24), dp(20), dp(24), dp(20));
        scroll.addView(content);
        panel.addView(scroll, new FrameLayout.LayoutParams(-1, -1));
        content.addView(heading("Connection settings"), new LinearLayout.LayoutParams(-1, -2));
        addFormLabel(content, "Private IPv4 address");
        hostInput = input("10.0.2.2");
        hostInput.setId(R.id.server_host);
        content.addView(hostInput, fieldParams());
        addFormLabel(content, "Viewer port");
        portInput = input("8765");
        portInput.setId(R.id.server_port);
        portInput.setInputType(android.text.InputType.TYPE_CLASS_NUMBER);
        content.addView(portInput, fieldParams());

        Button save = new Button(this);
        save.setId(R.id.save_settings);
        save.setText("Save and reconnect");
        styleButton(save);
        save.setOnClickListener(v -> saveAndReconnect());
        content.addView(save, buttonParams());
        Button discover = new Button(this);
        discover.setId(R.id.discover_server);
        discover.setText("Discover and connect");
        styleButton(discover);
        discover.setOnClickListener(v -> {
            saveSettings();
            stopConnection();
            showVideo();
            discoverAndConnect();
        });
        content.addView(discover, buttonParams());
        Button back = new Button(this);
        back.setId(R.id.settings_back);
        back.setText("Back");
        styleButton(back);
        back.setOnClickListener(v -> showVideo());
        content.addView(back, buttonParams());
        return panel;
    }

    private FrameLayout buildDiagnosticsPanel() {
        FrameLayout panel = new FrameLayout(this);
        panel.setBackgroundColor(Color.rgb(13, 16, 22));
        LinearLayout content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(dp(24), dp(20), dp(24), dp(20));
        panel.addView(content, new FrameLayout.LayoutParams(-1, -1));
        content.addView(heading("Diagnostics"), new LinearLayout.LayoutParams(-1, -2));
        ScrollView scroll = new ScrollView(this);
        diagnosticsText = new TextView(this);
        diagnosticsText.setId(R.id.feed_diagnostics);
        diagnosticsText.setTextSize(13);
        diagnosticsText.setTextColor(Color.rgb(205, 215, 228));
        diagnosticsText.setGravity(Gravity.TOP | Gravity.START);
        scroll.addView(diagnosticsText);
        content.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1f));
        Button back = new Button(this);
        back.setId(R.id.diagnostics_back);
        back.setText("Back");
        styleButton(back);
        back.setOnClickListener(v -> showVideo());
        content.addView(back, buttonParams());
        return panel;
    }

    private TextView heading(String value) {
        TextView view = new TextView(this);
        view.setText(value);
        view.setTextSize(23);
        view.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        view.setTextColor(Color.WHITE);
        view.setPadding(0, 0, 0, dp(14));
        return view;
    }

    private void addFormLabel(LinearLayout parent, String label) {
        TextView view = new TextView(this);
        view.setText(label);
        view.setTextSize(13);
        view.setTextColor(Color.rgb(180, 192, 208));
        parent.addView(view, new LinearLayout.LayoutParams(-1, dp(24)));
    }

    private EditText input(String hint) {
        EditText edit = new EditText(this);
        edit.setSingleLine(true);
        edit.setTextSize(15);
        edit.setTextColor(Color.WHITE);
        edit.setHintTextColor(Color.rgb(120, 132, 148));
        edit.setHint(hint);
        edit.setPadding(dp(10), 0, dp(10), 0);
        edit.setBackgroundColor(Color.rgb(29, 34, 43));
        return edit;
    }

    private LinearLayout.LayoutParams fieldParams() {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, dp(48));
        lp.bottomMargin = dp(14);
        return lp;
    }

    private LinearLayout.LayoutParams buttonParams() {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, dp(48));
        lp.topMargin = dp(8);
        return lp;
    }

    private int dp(float value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private void loadSettings() {
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        hostInput.setText(prefs.getString(PREF_HOST, ""));
        portInput.setText(prefs.getString(PREF_PORT, "8765"));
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
        contentRow.setVisibility(View.GONE);
        fullscreenPanel.setVisibility(View.GONE);
        settingsPanel.setVisibility(panel == settingsPanel ? View.VISIBLE : View.GONE);
        diagnosticsPanel.setVisibility(panel == diagnosticsPanel ? View.VISIBLE : View.GONE);
        nextDiagnosticsAt = 0;
        fullscreen = false;
    }

    private void showVideo() {
        fullscreenPanel.setVisibility(View.GONE);
        settingsPanel.setVisibility(View.GONE);
        diagnosticsPanel.setVisibility(View.GONE);
        contentRow.setVisibility(View.VISIBLE);
        fullscreen = false;
        applyImmersiveMode();
    }

    private void setFullscreen(boolean enabled) {
        if (enabled) {
            fullscreen = true;
            contentRow.setVisibility(View.GONE);
            settingsPanel.setVisibility(View.GONE);
            diagnosticsPanel.setVisibility(View.GONE);
            fullscreenPanel.setVisibility(View.VISIBLE);
            updateFullscreenView();
        } else {
            fullscreen = false;
            fullscreenPanel.setVisibility(View.GONE);
            contentRow.setVisibility(View.VISIBLE);
        }
        applyImmersiveMode();
    }

    private void updateFullscreenView() {
        FeedState feed = feed(selectedFeedId);
        fullscreenFeedName.setText(feed.label);
        fullscreenStatus.setText(feed.statusText());
        fullscreenImage.setImageBitmap(feed.bitmap);
        fullscreenImage.setVisibility(feed.bitmap == null ? View.GONE : View.VISIBLE);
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
        if (hasFocus) applyImmersiveMode();
    }

    @Override public void onBackPressed() {
        if (fullscreen) {
            setFullscreen(false);
        } else if (settingsPanel.getVisibility() == View.VISIBLE
                || diagnosticsPanel.getVisibility() == View.VISIBLE) {
            showVideo();
        } else {
            super.onBackPressed();
        }
    }

    @Override protected void onResume() {
        super.onResume();
        resumed = true;
        applyImmersiveMode();
        if (!running) startAutoConnection();
    }

    @Override protected void onPause() {
        resumed = false;
        stopConnection();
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
        if (saved == null) discoverAndConnect();
        else beginPolling(saved);
    }

    private Config readSavedConfig() {
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        String host = prefs.getString(PREF_HOST, "").trim();
        String textPort = prefs.getString(PREF_PORT, "8765").trim();
        if (!isAllowedPrivateIpv4(host)) return null;
        try {
            int port = Integer.parseInt(textPort);
            return port > 0 && port <= 65535 ? new Config(host, port) : null;
        } catch (NumberFormatException error) {
            return null;
        }
    }

    private void beginPolling(Config next) {
        if (!resumed || destroyed) return;
        generation++;
        config = next;
        running = true;
        discovering = false;
        metadataBusy = false;
        frameBusy = false;
        v2Supported = true;
        secondaryCursor = 0;
        nextPrimaryAt = 0;
        nextSecondaryAt = 0;
        framesShown = totalFrameBytes = gaps = duplicates = networkErrors = 0;
        for (FeedState state : feeds) state.resetConnection();
        selectFeed(selectedFeedId);
        updateConnectionStatus("Connecting · " + config.host + ":" + config.port);
        requestMetadata(generation);
        requestNextFrame(generation);
    }

    private void restartConnection() {
        stopConnection();
        Config next = readConfigFromInputs();
        if (next == null) {
            if (hostInput.getText().toString().trim().isEmpty()) discoverAndConnect();
            return;
        }
        saveSettings();
        beginPolling(next);
    }

    private Config readConfigFromInputs() {
        String host = hostInput.getText().toString().trim();
        String portText = portInput.getText().toString().trim();
        if (host.isEmpty()) return null;
        if (!isAllowedPrivateIpv4(host)) {
            showConnectionError("Enter a private IPv4 address or leave blank to discover");
            return null;
        }
        try {
            int port = Integer.parseInt(portText);
            if (port < 1 || port > 65535) {
                showConnectionError("Port must be 1 to 65535");
                return null;
            }
            return new Config(host, port);
        } catch (NumberFormatException error) {
            showConnectionError("Port must be numeric");
            return null;
        }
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
        } catch (NumberFormatException error) {
            return false;
        }
        return octets[0] == 10
                || (octets[0] == 127 && octets[1] == 0 && octets[2] == 0 && octets[3] == 1)
                || (octets[0] == 172 && octets[1] >= 16 && octets[1] <= 31)
                || (octets[0] == 192 && octets[1] == 168);
    }

    private void discoverAndConnect() {
        if (!resumed || destroyed || discovering || running) return;
        discovering = true;
        final long current = ++generation;
        updateConnectionStatus("Discovering viewer…");
        network.execute(() -> {
            Discovery.Result found = null;
            try { found = Discovery.discoverLegacy(); }
            catch (IOException ignored) { }
            final Discovery.Result result = found;
            main.post(() -> {
                if (destroyed || current != generation) return;
                discovering = false;
                if (!resumed) return;
                if (result == null) {
                    updateConnectionStatus("No viewer · retrying");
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

    private void requestMetadata(long current) {
        if (!running || !resumed || current != generation || metadataBusy) return;
        metadataBusy = true;
        Config target = config;
        network.execute(() -> {
            MetadataResult result = fetchFeedMetadata(target);
            main.post(() -> {
                if (!running || !resumed || current != generation) return;
                metadataBusy = false;
                if (result.legacyServer) {
                    v2Supported = false;
                    applyLegacyFallback();
                } else if (result.feeds != null) {
                    v2Supported = true;
                    for (FeedMetadata metadata : result.feeds) applyMetadata(metadata);
                } else if (result.transportFailure) {
                    updateConnectionStatus("Viewer connected · feed list retrying");
                }
                main.postDelayed(() -> requestMetadata(current), METADATA_POLL_MS);
            });
        });
    }

    private MetadataResult fetchFeedMetadata(Config target) {
        HttpURLConnection connection = null;
        try {
            connection = open(target, "/v2/feeds");
            int code = connection.getResponseCode();
            if (code == HttpURLConnection.HTTP_NOT_FOUND) return MetadataResult.legacy();
            if (code != HttpURLConnection.HTTP_OK) return MetadataResult.failure("HTTP " + code, false);
            JSONObject json = new JSONObject(readBoundedText(connection.getInputStream(), 64 * 1024));
            JSONArray array = json.getJSONArray("feeds");
            ArrayList<FeedMetadata> result = new ArrayList<>();
            for (int i = 0; i < array.length(); i++) {
                JSONObject item = array.optJSONObject(i);
                if (item == null) continue;
                String id = item.optString("id", "");
                if (!isCanonicalFeed(id)) continue;
                result.add(new FeedMetadata(id, item.optBoolean("available", false),
                        item.optBoolean("private", false), nullableString(item, "epoch"),
                        nullableLong(item, "sequence"), nullableLong(item, "capture_age_ms"),
                        nullableLong(item, "received_at_ms"), nullableLong(item, "age_ms")));
            }
            return MetadataResult.success(result);
        } catch (IOException error) {
            return MetadataResult.failure(error.getMessage() == null ? "metadata network error" : error.getMessage(), true);
        } catch (Exception error) {
            return MetadataResult.failure(error.getMessage() == null ? "invalid feed metadata" : error.getMessage(), false);
        } finally {
            if (connection != null) connection.disconnect();
        }
    }

    private void requestNextFrame(long current) {
        if (!running || !resumed || current != generation || frameBusy) return;
        long now = android.os.SystemClock.uptimeMillis();
        FeedState target;
        boolean primaryRequest;
        FeedState primary = feed(selectedFeedId);
        if (canRequest(primary) && now >= nextPrimaryAt) {
            target = primary;
            primaryRequest = true;
            nextPrimaryAt = now + PRIMARY_POLL_MS;
        } else if (!fullscreen && now >= nextSecondaryAt) {
            target = nextSecondaryFeed();
            primaryRequest = false;
            int activeSecondaries = 0;
            for (FeedState candidate : feeds) {
                if (candidate != primary && canRequest(candidate)) activeSecondaries++;
            }
            nextSecondaryAt = now + SECONDARY_POLL_MS / Math.max(1, activeSecondaries);
        } else {
            long due = nextRequestAt(now);
            main.postDelayed(() -> requestNextFrame(current), Math.max(1L, due - now));
            return;
        }

        if (target == null) {
            main.postDelayed(() -> requestNextFrame(current), Math.max(1L, nextRequestAt(now) - now));
            return;
        }
        Config snapshot = config;
        frameBusy = true;
        boolean legacy = !v2Supported;
        String path = legacy ? "/v1/frame" : "/v2/frame/" + target.id;
        String role = legacy ? "secondary" : (primaryRequest ? "primary" : "secondary");
        String etag = target.etag;
        long sequence = target.sequence;
        String epoch = target.epoch;
        boolean doDiscovery = shouldDiscover();
        network.execute(() -> {
            FrameResult result = fetchFrame(snapshot, target, path, role, etag, sequence, epoch);
            Discovery.Result replacement = null;
            if (result.kind == FrameResult.TRANSPORT && doDiscovery) {
                try { replacement = Discovery.discoverLegacy(); }
                catch (IOException ignored) { }
            }
            final Discovery.Result found = replacement;
            main.post(() -> {
                if (current == generation) frameBusy = false;
                if (!running || !resumed || current != generation) {
                    if (result.bitmap != null) result.bitmap.recycle();
                    return;
                }
                applyFrameResult(target, result, current);
                if (result.kind == FrameResult.TRANSPORT && doDiscovery)
                    nextDiscoveryAt = System.currentTimeMillis() + DISCOVERY_RETRY_MS;
                if (found != null && (!found.host.equals(config.host) || found.port != config.port)) {
                    config = new Config(found.host, found.port);
                    hostInput.setText(found.host);
                    portInput.setText(Integer.toString(found.port));
                    saveSettings();
                    updateConnectionStatus("Reconnected · " + found.host);
                }
                long finished = android.os.SystemClock.uptimeMillis();
                long nextAt = nextRequestAt(finished);
                if (result.kind == FrameResult.TRANSPORT)
                    nextAt = Math.max(nextAt, finished + ERROR_BACKOFF_MS);
                main.postDelayed(() -> requestNextFrame(current),
                        Math.max(1L, nextAt - finished));
            });
        });
    }

    private FeedState nextSecondaryFeed() {
        for (int i = 0; i < FEED_IDS.length; i++) {
            FeedState candidate = feeds[secondaryCursor];
            secondaryCursor = (secondaryCursor + 1) % FEED_IDS.length;
            if (!candidate.id.equals(selectedFeedId) && canRequest(candidate)) return candidate;
        }
        return null;
    }

    private boolean canRequest(FeedState feed) {
        return !feed.privateFeed && (v2Supported || "ui".equals(feed.id));
    }

    private long nextRequestAt(long now) {
        boolean primaryAvailable = canRequest(feed(selectedFeedId));
        if (fullscreen) return primaryAvailable ? nextPrimaryAt : now + EMPTY_BACKOFF_MS;
        return primaryAvailable ? Math.min(nextPrimaryAt, nextSecondaryAt) : nextSecondaryAt;
    }

    private boolean shouldDiscover() {
        return config != null && !config.host.equals("127.0.0.1")
                && System.currentTimeMillis() >= nextDiscoveryAt;
    }

    private FrameResult fetchFrame(Config target, FeedState feed, String path, String role,
                                   String etag, long sequenceBefore, String epochBefore) {
        HttpURLConnection connection = null;
        try {
            connection = open(target, path);
            connection.setRequestProperty("Accept", "image/jpeg");
            connection.setRequestProperty("X-Feed-Role", role);
            if (etag != null && !etag.isEmpty()) connection.setRequestProperty("If-None-Match", etag);
            int code = connection.getResponseCode();
            if (code == HttpURLConnection.HTTP_NOT_MODIFIED)
                return FrameResult.unchanged(connection.getHeaderField("ETag"));
            if (code == HttpURLConnection.HTTP_NO_CONTENT) return FrameResult.empty("No fresh frame");
            if (code == HttpURLConnection.HTTP_NOT_FOUND && "driver".equals(feed.id))
                return FrameResult.privateFeed();
            if (code == HttpURLConnection.HTTP_NOT_FOUND) return FrameResult.error("Feed unavailable");
            if (code != HttpURLConnection.HTTP_OK) return FrameResult.error("HTTP " + code);
            String contentType = connection.getContentType();
            if (contentType == null || !contentType.toLowerCase(Locale.US).startsWith("image/jpeg"))
                return FrameResult.error("Expected image/jpeg");
            String headerFeed = connection.getHeaderField("X-Frame-Feed");
            if (headerFeed != null && !feed.id.equals(headerFeed))
                return FrameResult.error("Unexpected feed identifier");
            long sequence;
            try { sequence = Long.parseLong(connection.getHeaderField("X-Frame-Sequence")); }
            catch (Exception error) { return FrameResult.error("Missing frame sequence"); }
            if (sequence < 1) return FrameResult.error("Invalid frame sequence");
            String epoch = connection.getHeaderField("X-Frame-Epoch");
            if (epoch != null) epoch = epoch.trim();
            boolean newEpoch = epoch != null && !epoch.isEmpty() && !epoch.equals(epochBefore);
            if (!newEpoch && sequence < sequenceBefore) return FrameResult.error("Stale frame sequence");
            String responseEtag = connection.getHeaderField("ETag");
            if (!newEpoch && sequence == sequenceBefore && sequenceBefore > 0)
                return FrameResult.unchanged(responseEtag);

            Long reportedFrameAge = parseLongNullable(connection.getHeaderField("X-Frame-Age-Ms"));
            long age = reportedFrameAge == null ? 0L : reportedFrameAge;
            if (age < 0) age = 0;
            if (age >= STALE_AFTER_MS) return FrameResult.empty("Frame expired before display");
            long ageReadAt = android.os.SystemClock.uptimeMillis();
            int length = connection.getContentLength();
            if (length > MAX_JPEG_BYTES) return FrameResult.error("Frame exceeds 8 MiB");
            byte[] bytes = readBounded(connection.getInputStream(), MAX_JPEG_BYTES);
            BitmapFactory.Options bounds = new BitmapFactory.Options();
            bounds.inJustDecodeBounds = true;
            BitmapFactory.decodeByteArray(bytes, 0, bytes.length, bounds);
            if (bounds.outWidth <= 0 || bounds.outHeight <= 0
                    || (long) bounds.outWidth * bounds.outHeight > 40_000_000L)
                return FrameResult.error("Invalid JPEG dimensions");
            BitmapFactory.Options options = new BitmapFactory.Options();
            options.inSampleSize = sampleSize(bounds.outWidth, bounds.outHeight);
            Bitmap bitmap = BitmapFactory.decodeByteArray(bytes, 0, bytes.length, options);
            if (bitmap == null) return FrameResult.error("JPEG decode failed");
            age += android.os.SystemClock.uptimeMillis() - ageReadAt;
            if (age >= STALE_AFTER_MS) {
                bitmap.recycle();
                return FrameResult.empty("Frame expired before display");
            }
            return FrameResult.frame(bitmap, feed.id, sequence, bytes.length, epoch, responseEtag,
                    age, reportedFrameAge, bounds.outWidth, bounds.outHeight,
                    parseLongNullable(connection.getHeaderField("X-Capture-Age-Ms")),
                    parseLongNullable(connection.getHeaderField("X-Received-Time-Unix-Ms")),
                    parseLongNullable(connection.getHeaderField("X-Received-Age-Ms")));
        } catch (IOException error) {
            return FrameResult.transport(error.getMessage() == null ? "Network error" : error.getMessage());
        } catch (Exception error) {
            return FrameResult.error(error.getMessage() == null ? "Invalid frame" : error.getMessage());
        } finally {
            if (connection != null) connection.disconnect();
        }
    }

    private HttpURLConnection open(Config target, String path) throws IOException {
        HttpURLConnection connection = (HttpURLConnection) new URL(
                "http://" + target.host + ":" + target.port + path).openConnection(Proxy.NO_PROXY);
        connection.setRequestMethod("GET");
        connection.setConnectTimeout(2000);
        connection.setReadTimeout(2500);
        connection.setInstanceFollowRedirects(false);
        connection.setUseCaches(false);
        return connection;
    }

    private void applyFrameResult(FeedState feed, FrameResult result, long current) {
        if (result.kind == FrameResult.FRAME) {
            Bitmap old = feed.bitmap;
            feed.bitmap = result.bitmap;
            feed.sequence = result.sequence;
            feed.epoch = result.epoch;
            feed.etag = result.etag;
            feed.captureAgeMs = result.captureAgeMs;
            feed.receivedTimeMs = result.receivedTimeMs;
            feed.receivedAgeMs = result.receivedAgeMs;
            feed.serverAgeMs = result.reportedFrameAgeMs;
            feed.width = result.width;
            feed.height = result.height;
            feed.available = true;
            feed.privateFeed = false;
            feed.lastFreshAt = android.os.SystemClock.uptimeMillis() - result.ageMs;
            final String id = feed.id;
            final long seq = feed.sequence;
            final String frameEpoch = feed.epoch;
            main.postDelayed(() -> expireFeed(id, seq, frameEpoch, current),
                    Math.max(1L, STALE_AFTER_MS - result.ageMs));
            framesShown++;
            totalFrameBytes += result.bytes;
            feed.statusOverride = null;
            updateFeedViews(feed);
            if (feed.id.equals(selectedFeedId)) updatePrimaryFromFeed(feed);
            if (fullscreen && feed.id.equals(selectedFeedId)) updateFullscreenView();
            if (old != null && old != result.bitmap && !old.isRecycled()) old.recycle();
            updateConnectionStatus("Live · " + feed.label);
        } else if (result.kind == FrameResult.UNCHANGED) {
            duplicates++;
            if (result.etag != null) feed.etag = result.etag;
        } else if (result.kind == FrameResult.EMPTY) {
            gaps++;
        } else if (result.kind == FrameResult.PRIVATE) {
            feed.privateFeed = true;
            feed.available = false;
            clearFeed(feed, "Private feed · unavailable");
        } else if (result.kind == FrameResult.TRANSPORT) {
            networkErrors++;
            if (feed.bitmap == null) setFeedStatus(feed, "Reconnecting");
            updateConnectionStatus("Connection retrying");
        } else if (feed.bitmap == null) {
            networkErrors++;
            setFeedStatus(feed, result.message);
        }
        updateFeedViews(feed);
        if (feed.id.equals(selectedFeedId)) updatePrimaryFromFeed(feed);
        if (fullscreen && feed.id.equals(selectedFeedId)) updateFullscreenView();
        refreshDiagnostics();
    }

    private void expireFeed(String id, long sequence, String epoch, long current) {
        if (!running || !resumed || current != generation) return;
        FeedState feed = feed(id);
        if (feed.sequence == sequence && same(feed.epoch, epoch)
                && android.os.SystemClock.uptimeMillis() - feed.lastFreshAt >= STALE_AFTER_MS) {
            clearFeed(feed, "Frame expired · waiting for update");
            if (id.equals(selectedFeedId)) updatePrimaryFromFeed(feed);
            if (fullscreen && id.equals(selectedFeedId)) updateFullscreenView();
        }
    }

    private void applyMetadata(FeedMetadata metadata) {
        FeedState feed = feed(metadata.id);
        feed.metadataKnown = true;
        feed.available = metadata.available;
        feed.privateFeed = "driver".equals(feed.id) || metadata.privateFeed;
        feed.metadataEpoch = metadata.epoch;
        feed.metadataSequence = metadata.sequence;
        feed.metadataCaptureAgeMs = metadata.captureAgeMs;
        feed.metadataReceivedAtMs = metadata.receivedAtMs;
        feed.metadataAgeMs = metadata.ageMs;
        if (feed.privateFeed) clearFeed(feed, "Private feed · unavailable");
        else if (!feed.available && feed.bitmap == null) setFeedStatus(feed, "Waiting for frame");
        else updateFeedViews(feed);
        if (feed.id.equals(selectedFeedId)) updatePrimaryFromFeed(feed);
        if (fullscreen && feed.id.equals(selectedFeedId)) updateFullscreenView();
    }

    private void applyLegacyFallback() {
        for (FeedState feed : feeds) {
            if (!"ui".equals(feed.id)) {
                feed.available = false;
                feed.metadataKnown = true;
                setFeedStatus(feed, "Requires preview.3 sender");
            }
        }
        updateConnectionStatus("Legacy Comma UI feed");
    }

    private void updateFeedViews(FeedState feed) {
        feed.tileLabel.setText(feed.label);
        feed.tileStatus.setText(feed.statusText());
        if (feed.bitmap == null || feed.privateFeed) {
            feed.tileImage.setImageDrawable(null);
            feed.tileImage.setVisibility(View.GONE);
            feed.tilePlaceholder.setText(feed.privateFeed ? "Private · unavailable"
                    : (feed.statusOverride == null ? "Waiting for frame…" : feed.statusOverride));
            feed.tilePlaceholder.setVisibility(View.VISIBLE);
        } else {
            feed.tileImage.setImageBitmap(feed.bitmap);
            feed.tileImage.setVisibility(View.VISIBLE);
            feed.tilePlaceholder.setVisibility(View.GONE);
        }
    }

    private void updatePrimaryFromFeed(FeedState feed) {
        primaryName.setText(feed.label);
        primaryStatus.setText(feed.statusText());
        if (feed.bitmap == null || feed.privateFeed) {
            primaryImage.setImageDrawable(null);
            primaryImage.setVisibility(View.GONE);
            primaryPlaceholder.setText(feed.privateFeed ? "Private feed · unavailable"
                    : "Waiting for " + feed.label + "…");
            primaryPlaceholder.setVisibility(View.VISIBLE);
        } else {
            primaryImage.setImageBitmap(feed.bitmap);
            primaryImage.setVisibility(View.VISIBLE);
            primaryPlaceholder.setVisibility(View.GONE);
        }
    }

    private void selectFeed(String id) {
        if (!isCanonicalFeed(id)) return;
        selectedFeedId = id;
        nextPrimaryAt = 0;
        renderSecondaryStrip();
        updatePrimaryFromFeed(feed(id));
        if (fullscreen) updateFullscreenView();
        if (running && resumed) main.post(() -> requestNextFrame(generation));
    }

    private void clearFeed(FeedState feed, String message) {
        Bitmap old = feed.bitmap;
        feed.bitmap = null;
        feed.available = false;
        feed.etag = null;
        feed.statusOverride = message;
        if (old != null && !old.isRecycled()) old.recycle();
        updateFeedViews(feed);
        if (feed.id.equals(selectedFeedId)) updatePrimaryFromFeed(feed);
        if (fullscreen && feed.id.equals(selectedFeedId)) updateFullscreenView();
    }

    private void setFeedStatus(FeedState feed, String message) {
        feed.statusOverride = message;
        updateFeedViews(feed);
        if (feed.id.equals(selectedFeedId)) updatePrimaryFromFeed(feed);
        if (fullscreen && feed.id.equals(selectedFeedId)) updateFullscreenView();
    }

    private void updateConnectionStatus(String status) {
        connectionStatus = status;
        refreshDiagnostics();
    }

    private void refreshDiagnostics() {
        if (diagnosticsPanel == null || diagnosticsPanel.getVisibility() != View.VISIBLE) return;
        long now = android.os.SystemClock.uptimeMillis();
        if (now < nextDiagnosticsAt) return;
        nextDiagnosticsAt = now + 500L;
        if (h264Decoders == null) h264Decoders = h264DecoderInventory();
        StringBuilder out = new StringBuilder();
        out.append("Connection: ").append(connectionStatus).append('\n');
        out.append("Primary selection: ").append(feed(selectedFeedId).label).append('\n');
        out.append("Canonical order: ui, wide, narrow, driver\n");
        out.append("Remote control: disabled (selection only)\n\n");
        for (FeedState feed : feeds) {
            out.append(feed.label).append(" [").append(feed.id).append("]\n")
                    .append("  availability: ").append(feed.metadataKnown ? String.valueOf(feed.available) : "unknown").append('\n')
                    .append("  private: ").append(feed.metadataKnown ? String.valueOf(feed.privateFeed) : "unknown").append('\n')
                    .append("  epoch: ").append(value(feed.metadataEpoch != null ? feed.metadataEpoch : feed.epoch)).append('\n')
                    .append("  sequence: ").append(feed.metadataSequence != null ? feed.metadataSequence : optional(feed.sequence)).append('\n')
                    .append("  capture age ms: ").append(value(feed.captureAgeMs != null ? feed.captureAgeMs : feed.metadataCaptureAgeMs)).append('\n')
                    .append("  received unix ms: ").append(value(feed.receivedTimeMs != null ? feed.receivedTimeMs : feed.metadataReceivedAtMs)).append('\n')
                    .append("  metadata freshness age ms: ").append(value(feed.metadataAgeMs)).append('\n')
                    .append("  received age ms: ").append(value(feed.receivedAgeMs)).append('\n')
                    .append("  frame age ms: ").append(value(feed.serverAgeMs)).append('\n');
        }
        out.append("\nFrames shown: ").append(framesShown)
                .append(" · bytes: ").append(totalFrameBytes)
                .append(" · unchanged: ").append(duplicates)
                .append(" · empty: ").append(gaps)
                .append(" · network errors: ").append(networkErrors).append('\n');
        out.append("\nH.264 decoders (hardware status not assumed):\n").append(h264Decoders);
        diagnosticsText.setText(out.toString());
    }

    private String h264DecoderInventory() {
        StringBuilder names = new StringBuilder();
        try {
            int count = MediaCodecList.getCodecCount();
            for (int i = 0; i < count; i++) {
                MediaCodecInfo info = MediaCodecList.getCodecInfoAt(i);
                if (info.isEncoder()) continue;
                for (String type : info.getSupportedTypes()) {
                    if ("video/avc".equalsIgnoreCase(type)) {
                        if (names.length() > 0) names.append('\n');
                        names.append(info.getName()).append(" · acceleration unspecified");
                        break;
                    }
                }
            }
        } catch (RuntimeException unavailable) {
            return "Codec inventory unavailable";
        }
        return names.length() == 0 ? "No H.264 decoder listed" : names.toString();
    }

    private void showConnectionError(String message) {
        updateConnectionStatus(message);
        showPanel(settingsPanel);
    }

    private void stopConnection() {
        running = false;
        discovering = false;
        metadataBusy = false;
        frameBusy = false;
        generation++;
        main.removeCallbacksAndMessages(null);
        for (FeedState feed : feeds) clearFeed(feed, "Paused");
    }

    private boolean same(String a, String b) {
        return a == null ? b == null : a.equals(b);
    }

    private static Long nullableLong(JSONObject json, String key) {
        if (json == null || json.isNull(key)) return null;
        Object value = json.opt(key);
        return value instanceof Number ? ((Number) value).longValue() : null;
    }

    private static String nullableString(JSONObject json, String key) {
        if (json == null || json.isNull(key)) return null;
        String value = json.optString(key, null);
        return value == null || "null".equals(value) ? null : value;
    }

    private static long parseLong(String value, long fallback) {
        if (value == null) return fallback;
        try { return Long.parseLong(value); }
        catch (NumberFormatException error) { return fallback; }
    }

    private static Long parseLongNullable(String value) {
        if (value == null) return null;
        try { return Long.valueOf(value); }
        catch (NumberFormatException error) { return null; }
    }

    private static String value(Object object) {
        return object == null ? "unavailable" : String.valueOf(object);
    }

    private static String optional(long number) {
        return number <= 0 ? "unavailable" : String.valueOf(number);
    }

    private FeedState feed(String id) {
        for (FeedState feed : feeds) if (feed.id.equals(id)) return feed;
        return feeds[0];
    }

    private static boolean isCanonicalFeed(String id) {
        for (String canonical : FEED_IDS) if (canonical.equals(id)) return true;
        return false;
    }

    static int sampleSize(int width, int height) {
        int sample = 1;
        while ((long) (width / sample) * (height / sample) > MAX_DECODE_PIXELS) sample *= 2;
        return sample;
    }

    private static String readBoundedText(InputStream stream, int limit) throws IOException {
        byte[] bytes = readBounded(stream, limit);
        return new String(bytes, "UTF-8");
    }

    private static byte[] readBounded(InputStream input, int limit) throws IOException {
        try (InputStream in = input; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[8192];
            int total = 0;
            int count;
            while ((count = in.read(buffer)) != -1) {
                total += count;
                if (total > limit) throw new IOException("Body exceeds configured limit");
                out.write(buffer, 0, count);
            }
            return out.toByteArray();
        }
    }

    private static final class Config {
        final String host;
        final int port;
        Config(String host, int port) { this.host = host; this.port = port; }
    }

    private static final class FeedState {
        final String id;
        final String label;
        FrameLayout tile;
        ImageView tileImage;
        TextView tilePlaceholder;
        TextView tileLabel;
        TextView tileStatus;
        Bitmap bitmap;
        long sequence;
        String epoch;
        String etag;
        long lastFreshAt;
        Long captureAgeMs;
        Long receivedTimeMs;
        Long receivedAgeMs;
        Long serverAgeMs;
        int width;
        int height;
        boolean metadataKnown;
        boolean available;
        boolean privateFeed;
        String metadataEpoch;
        Long metadataSequence;
        Long metadataCaptureAgeMs;
        Long metadataReceivedAtMs;
        Long metadataAgeMs;
        String statusOverride;

        FeedState(String id, String label) {
            this.id = id;
            this.label = label;
            privateFeed = "driver".equals(id);
        }

        String statusText() {
            if (privateFeed) return "Private · unavailable";
            if (statusOverride != null) return statusOverride;
            if (bitmap != null) return "Live";
            return metadataKnown && !available ? "Unavailable" : "Waiting";
        }

        void resetConnection() {
            if (bitmap != null && !bitmap.isRecycled()) bitmap.recycle();
            bitmap = null;
            sequence = 0; epoch = null; etag = null; lastFreshAt = 0;
            captureAgeMs = null; receivedTimeMs = null; receivedAgeMs = null; serverAgeMs = null;
            width = height = 0; metadataKnown = false; available = false;
            privateFeed = "driver".equals(id);
            metadataEpoch = null; metadataSequence = null; metadataCaptureAgeMs = null;
            metadataReceivedAtMs = null; metadataAgeMs = null; statusOverride = null;
            if (tileImage != null) {
                tileImage.setImageDrawable(null);
                tileImage.setVisibility(View.GONE);
                tilePlaceholder.setText("Waiting for frame…");
                tilePlaceholder.setVisibility(View.VISIBLE);
                tileStatus.setText("Waiting");
            }
        }
    }

    private static final class FeedMetadata {
        final String id; final boolean available; final boolean privateFeed;
        final String epoch; final Long sequence; final Long captureAgeMs;
        final Long receivedAtMs; final Long ageMs;
        FeedMetadata(String id, boolean available, boolean privateFeed, String epoch,
                     Long sequence, Long captureAgeMs, Long receivedAtMs, Long ageMs) {
            this.id = id; this.available = available; this.privateFeed = privateFeed;
            this.epoch = epoch; this.sequence = sequence; this.captureAgeMs = captureAgeMs;
            this.receivedAtMs = receivedAtMs; this.ageMs = ageMs;
        }
    }

    private static final class MetadataResult {
        final ArrayList<FeedMetadata> feeds;
        final boolean legacyServer; final boolean transportFailure;
        final String message;
        private MetadataResult(ArrayList<FeedMetadata> feeds, boolean legacyServer,
                               boolean transportFailure, String message) {
            this.feeds = feeds; this.legacyServer = legacyServer;
            this.transportFailure = transportFailure; this.message = message;
        }
        static MetadataResult success(ArrayList<FeedMetadata> feeds) {
            return new MetadataResult(feeds, false, false, null);
        }
        static MetadataResult legacy() { return new MetadataResult(null, true, false, null); }
        static MetadataResult failure(String message, boolean transport) {
            return new MetadataResult(null, false, transport, message);
        }
    }

    private static final class FrameResult {
        static final int FRAME = 1, UNCHANGED = 2, EMPTY = 3, PRIVATE = 4, ERROR = 5, TRANSPORT = 6;
        final int kind; final Bitmap bitmap; final long sequence; final int bytes;
        final String feedId; final String epoch; final String etag; final long ageMs;
        final Long reportedFrameAgeMs;
        final int width; final int height; final Long captureAgeMs;
        final Long receivedTimeMs; final Long receivedAgeMs; final String message;
        private FrameResult(int kind, Bitmap bitmap, long sequence, int bytes, String feedId,
                            String epoch, String etag, long ageMs, Long reportedFrameAgeMs, int width, int height,
                            Long captureAgeMs, Long receivedTimeMs, Long receivedAgeMs, String message) {
            this.kind = kind; this.bitmap = bitmap; this.sequence = sequence; this.bytes = bytes;
            this.feedId = feedId; this.epoch = epoch; this.etag = etag; this.ageMs = ageMs;
            this.reportedFrameAgeMs = reportedFrameAgeMs;
            this.width = width; this.height = height; this.captureAgeMs = captureAgeMs;
            this.receivedTimeMs = receivedTimeMs; this.receivedAgeMs = receivedAgeMs; this.message = message;
        }
        static FrameResult frame(Bitmap bitmap, String feedId, long sequence, int bytes, String epoch,
                                 String etag, long ageMs, Long reportedFrameAgeMs, int width, int height, Long captureAgeMs,
                                 Long receivedTimeMs, Long receivedAgeMs) {
            return new FrameResult(FRAME, bitmap, sequence, bytes, feedId, epoch, etag, ageMs, reportedFrameAgeMs,
                    width, height, captureAgeMs, receivedTimeMs, receivedAgeMs, null);
        }
        static FrameResult unchanged(String etag) { return new FrameResult(UNCHANGED, null, 0, 0, null, null, etag, 0, null, 0, 0, null, null, null, null); }
        static FrameResult empty(String message) { return new FrameResult(EMPTY, null, 0, 0, null, null, null, 0, null, 0, 0, null, null, null, message); }
        static FrameResult privateFeed() { return new FrameResult(PRIVATE, null, 0, 0, null, null, null, 0, null, 0, 0, null, null, null, "Private feed"); }
        static FrameResult error(String message) { return new FrameResult(ERROR, null, 0, 0, null, null, null, 0, null, 0, 0, null, null, null, message); }
        static FrameResult transport(String message) { return new FrameResult(TRANSPORT, null, 0, 0, null, null, null, 0, null, 0, 0, null, null, null, message); }
    }
}
