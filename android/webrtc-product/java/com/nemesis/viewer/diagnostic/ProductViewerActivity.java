package com.nemesis.viewer.diagnostic;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.SurfaceTexture;
import android.graphics.drawable.ColorDrawable;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.text.InputType;
import android.view.Gravity;
import android.view.TextureView;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import com.nemesis.viewer.Discovery;
import com.nemesis.viewer.ViewerSession;
import java.io.IOException;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.WeakHashMap;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.ScheduledThreadPoolExecutor;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;

public class ProductViewerActivity extends Activity implements TextureView.SurfaceTextureListener {
    private final ScheduledThreadPoolExecutor timer = new ScheduledThreadPoolExecutor(1);
    private final ExecutorService discoveryWorker = new ThreadPoolExecutor(1, 1, 0L,
            TimeUnit.MILLISECONDS, new ArrayBlockingQueue<Runnable>(1), runnable -> {
                Thread thread = new Thread(runnable, "comma-lan-discovery");
                thread.setDaemon(true);
                return thread;
            }, new ThreadPoolExecutor.AbortPolicy());
    private final DiscoveryLifecycle discoveryLifecycle = new DiscoveryLifecycle();
    private AlertDialog enrollmentDialog;
    private AlertDialog discoveryRouteDialog;
    private final WeakHashMap<SurfaceTexture, Boolean> ownedTextures = new WeakHashMap<>();
    private final Map<String, TextView> tileStatus = new HashMap<>();
    private final Map<String, View> feedTiles = new HashMap<>();
    private final Map<String, Thumbnail> thumbnails = new HashMap<>();
    private final ThumbnailPlan.Startup thumbnailStartup = new ThumbnailPlan.Startup();
    private static final ThumbnailPlan.Leases DECODER_LEASES = new ThumbnailPlan.Leases();
    private final Handler main = new Handler(Looper.getMainLooper());
    private final Runnable retryLease = this::reconcile;
    private boolean liveThumbnails;
    private Button multiviewButton;
    private boolean destroyed;
    private FrameLayout video;
    private TextureView textureView;
    private View cover;
    private String primaryState = "connecting";
    private TextView status;
    private SurfaceTexture texture;
    private SurfaceDecoder.Target target;
    private ViewerSession session;
    private ProductConnection config;
    private String selected = "ui";
    private boolean resumed;
    private int frameWidth;
    private int frameHeight;

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        // Paint only this Activity window, including the gap before content
        // layout. The system bars and higher-priority OEM windows stay owned
        // by Android/the vehicle.
        getWindow().setBackgroundDrawable(new ColorDrawable(Color.BLACK));
        LinearLayout screen = new LinearLayout(this) {
            @Override protected void onWindowVisibilityChanged(int visibility) {
                super.onWindowVisibilityChanged(visibility);
                reconcile();
            }
        };
        screen.setOrientation(LinearLayout.HORIZONTAL);
        screen.setBackgroundColor(Color.BLACK);
        ScrollView rail = new ScrollView(this);
        rail.setFillViewport(true);
        rail.setBackgroundColor(Color.rgb(24, 29, 36));
        LinearLayout controls = new LinearLayout(this);
        controls.setOrientation(LinearLayout.VERTICAL);
        controls.setPadding(dp(4), dp(4), dp(4), dp(4));
        rail.addView(controls);
        screen.addView(rail, new LinearLayout.LayoutParams(dp(128), -1));
        button(controls, "Back", this::finish);
        button(controls, "Connection", this::showSettings);
        addFeedTile(controls, "ui");
        addFeedTile(controls, "wide");
        addFeedTile(controls, "narrow");
        Button driver = button(controls, "Driver unavailable", () -> { });
        driver.setEnabled(false);
        status = new TextView(this);
        status.setPadding(dp(8), dp(8), dp(8), dp(8));
        status.setText("Enroll sender");
        controls.addView(status);
        multiviewButton = button(controls, "Try multiview", () -> setLiveThumbnails(!liveThumbnails));
        refreshFeedTiles();
        video = new FrameLayout(this);
        video.setBackgroundColor(Color.BLACK);
        video.addOnLayoutChangeListener((view, left, top, right, bottom,
                                        oldLeft, oldTop, oldRight, oldBottom) -> fitVideo());
        screen.addView(video, new LinearLayout.LayoutParams(0, -1, 1));
        setContentView(screen);
    }

    private Button button(LinearLayout controls, String label, Runnable action) {
        Button button = new Button(this);
        button.setText(label);
        button.setMinHeight(dp(48));
        button.setOnClickListener(view -> action.run());
        controls.addView(button, new LinearLayout.LayoutParams(-1, -2));
        return button;
    }

    private void addFeedTile(LinearLayout controls, String feed) {
        LinearLayout tile = new LinearLayout(this);
        tile.setOrientation(LinearLayout.VERTICAL);
        tile.setPadding(dp(5), dp(4), dp(5), dp(4));
        tile.setBackgroundColor(Color.rgb(36, 45, 55));
        TextView title = new TextView(this);
        title.setText(FeedSelectorModel.title(feed));
        title.setTextColor(Color.rgb(228, 234, 240));
        title.setTextSize(13);
        tile.addView(title);
        TextView preview = new TextView(this);
        preview.setGravity(Gravity.CENTER);
        preview.setTextColor(Color.rgb(163, 175, 190));
        preview.setTextSize(10);
        preview.setMinHeight(dp(38));
        preview.setBackgroundColor(Color.rgb(9, 11, 14));
        tile.addView(preview, new LinearLayout.LayoutParams(-1, -2));
        tileStatus.put(feed, preview);
        feedTiles.put(feed, tile);
        tile.setClickable(true);
        tile.setFocusable(true);
        tile.setOnClickListener(view -> select(feed));
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(-1, -2);
        params.setMargins(dp(2), dp(3), dp(2), dp(3));
        controls.addView(tile, params);
    }

    private void refreshFeedTiles() {
        for (Map.Entry<String, TextView> item : tileStatus.entrySet()) {
            String feed = item.getKey();
            String state = FeedSelectorModel.previewStatus(feed, selected);
            item.getValue().setText(state);
            feedTiles.get(feed).setContentDescription(FeedSelectorModel.title(feed) + ", " + state);
            feedTiles.get(feed).setBackgroundColor(feed.equals(selected)
                    ? Color.rgb(44, 70, 62) : Color.rgb(36, 45, 55));
        }
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    @Override protected void onResume() {
        super.onResume();
        resumed = true;
        reconcile();
    }

    @Override protected void onPause() {
        resumed = false;
        dismissEnrollment();
        detachVideo();
        super.onPause();
    }

    @Override public void onWindowFocusChanged(boolean focused) {
        super.onWindowFocusChanged(focused);
        reconcile();
    }

    @Override protected void onDestroy() {
        destroyed = true;
        detachVideo();
        config = null;
        timer.shutdownNow();
        dismissEnrollment();
        discoveryLifecycle.close();
        discoveryWorker.shutdownNow();
        super.onDestroy();
    }

    // Per Activity opt-in until simultaneous decoding is qualified on Gen5W.
    private void setLiveThumbnails(boolean enabled) {
        if (Looper.myLooper() != Looper.getMainLooper()) throw new IllegalStateException("UI thread required");
        if (liveThumbnails == enabled) return;
        liveThumbnails = enabled;
        multiviewButton.setText(enabled ? "Single view" : "Try multiview");
        if (!enabled) {
            detachThumbnails();
        } else if (target != null) {
            thumbnailStartup.primaryStarted(SystemClock.uptimeMillis());
            if ("receiving".equals(primaryState)) thumbnailStartup.primaryReady();
            else if ("trust_failed".equals(primaryState) ||
                    "authentication_failed".equals(primaryState)) thumbnailStartup.primaryRejected();
        }
        // The primary video and its authenticated transport do not change when
        // the user toggles preview panes.
        reconcile();
    }

    private boolean videoVisible() {
        return !destroyed && resumed && hasWindowFocus() && config != null
                && video.getWindowVisibility() == View.VISIBLE && video.isShown();
    }

    private void reconcile() {
        main.removeCallbacks(retryLease);
        if (video == null) return;
        if (!videoVisible()) {
            detachVideo();
            return;
        }
        if (textureView == null) {
            textureView = new TextureView(this);
            textureView.setSurfaceTextureListener(this);
            cover = new View(this);
            cover.setBackgroundColor(Color.BLACK);
            video.addView(textureView, new FrameLayout.LayoutParams(-1, -1, Gravity.CENTER));
            video.addView(cover, new FrameLayout.LayoutParams(-1, -1));
        }
        if (textureView.isAvailable()) startPrimary(textureView.getSurfaceTexture());
        if (target == null || !liveThumbnails || !thumbnailStartup.admitsThumbnails()) return;
        for (String feed : ThumbnailPlan.subscriptions(selected, true, true)) {
            if (feed.equals(selected) || thumbnails.containsKey(feed)) continue;
            long now = SystemClock.uptimeMillis();
            long delay = thumbnailStartup.delay(now);
            if (delay > 0) {
                scheduleReconcile(delay);
                break;
            }
            if (!DECODER_LEASES.acquire(feed, true)) {
                waitForLease();
                continue;
            }
            thumbnailStartup.thumbnailMounted(now);
            Thumbnail thumbnail = new Thumbnail(feed, config);
            thumbnails.put(feed, thumbnail);
            thumbnail.mount();
        }
    }

    private void waitForLease() {
        // Another Activity can still be shutting down its codec.
        scheduleReconcile(250);
    }

    private void scheduleReconcile(long delay) {
        main.removeCallbacks(retryLease);
        main.postDelayed(retryLease, delay);
    }

    private void releaseLease(String feed) {
        // Release can arrive on the decoder worker or during a GL detach.
        main.post(() -> {
            DECODER_LEASES.release(feed);
            if (!destroyed) reconcile();
        });
    }

    private void detachVideo() {
        main.removeCallbacks(retryLease);
        detachThumbnails();
        detachPrimary();
    }

    private void detachThumbnails() {
        for (Thumbnail thumb : thumbnails.values()) thumb.detach();
        thumbnails.clear();
        refreshFeedTiles();
    }

    private void detachPrimary() {
        if (textureView == null) return;
        if (cover != null) cover.setVisibility(View.VISIBLE);
        // Removing the view detaches its GL consumer before Target can release.
        video.removeAllViews();
        stopAttempt();
        textureView = null;
        cover = null;
    }

    private void stopAttempt() {
        ViewerSession old = session;
        session = null;
        primaryState = "connecting";
        if (cover != null) cover.setVisibility(View.VISIBLE);
        if (target != null) target.detach();
        target = null;
        texture = null;
        if (old != null) old.close();
    }

    private void select(String feed) {
        if (!FeedSelectorModel.supports(feed)) return;
        if (feed.equals(selected)) return;
        Thumbnail promoted = thumbnails.remove(feed);
        if (promoted != null) promoted.detach();
        selected = feed;
        refreshFeedTiles();
        detachPrimary();
        reconcile();
    }

    @Override public void onSurfaceTextureAvailable(SurfaceTexture available, int width, int height) {
        if (videoVisible() && textureView != null && textureView.getSurfaceTexture() == available) reconcile();
    }

    private void startPrimary(SurfaceTexture available) {
        if (target != null || available == null) return;
        if (!DECODER_LEASES.acquire(selected, liveThumbnails)) {
            waitForLease();
            return;
        }
        String feedId = selected;
        texture = available;
        ownedTextures.put(available, Boolean.TRUE);
        frameWidth = frameHeight = 0;
        target = new SurfaceDecoder.Target(available, () -> releaseLease(feedId), (w, h) -> runOnUiThread(() -> {
            if (texture != available) return;
            frameWidth = w;
            frameHeight = h;
            fitVideo();
        }));
        SurfaceDecoder.Target current = target;
        ProductConnection enrolled = config;
        if (liveThumbnails) thumbnailStartup.primaryStarted(SystemClock.uptimeMillis());
        session = new ViewerSession(timer, feed -> DiagnosticPeer.routed(
                enrolled.endpoint, enrolled.bearer, enrolled.trust, feed, current::open), new ViewerSession.Listener() {
            @Override public void onFrame(String feed, byte[] marker) { }
            @Override public void onState(String state, String feed) {
                runOnUiThread(() -> {
                    if (target != current) return;
                    primaryState = state;
                    cover.setVisibility("receiving".equals(state) ? View.INVISIBLE : View.VISIBLE);
                    switch (state) {
                        case "receiving":
                            status.setText("Connected");
                            if (liveThumbnails) {
                                thumbnailStartup.primaryReady();
                                reconcile();
                            }
                            break;
                        case "trust_failed":
                        case "authentication_failed":
                            status.setText("trust_failed".equals(state) ? "Certificate rejected" : "Credential rejected");
                            if (liveThumbnails) {
                                thumbnailStartup.primaryRejected();
                                reconcile();
                            }
                            break;
                        case "reconnecting":
                        case "stale": status.setText("Reconnecting"); break;
                        default: status.setText("Connecting");
                    }
                });
            }
        });
        session.switchFeed(selected);
    }

    private final class Thumbnail implements TextureView.SurfaceTextureListener {
        private final String feed;
        private final ProductConnection enrolled;
        private final FrameLayout frame = new FrameLayout(ProductViewerActivity.this);
        private final TextureView view = new TextureView(ProductViewerActivity.this);
        private final TextView shade = new TextView(ProductViewerActivity.this);
        private SurfaceDecoder.Target output;
        private ViewerSession playback;
        private boolean retired;
        private boolean targetOwnsLease;
        private int width;
        private int height;

        Thumbnail(String feed, ProductConnection enrolled) {
            this.feed = feed;
            this.enrolled = enrolled;
        }

        void mount() {
            view.setSurfaceTextureListener(this);
            shade.setGravity(Gravity.CENTER);
            shade.setTextColor(Color.LTGRAY);
            shade.setTextSize(10);
            shade.setBackgroundColor(Color.BLACK);
            shade.setText("Connecting");
            frame.setBackgroundColor(Color.BLACK);
            frame.addView(view, new FrameLayout.LayoutParams(-1, -1, Gravity.CENTER));
            frame.addView(shade, new FrameLayout.LayoutParams(-1, -1));
            frame.addOnLayoutChangeListener((v, l, t, r, b, ol, ot, or, ob) -> fit());
            frame.setOnClickListener(v -> select(feed));
            frame.setContentDescription(FeedSelectorModel.title(feed) + " preview");
            LinearLayout tile = (LinearLayout) feedTiles.get(feed);
            tileStatus.get(feed).setVisibility(View.GONE);
            tile.addView(frame, new LinearLayout.LayoutParams(-1, dp(64)));
        }

        void detach() {
            retired = true;
            shade.setVisibility(View.VISIBLE);
            // Close media before dropping the last Surface reference, but let GL
            // detach before Target releases the retained SurfaceTexture.
            if (playback != null) playback.close();
            ((LinearLayout) feedTiles.get(feed)).removeView(frame);
            tileStatus.get(feed).setVisibility(View.VISIBLE);
            if (!targetOwnsLease) releaseLease(feed);
        }

        @Override public void onSurfaceTextureAvailable(SurfaceTexture available, int w, int h) {
            if (retired || targetOwnsLease) return;
            output = new SurfaceDecoder.Target(available, () -> releaseLease(feed), (sw, sh) ->
                    main.post(() -> {
                        if (retired || output == null) return;
                        width = sw;
                        height = sh;
                        fit();
                    }));
            targetOwnsLease = true;
            SurfaceDecoder.Target current = output;
            playback = new ViewerSession(timer, id -> DiagnosticPeer.routed(enrolled.endpoint,
                    enrolled.bearer, enrolled.trust, id, "secondary", current::open), new ViewerSession.Listener() {
                @Override public void onFrame(String id, byte[] marker) { }
                @Override public void onState(String state, String id) {
                    main.post(() -> {
                        if (retired || output != current) return;
                        boolean live = "receiving".equals(state);
                        shade.setVisibility(live ? View.INVISIBLE : View.VISIBLE);
                        shade.setText("connecting".equals(state) ? "Connecting" : "Preview unavailable");
                    });
                }
            });
            playback.switchFeed(feed);
        }

        @Override public boolean onSurfaceTextureDestroyed(SurfaceTexture available) {
            if (output == null) return true;
            SurfaceDecoder.Target previous = output;
            output = null;
            shade.setVisibility(View.VISIBLE);
            if (playback != null) playback.close();
            previous.detach();
            if (!retired) {
                // Surface loss without a parent detach requires a fresh tile.
                main.post(() -> {
                    if (thumbnails.get(feed) != this) return;
                    thumbnails.remove(feed);
                    detach();
                    reconcile();
                });
            }
            return false;
        }

        @Override public void onSurfaceTextureSizeChanged(SurfaceTexture available, int w, int h) { fit(); }
        @Override public void onSurfaceTextureUpdated(SurfaceTexture available) { }

        private void fit() {
            int[] size = ProductConnection.fit(frame.getWidth(), frame.getHeight(), width, height);
            FrameLayout.LayoutParams params = (FrameLayout.LayoutParams) view.getLayoutParams();
            if (size[0] > 0 && size[1] > 0 && (params.width != size[0] || params.height != size[1])) {
                view.setLayoutParams(new FrameLayout.LayoutParams(size[0], size[1], Gravity.CENTER));
            }
        }
    }

    private void fitVideo() {
        if (textureView == null) return;
        int[] size = ProductConnection.fit(video.getWidth(), video.getHeight(), frameWidth, frameHeight);
        FrameLayout.LayoutParams params = (FrameLayout.LayoutParams) textureView.getLayoutParams();
        if (size[0] > 0 && size[1] > 0 && (params.width != size[0] || params.height != size[1])) {
            textureView.setLayoutParams(new FrameLayout.LayoutParams(size[0], size[1], Gravity.CENTER));
        }
    }

    @Override public boolean onSurfaceTextureDestroyed(SurfaceTexture destroyed) {
        if (ownedTextures.remove(destroyed) == null) return true;
        if (texture == destroyed) stopAttempt();
        return false;
    }

    @Override public void onSurfaceTextureSizeChanged(SurfaceTexture current, int width, int height) { }
    @Override public void onSurfaceTextureUpdated(SurfaceTexture current) { }

    private void showSettings() {
        if (enrollmentDialog != null) return;
        SharedPreferences stored = getSharedPreferences("viewer_settings", MODE_PRIVATE);
        LinearLayout fields = new LinearLayout(this);
        fields.setOrientation(LinearLayout.VERTICAL);
        fields.setPadding(dp(16), 0, dp(16), 0);
        ScrollView scroll = new ScrollView(this);
        scroll.addView(fields);
        EditText host = field(fields, "Sender IPv4", InputType.TYPE_CLASS_PHONE);
        host.setText(stored.getString("host", ""));
        EditText port = field(fields, "HTTPS port", InputType.TYPE_CLASS_NUMBER);
        port.setText(stored.getString("port", "8769"));
        EditText bearer = field(fields, "LAN sender credential",
                InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        EditText certificate = field(fields, "Sender certificate (PEM)",
                InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
        TextView discoveryStatus = new TextView(this);
        discoveryStatus.setText("Discovery only suggests a private address; it does not enroll or authenticate.");
        fields.addView(discoveryStatus, new LinearLayout.LayoutParams(-1, -2));
        Button discover = new Button(this);
        discover.setText("Discover on local network");
        fields.addView(discover, new LinearLayout.LayoutParams(-1, -2));
        Button useSuggestion = new Button(this);
        useSuggestion.setText("Use suggested address");
        useSuggestion.setVisibility(View.GONE);
        fields.addView(useSuggestion, new LinearLayout.LayoutParams(-1, -2));
        AlertDialog dialog = new AlertDialog.Builder(this).setTitle("Enroll sender")
                .setView(scroll).setNegativeButton("Cancel", null).setPositiveButton("Connect", null).create();
        enrollmentDialog = dialog;
        dialog.getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        dialog.setOnDismissListener(ignored -> {
            if (enrollmentDialog == dialog) dismissEnrollment();
        });
        dialog.show();
        discover.setOnClickListener(view -> {
            useSuggestion.setVisibility(View.GONE);
            runDiscovery(dialog, discover, discoveryStatus, "Listing eligible local IPv4 routes…",
                    attempt -> Discovery.eligibleRoutes(), routes -> {
                        if (routes.isEmpty()) {
                            discoveryStatus.setText("No eligible private route. Enter the sender address manually.");
                            return;
                        }
                        discoveryStatus.setText("Choose one local route to search.");
                        chooseDiscoveryRoute(routes, discoveryStatus, route -> {
                            runDiscovery(dialog, discover, discoveryStatus, "Looking for a sender on " + route + "…",
                                    attempt -> Discovery.discover(route, attempt.cancellation), found -> {
                                        if (found == null) {
                                            discoveryStatus.setText("No HTTPS sender replied on this route. Enter the address manually.");
                                            return;
                                        }
                                        discoveryStatus.setText("Suggested HTTPS address: " + found.host + ":" + found.port);
                                        useSuggestion.setOnClickListener(apply -> {
                                            host.setText(found.host);
                                            port.setText(Integer.toString(found.port));
                                            useSuggestion.setVisibility(View.GONE);
                                            discoveryStatus.setText("Verify the sender certificate and credential before connecting.");
                                        });
                                        useSuggestion.setVisibility(View.VISIBLE);
                                    });
                        });
                    });
        });
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(view -> {
            String address = host.getText().toString().trim();
            String portText = port.getText().toString().trim();
            try {
                config = new ProductConnection(address, portText, bearer.getText().toString().trim(),
                        certificate.getText().toString().trim());
                stored.edit().putString("host", address).putString("port", portText).apply();
                bearer.setText("");
                certificate.setText("");
                detachVideo();
                dialog.dismiss();
                reconcile();
            } catch (Exception rejected) {
                certificate.setError("Check the private address, credential and certificate");
            }
        });
    }

    private void dismissEnrollment() {
        discoveryLifecycle.cancelActive();
        AlertDialog picker = discoveryRouteDialog;
        discoveryRouteDialog = null;
        if (picker != null) picker.dismiss();
        AlertDialog enrollment = enrollmentDialog;
        enrollmentDialog = null;
        if (enrollment != null) enrollment.dismiss();
    }

    private void chooseDiscoveryRoute(List<Discovery.NetworkRoute> routes, TextView status,
                                      DiscoveryResult<Discovery.NetworkRoute> selection) {
        String[] labels = new String[routes.size()];
        for (int i = 0; i < labels.length; i++) labels[i] = routes.get(i).toString();
        AlertDialog picker = new AlertDialog.Builder(this).setTitle("Choose a local route")
                .setItems(labels, (dialog, index) -> selection.use(routes.get(index)))
                .setNegativeButton("Cancel", (dialog, index) ->
                        status.setText("Discovery cancelled. You can enter the address manually.")).create();
        discoveryRouteDialog = picker;
        picker.setOnCancelListener(ignored ->
                status.setText("Discovery cancelled. You can enter the address manually."));
        picker.setOnDismissListener(ignored -> {
            if (discoveryRouteDialog == picker) discoveryRouteDialog = null;
        });
        picker.show();
    }

    private interface DiscoveryTask<T> {
        T run(DiscoveryLifecycle.Attempt attempt) throws IOException;
    }

    private interface DiscoveryResult<T> {
        void use(T result);
    }

    private <T> void runDiscovery(AlertDialog owner, Button button, TextView status, String pending,
                                  DiscoveryTask<T> task, DiscoveryResult<T> callback) {
        if (enrollmentDialog != owner || !owner.isShowing()) return;
        button.setEnabled(false);
        status.setText(pending);
        DiscoveryLifecycle.Attempt attempt = discoveryLifecycle.begin();
        try {
            discoveryWorker.execute(() -> {
                T value = null;
                boolean unavailable = false;
                try {
                    value = task.run(attempt);
                } catch (IOException | SecurityException failed) {
                    unavailable = true;
                }
                T result = value;
                boolean failed = unavailable;
                runOnUiThread(() -> {
                    if (!discoveryLifecycle.complete(attempt) || enrollmentDialog != owner ||
                            !owner.isShowing() || isFinishing() || isDestroyed()) return;
                    button.setEnabled(true);
                    if (failed) status.setText("Discovery route unavailable. Choose it again or enter the address manually.");
                    else callback.use(result);
                });
            });
        } catch (RejectedExecutionException busy) {
            discoveryLifecycle.cancelActive();
            button.setEnabled(true);
            status.setText("Discovery is busy. Try again or enter the address manually.");
        }
    }

    private EditText field(LinearLayout fields, String label, int inputType) {
        EditText field = new EditText(this);
        field.setHint(label);
        field.setInputType(inputType);
        fields.addView(field, new LinearLayout.LayoutParams(-1, -2));
        return field;
    }
}
