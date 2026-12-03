package com.nemesis.viewer.diagnostic;

import android.app.Activity;
import android.graphics.Color;
import android.graphics.SurfaceTexture;
import android.os.Bundle;
import android.view.TextureView;
import android.view.View;
import android.widget.FrameLayout;
import com.nemesis.viewer.ViewerSession;
import java.security.KeyStore;
import java.util.WeakHashMap;
import java.util.concurrent.ScheduledThreadPoolExecutor;

public final class ReceiverSurfaceActivity extends Activity implements TextureView.SurfaceTextureListener {
    private final ScheduledThreadPoolExecutor timer = new ScheduledThreadPoolExecutor(1);
    private final WeakHashMap<SurfaceTexture, Boolean> ownedTextures = new WeakHashMap<>();
    private FrameLayout screen;
    private View blank;
    private TextureView textureView;
    private SurfaceTexture activeTexture;
    private SurfaceDecoder.Target target;
    private ViewerSession session;
    private long generation;
    private long renderedGeneration;
    private long releasedGeneration;
    private long renderedFrames;
    private long staleClears;
    private volatile String visibleState = "idle";
    private boolean presented;
    private boolean waitingForProvisioning;
    private PeerProvider source = (feed, output) -> new SurfaceFixture(output);
    private String selected = "ui";

    private interface PeerProvider {
        ViewerSession.Peer create(String feed, SurfaceDecoder.Target output) throws Exception;
    }

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        waitingForProvisioning = getIntent().getBooleanExtra("lan-fixture", false);
        screen = new FrameLayout(this);
        screen.setBackgroundColor(Color.BLACK);
        setContentView(screen);
    }

    @Override protected void onStart() {
        super.onStart();
        if (!waitingForProvisioning) attachView();
    }

    // Call from the UI thread with explicitly enrolled test credentials.
    void useAuthenticatedPeer(String local, String endpoint, String bearer, KeyStore trust, String feed) {
        if (!"ui".equals(feed) && !"wide".equals(feed) && !"narrow".equals(feed)) {
            throw new IllegalArgumentException("Feed unavailable");
        }
        source = (id, output) -> new DiagnosticPeer(local, endpoint, bearer, trust, id, output::open);
        selected = feed;
        waitingForProvisioning = false;
        if (textureView == null) attachView();
        else reattachView();
    }

    void reattachView() {
        if (textureView == null) return;
        removeView();
        attachView();
    }

    synchronized long renderedGeneration() { return renderedGeneration; }
    synchronized long releasedGeneration() { return releasedGeneration; }
    synchronized long renderedFrames() { return renderedFrames; }
    synchronized long staleClears() { return staleClears; }
    String visibleState() { return visibleState; }

    private synchronized void released(long retired) {
        releasedGeneration = Math.max(releasedGeneration, retired);
    }

    private void attachView() {
        textureView = new TextureView(this);
        textureView.setSurfaceTextureListener(this);
        screen.addView(textureView, new FrameLayout.LayoutParams(-1, -1));
        blank = new View(this);
        blank.setBackgroundColor(Color.BLACK);
        screen.addView(blank, new FrameLayout.LayoutParams(-1, -1));
    }

    private void removeView() {
        screen.removeAllViews();
        stopAttempt();
        textureView = null;
    }

    private void stopAttempt() {
        ViewerSession previous = session;
        session = null;
        if (target != null) target.detach();
        target = null;
        activeTexture = null;
        if (previous != null) previous.close();
    }

    @Override public void onSurfaceTextureAvailable(SurfaceTexture texture, int width, int height) {
        activeTexture = texture;
        ownedTextures.put(texture, Boolean.TRUE);
        long current = ++generation;
        target = new SurfaceDecoder.Target(texture, () -> released(current));
        SurfaceDecoder.Target output = target;
        presented = false;
        visibleState = "idle";
        session = new ViewerSession(timer, feed -> source.create(feed, output), new ViewerSession.Listener() {
            @Override public void onFrame(String feed, byte[] frame) { }
            @Override public void onState(String state, String feed) {
                runOnUiThread(() -> {
                    if (target != output) return;
                    presented = "receiving".equals(state);
                    blank.setVisibility(presented ? View.INVISIBLE : View.VISIBLE);
                    if ("stale".equals(state) && blank.getVisibility() == View.VISIBLE) {
                        synchronized (ReceiverSurfaceActivity.this) { staleClears++; }
                    }
                    visibleState = state;
                });
            }
        });
        session.switchFeed(selected);
    }

    @Override public boolean onSurfaceTextureDestroyed(SurfaceTexture texture) {
        if (ownedTextures.remove(texture) == null) return true;
        if (texture == activeTexture) stopAttempt();
        // The codec attempt returns the texture when it finishes releasing the codec.
        return false;
    }

    @Override public void onSurfaceTextureUpdated(SurfaceTexture texture) {
        if (texture != activeTexture || !presented) return;
        synchronized (this) {
            renderedGeneration = generation;
            renderedFrames++;
        }
    }

    @Override public void onSurfaceTextureSizeChanged(SurfaceTexture texture, int width, int height) { }

    @Override protected void onStop() {
        removeView();
        super.onStop();
    }

    @Override protected void onDestroy() {
        timer.shutdownNow();
        super.onDestroy();
    }
}
