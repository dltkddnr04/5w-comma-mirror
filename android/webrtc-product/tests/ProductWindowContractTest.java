package com.nemesis.viewer.diagnostic;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;

/** Source-level guard for app-owned top-area painting without system-bar changes. */
public final class ProductWindowContractTest {
    public static void main(String[] args) throws Exception {
        if (args.length != 2) throw new AssertionError("manifest and Activity source required");
        String manifest = new String(Files.readAllBytes(Paths.get(args[0])), StandardCharsets.UTF_8);
        String activity = new String(Files.readAllBytes(Paths.get(args[1])), StandardCharsets.UTF_8);

        require(manifest.contains("@android:style/Theme.Holo.NoActionBar"),
                "product theme must not add an ActionBar above content");
        require(activity.contains("getWindow().setBackgroundDrawable(new ColorDrawable(Color.BLACK))"),
                "Activity-owned window background must cover its exposed area in black");
        require(activity.contains("screen.setFitsSystemWindows(false)")
                        && activity.contains("screen.setPadding(0, 0, 0, 0)"),
                "app root must not insert top inset padding into the product layout");
        reject(activity, "FLAG_FULLSCREEN", "app must not hide the system status bar");
        reject(activity, "SYSTEM_UI_FLAG_IMMERSIVE", "app must not force immersive mode");
        reject(activity, "SYSTEM_UI_FLAG_FULLSCREEN", "app must not hide OEM/system UI");
        reject(activity, "FLAG_LAYOUT_FULLSCREEN", "app must not draw over the system status bar");
        reject(activity, "FLAG_LAYOUT_NO_LIMITS", "app must not escape the system-owned content bounds");
        require(activity.contains("new FeedPlaybackState(feed)"),
                "each canonical feed must keep independent playback counters");
        require(activity.contains("accessUnitReceived(generation)")
                        && activity.contains("decoderOutputEvent(generation"),
                "receiver and decoder observations must be recorded per feed");
        int surfaceUpdate = activity.indexOf("@Override public void onSurfaceTextureUpdated(SurfaceTexture current)");
        int nextMethod = activity.indexOf("private void showSettings()", surfaceUpdate);
        require(surfaceUpdate >= 0 && nextMethod > surfaceUpdate,
                "primary texture update callback must exist");
        String renderCallback = activity.substring(surfaceUpdate, nextMethod);
        int rendered = renderCallback.indexOf("textureUpdated(generation");
        int uncovered = renderCallback.indexOf("cover.setVisibility(View.INVISIBLE)");
        int connected = renderCallback.indexOf("status.setText(primaryReceivingStatus())");
        require(rendered >= 0 && uncovered > rendered && connected > uncovered,
                "primary status must wait for a fresh TextureView update");
        require(activity.contains("primaryState = textureUpdated ? \"receiving\" : \"waiting_texture\""),
                "decoder output alone must not make thumbnails eligible");
        require(activity.contains("private void checkPlaybackFreshness()")
                        && activity.contains("snapshot.status == FeedPlaybackState.Status.STALE")
                        && activity.contains("detachPrimary()")
                        && activity.contains("recoveryFor(selected).delay")
                        && activity.contains("recoveryFor(feed).delay"),
                "decoded-but-unpresented or stalled frames must be covered and restarted");
        int startupGate = activity.indexOf("if (retryAction == ThumbnailPlan.RetryAction.WAIT_FOR_STARTUP)");
        int feedGate = activity.indexOf("if (retryAction == ThumbnailPlan.RetryAction.DEFER_FEED)");
        int leaseGate = activity.indexOf("if (!DECODER_LEASES.acquire(feed))");
        require(startupGate >= 0 && feedGate > startupGate && leaseGate > feedGate
                        && activity.substring(startupGate, feedGate).contains("break;")
                        && activity.substring(feedGate, leaseGate).contains("continue;"),
                "only global startup pacing may block a later thumbnail");
        require(activity.contains("private void detachVideo() {\n        cancelScheduledReconcile();"),
                "detach must cancel the pending retry");
        require(activity.contains("certificate.setVisibility(View.GONE)")
                        && activity.contains("Enter certificate manually"),
                "first-use pairing must keep the large PEM editor out of the way while preserving an explicit fallback");
        require(activity.contains("picker.setType(\"*/*\")")
                        && activity.contains("picker.putExtra(Intent.EXTRA_LOCAL_ONLY, true)")
                        && activity.contains("isLocalEnrollmentDocument(uri)")
                        && activity.contains("ViewerEnrollmentFile.parse(content)"),
                "enrollment import must not depend on a provider's JSON MIME label and must remain local and schema-validated");
        System.out.println("PRODUCT_WINDOW_CONTRACT_PASS");
    }

    private static void require(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }

    private static void reject(String source, String forbidden, String message) {
        if (source.contains(forbidden)) throw new AssertionError(message);
    }
}
