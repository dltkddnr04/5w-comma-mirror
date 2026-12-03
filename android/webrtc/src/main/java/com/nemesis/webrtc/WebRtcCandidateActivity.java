package com.nemesis.webrtc;

import android.app.Activity;
import android.graphics.Color;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.View;
import android.view.Window;
import android.view.WindowManager;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;

import com.nemesis.viewer.FeedPlaybackState;

import org.json.JSONArray;
import org.json.JSONObject;
import org.webrtc.EglBase;
import org.webrtc.HardwareVideoDecoderFactory;
import org.webrtc.IceCandidate;
import org.webrtc.MediaStream;
import org.webrtc.MediaStreamTrack;
import org.webrtc.MediaConstraints;
import org.webrtc.PeerConnection;
import org.webrtc.PeerConnectionFactory;
import org.webrtc.RtpReceiver;
import org.webrtc.RtpTransceiver;
import org.webrtc.SessionDescription;
import org.webrtc.SurfaceViewRenderer;
import org.webrtc.VideoTrack;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.URL;
import java.util.Collections;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Opt-in API 19 WebRTC receive-only build candidate. It intentionally talks to
 * a loopback signaling endpoint only and has no driver-camera or input path.
 */
public final class WebRtcCandidateActivity extends Activity {
    private static final String SIGNALING_URL = "http://127.0.0.1:8767/v1/offer";
    private static final String[] FEEDS = {"ui", "wide", "narrow"};
    private static final String[] LABELS = {"Comma UI", "Wide Road", "Narrow Road"};
    private static final int MAX_RESPONSE_BYTES = 256 * 1024;
    private static final long STALE_AFTER_MS = 1500L;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService signaling = Executors.newSingleThreadExecutor();
    private final Map<String, SurfaceViewRenderer> renderers = new HashMap<String, SurfaceViewRenderer>();
    private final Map<String, TextView> states = new HashMap<String, TextView>();
    private final Map<String, FeedPlaybackState> playback = new HashMap<String, FeedPlaybackState>();
    private final Map<String, Long> trackGenerations = new HashMap<String, Long>();
    private final Map<String, VideoTrack> attachedTracks = new HashMap<String, VideoTrack>();
    private final Map<String, Boolean> firstFrame = new HashMap<String, Boolean>();
    private EglBase egl;
    private PeerConnectionFactory factory;
    private PeerConnection peer;
    private volatile long connectionGeneration;
    private volatile boolean destroyed;
    private String primaryFeed = "ui";

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        immersive();
        createViews();
        initializeWebRtc();
    }

    private void createViews() {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(Color.rgb(9, 11, 14));
        setContentView(root);
        for (int i = 0; i < FEEDS.length; i++) {
            final String id = FEEDS[i];
            FrameLayout panel = new FrameLayout(this);
            panel.setBackgroundColor(Color.BLACK);
            SurfaceViewRenderer renderer = new SurfaceViewRenderer(this);
            renderers.put(id, renderer);
            LinearLayout.LayoutParams panelParams = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, 0, 1.0f);
            if (i > 0) panelParams.topMargin = dp(2);
            root.addView(panel, panelParams);
            panel.addView(renderer, new FrameLayout.LayoutParams(
                    FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));
            TextView label = new TextView(this);
            label.setText(LABELS[i] + " · waiting");
            label.setTextColor(Color.WHITE);
            label.setTextSize(14);
            label.setGravity(Gravity.CENTER_VERTICAL);
            label.setPadding(dp(12), 0, dp(12), 0);
            label.setBackgroundColor(0x99090b0e);
            FrameLayout.LayoutParams labelParams = new FrameLayout.LayoutParams(
                    FrameLayout.LayoutParams.WRAP_CONTENT, dp(36), Gravity.TOP | Gravity.LEFT);
            panel.addView(label, labelParams);
            states.put(id, label);
            playback.put(id, new FeedPlaybackState(id));
            firstFrame.put(id, Boolean.FALSE);
        }
    }

    private void initializeWebRtc() {
        PeerConnectionFactory.initialize(PeerConnectionFactory.InitializationOptions
                .builder(getApplicationContext()).createInitializationOptions());
        egl = EglBase.create();
        PeerConnectionFactory.Options options = new PeerConnectionFactory.Options();
        factory = PeerConnectionFactory.builder()
                .setOptions(options)
                .setVideoDecoderFactory(new HardwareVideoDecoderFactory(egl.getEglBaseContext()))
                .createPeerConnectionFactory();
        for (String id : FEEDS) {
            SurfaceViewRenderer renderer = renderers.get(id);
            renderer.init(egl.getEglBaseContext(), new RendererEvents(id));
            renderer.setScalingType(org.webrtc.RendererCommon.ScalingType.SCALE_ASPECT_FIT);
            renderer.setEnableHardwareScaler(true);
            renderer.setMirror(false);
        }
    }

    private void connect() {
        if (destroyed || factory == null) return;
        final long generation = ++connectionGeneration;
        closePeer();
        for (String id : FEEDS) setState(id, "connecting");
        PeerConnection.RTCConfiguration config = new PeerConnection.RTCConfiguration(
                Collections.<PeerConnection.IceServer>emptyList());
        config.sdpSemantics = PeerConnection.SdpSemantics.UNIFIED_PLAN;
        peer = factory.createPeerConnection(config, new Observer(generation));
        if (peer == null) {
            setAll("peer creation failed");
            return;
        }
        for (String ignored : FEEDS) {
            peer.addTransceiver(MediaStreamTrack.MediaType.MEDIA_TYPE_VIDEO,
                    new RtpTransceiver.RtpTransceiverInit(RtpTransceiver.RtpTransceiverDirection.RECV_ONLY));
        }
        peer.createOffer(new SdpObserver(generation, true, false), new MediaConstraints());
        main.postDelayed(new Runnable() { @Override public void run() {
            if (current(generation) && !sentOffers.containsKey(generation)) {
                connectionGeneration++;
                closePeer();
                setAll("ICE gathering timed out");
            }
        }}, 6000L);
    }

    private final class SdpObserver implements org.webrtc.SdpObserver {
        private final long generation;
        private final boolean offerCreation;
        private final boolean postAfterSet;
        SdpObserver(long generation, boolean offerCreation, boolean postAfterSet) {
            this.generation = generation;
            this.offerCreation = offerCreation;
            this.postAfterSet = postAfterSet;
        }
        @Override public void onCreateSuccess(final SessionDescription description) {
            if (!offerCreation) return;
            runOnUiThread(new Runnable() { @Override public void run() {
                if (!current(generation)) return;
                peer.setLocalDescription(new SdpObserver(generation, false, true), description);
            }});
        }
        @Override public void onSetSuccess() {
            if (postAfterSet) noteLocalDescriptionSet(generation);
        }
        @Override public void onCreateFailure(String error) { fail(generation, "offer: " + error); }
        @Override public void onSetFailure(String error) { fail(generation, "SDP: " + error); }
    }

    private final Map<Long, AtomicBoolean> sentOffers = new HashMap<Long, AtomicBoolean>();
    private final Map<Long, Boolean> localDescriptionSet = new HashMap<Long, Boolean>();
    private final Map<Long, Boolean> iceGathered = new HashMap<Long, Boolean>();

    private void offerGathered(final long generation) {
        runOnUiThread(new Runnable() { @Override public void run() {
            if (!current(generation)) return;
            AtomicBoolean sent = sentOffers.get(generation);
            if (sent == null) { sent = new AtomicBoolean(false); sentOffers.put(generation, sent); }
            if (!sent.compareAndSet(false, true)) return;
            postOffer(generation);
        }});
    }

    private void noteLocalDescriptionSet(final long generation) {
        runOnUiThread(new Runnable() { @Override public void run() {
            if (!current(generation) || peer == null) return;
            localDescriptionSet.put(generation, Boolean.TRUE);
            if (Boolean.TRUE.equals(iceGathered.get(generation))
                    || peer.iceGatheringState() == PeerConnection.IceGatheringState.COMPLETE) {
                offerGathered(generation);
            }
        }});
    }

    private void postOffer(final long generation) {
        final PeerConnection currentPeer = peer;
        final SessionDescription local = currentPeer == null ? null : currentPeer.getLocalDescription();
        signaling.execute(new Runnable() { @Override public void run() {
            HttpURLConnection connection = null;
            try {
                if (!InetAddress.getByName("127.0.0.1").isLoopbackAddress()) throw new IllegalStateException("loopback validation failed");
                if (local == null) throw new IllegalStateException("local offer unavailable");
                JSONObject request = new JSONObject();
                JSONObject offer = new JSONObject();
                offer.put("type", local.type.canonicalForm());
                offer.put("sdp", local.description);
                request.put("offer", offer);
                JSONArray feeds = new JSONArray();
                for (String id : FEEDS) {
                    JSONObject feed = new JSONObject();
                    feed.put("id", id);
                    feed.put("profile", primaryFeed.equals(id) ? "primary" : "secondary");
                    feeds.put(feed);
                }
                request.put("feeds", feeds);
                if (local.description.length() > MAX_RESPONSE_BYTES) throw new IllegalStateException("local SDP too large");
                connection = (HttpURLConnection) new URL(SIGNALING_URL).openConnection(java.net.Proxy.NO_PROXY);
                connection.setInstanceFollowRedirects(false);
                connection.setConnectTimeout(2000);
                connection.setReadTimeout(5000);
                connection.setRequestMethod("POST");
                connection.setDoOutput(true);
                connection.setRequestProperty("Content-Type", "application/json");
                byte[] body = request.toString().getBytes("UTF-8");
                connection.setFixedLengthStreamingMode(body.length);
                OutputStream out = connection.getOutputStream();
                out.write(body); out.close();
                int status = connection.getResponseCode();
                if (status != 200) throw new IllegalStateException("signaling HTTP " + status);
                InputStream in = connection.getInputStream();
                ByteArrayOutputStream bytes = new ByteArrayOutputStream();
                byte[] buffer = new byte[4096];
                int read;
                while ((read = in.read(buffer)) != -1) {
                    if (bytes.size() + read > MAX_RESPONSE_BYTES) throw new IllegalStateException("signaling response too large");
                    bytes.write(buffer, 0, read);
                }
                in.close();
                JSONObject answer = new JSONObject(new String(bytes.toByteArray(), "UTF-8")).getJSONObject("answer");
                String answerSdp = answer.getString("sdp");
                if (answerSdp.length() > MAX_RESPONSE_BYTES || !loopbackHostCandidatesOnly(answerSdp)) {
                    throw new IllegalStateException("answer contains non-loopback or unsupported ICE candidates");
                }
                final SessionDescription remote = new SessionDescription(
                        SessionDescription.Type.fromCanonicalForm(answer.getString("type")), answerSdp);
                main.post(new Runnable() { @Override public void run() {
                    if (current(generation) && currentPeer != null) currentPeer.setRemoteDescription(new SdpObserver(generation, false, false), remote);
                }});
            } catch (final Exception error) {
                fail(generation, "signaling: " + error.getMessage());
            } finally { if (connection != null) connection.disconnect(); }
        }});
    }

    private boolean loopbackHostCandidatesOnly(String sdp) {
        String[] lines = sdp.split("\\r?\\n");
        boolean found = false;
        for (String line : lines) {
            if (!line.startsWith("a=candidate:")) continue;
            String[] fields = line.substring(2).split("\\s+");
            if (fields.length < 8 || !"typ".equals(fields[6]) ||
                    !"host".equals(fields[7]) || !"127.0.0.1".equals(fields[4])) return false;
            found = true;
        }
        return found;
    }

    private final class Observer implements PeerConnection.Observer {
        private final long generation;
        Observer(long generation) { this.generation = generation; }
        @Override public void onSignalingChange(PeerConnection.SignalingState state) { }
        @Override public void onIceConnectionChange(final PeerConnection.IceConnectionState state) {
            main.post(new Runnable() { @Override public void run() {
                if (!current(generation)) return;
                if (state == PeerConnection.IceConnectionState.CONNECTED || state == PeerConnection.IceConnectionState.COMPLETED) {
                    for (String id : FEEDS) if (!Boolean.TRUE.equals(firstFrame.get(id))) setState(id, "connected · waiting for frames");
                } else if (state == PeerConnection.IceConnectionState.FAILED || state == PeerConnection.IceConnectionState.DISCONNECTED || state == PeerConnection.IceConnectionState.CLOSED) {
                    for (String id : FEEDS) setState(id, "network disconnected");
                }
            }});
        }
        @Override public void onIceConnectionReceivingChange(boolean receiving) { }
        @Override public void onIceGatheringChange(final PeerConnection.IceGatheringState state) {
            if (state == PeerConnection.IceGatheringState.COMPLETE) {
                main.post(new Runnable() { @Override public void run() {
                    if (!current(generation)) return;
                    iceGathered.put(generation, Boolean.TRUE);
                    if (Boolean.TRUE.equals(localDescriptionSet.get(generation))) offerGathered(generation);
                }});
            }
        }
        @Override public void onIceCandidate(IceCandidate candidate) { }
        @Override public void onIceCandidatesRemoved(IceCandidate[] candidates) { }
        @Override public void onAddStream(MediaStream stream) { }
        @Override public void onRemoveStream(MediaStream stream) { }
        @Override public void onDataChannel(org.webrtc.DataChannel channel) { channel.dispose(); }
        @Override public void onRenegotiationNeeded() { }
        @Override public void onAddTrack(RtpReceiver receiver, MediaStream[] streams) { }
        @Override public void onTrack(RtpTransceiver transceiver) {
            if (!current(generation)) return;
            RtpReceiver receiver = transceiver.getReceiver();
            if (!(receiver.track() instanceof VideoTrack)) return;
            final VideoTrack track = (VideoTrack) receiver.track();
            String mid = transceiver.getMid();
            if (mid == null || !mid.matches("[0-2]")) return;
            final String id = FEEDS[Integer.parseInt(mid)];
            final SurfaceViewRenderer renderer = renderers.get(id);
            if (renderer == null || !playback.containsKey(id)) return; // Unmapped, private, and unknown tracks stay undisplayed.
            main.post(new Runnable() { @Override public void run() {
                if (!current(generation)) return;
                FeedPlaybackState state = playback.get(id);
                long trackGeneration = state.beginTrack(false);
                trackGenerations.put(id, trackGeneration);
                VideoTrack previous = attachedTracks.put(id, track);
                if (previous != null) previous.removeSink(renderer);
                track.addSink(renderer);
                setState(id, "receiving · awaiting first rendered frame");
            }});
        }
    }

    private final class RendererEvents implements org.webrtc.RendererCommon.RendererEvents {
        private final String feed;
        RendererEvents(String feed) { this.feed = feed; }
        @Override public void onFirstFrameRendered() {
            main.post(new Runnable() { @Override public void run() {
                if (destroyed || Boolean.TRUE.equals(firstFrame.get(feed))) return;
                firstFrame.put(feed, Boolean.TRUE);
                Long generation = trackGenerations.get(feed);
                FeedPlaybackState state = playback.get(feed);
                if (generation != null) {
                    state.frameDecoded(generation, renderers.get(feed).getWidth(), renderers.get(feed).getHeight());
                    state.frameDisplayed(generation, android.os.SystemClock.elapsedRealtime());
                }
                setState(feed, "video displayed");
            }});
        }
        @Override public void onFrameResolutionChanged(final int width, final int height, int rotation) {
            main.post(new Runnable() { @Override public void run() {
                Long generation = trackGenerations.get(feed);
                if (generation != null) playback.get(feed).frameDecoded(generation, width, height);
            }});
        }
    }

    private void fail(final long generation, final String message) {
        main.post(new Runnable() { @Override public void run() {
            if (!current(generation)) return;
            for (String id : FEEDS) setState(id, message);
        }});
    }
    private boolean current(long generation) { return !destroyed && generation == connectionGeneration; }
    private void setState(String id, String text) { TextView view = states.get(id); if (view != null) view.setText(label(id) + " · " + text); }
    private void setAll(String text) { for (String id : FEEDS) setState(id, text); }
    private String label(String id) { for (int i = 0; i < FEEDS.length; i++) if (FEEDS[i].equals(id)) return LABELS[i]; return id; }
    private int dp(int value) { return (int) (value * getResources().getDisplayMetrics().density + 0.5f); }

    private void closePeer() {
        sentOffers.clear();
        localDescriptionSet.clear();
        iceGathered.clear();
        if (peer == null) return;
        for (String id : FEEDS) {
            FeedPlaybackState state = playback.get(id);
            VideoTrack track = attachedTracks.remove(id);
            if (track != null) track.removeSink(renderers.get(id));
            Long generation = trackGenerations.remove(id);
            if (generation != null) state.closeTrack(generation);
            firstFrame.put(id, Boolean.FALSE);
        }
        peer.close();
        peer.dispose();
        peer = null;
    }

    private void immersive() {
        // Keep OEM/system bars and overlays visible; this candidate only uses
        // the app-owned no-action-bar theme for its available content area.
    }

    @Override protected void onResume() { super.onResume(); immersive(); }
    @Override protected void onStart() { super.onStart(); connect(); }
    @Override protected void onStop() {
        connectionGeneration++;
        closePeer();
        super.onStop();
    }
    @Override protected void onDestroy() {
        destroyed = true;
        connectionGeneration++;
        signaling.shutdownNow();
        closePeer();
        for (SurfaceViewRenderer renderer : renderers.values()) renderer.release();
        if (factory != null) { factory.dispose(); factory = null; }
        if (egl != null) { egl.release(); egl = null; }
        super.onDestroy();
    }
}
