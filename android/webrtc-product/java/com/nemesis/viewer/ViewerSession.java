package com.nemesis.viewer;

import java.io.IOException;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import javax.net.ssl.SSLHandshakeException;
import javax.net.ssl.SSLPeerUnverifiedException;

public final class ViewerSession {
    public static final List<String> FEEDS = Collections.unmodifiableList(
            Arrays.asList("ui", "wide", "narrow", "driver"));

    // Adapter and listener methods are nonblocking. Listeners must not reenter the session.
    public interface Peer {
        void start(Callback callback) throws Exception;
        void close();
    }
    public interface PeerFactory { Peer create(String feed) throws Exception; }
    public interface Callback {
        void onFrame(byte[] frame);
        void onClosed(Throwable error);
    }
    public interface Listener {
        void onFrame(String feed, byte[] frame);
        void onState(String state, String feed);
    }
    interface Cancel { void cancel(); }
    interface Timer { Cancel after(long milliseconds, Runnable task); }

    private static final long FRAME_MAX_AGE_MS = 1500;
    private static final long CONNECT_TIMEOUT_MS = 8000;
    private static final long RETRY_BASE_MS = 250;
    private static final long RETRY_MAX_MS = 32000;
    private final Timer timer;
    private final PeerFactory peers;
    private final Listener listener;
    private long epoch;
    private long frameVersion;
    private int failures;
    private String feed;
    private String state = "idle";
    private Peer peer;
    private Cancel pending;
    private boolean terminal;

    public ViewerSession(ScheduledExecutorService scheduler, PeerFactory peers, Listener listener) {
        this((delay, task) -> {
            final java.util.concurrent.Future<?> future = scheduler.schedule(task, delay, TimeUnit.MILLISECONDS);
            return () -> future.cancel(false);
        }, peers, listener);
    }

    ViewerSession(Timer timer, PeerFactory peers, Listener listener) {
        this.timer = timer;
        this.peers = peers;
        this.listener = listener;
    }

    public synchronized void switchFeed(String selected) {
        if (!FEEDS.contains(selected) || "driver".equals(selected)) {
            throw new IllegalArgumentException("feed unavailable");
        }
        if (terminal) return;
        detach();
        clear();
        feed = selected;
        failures = 0;
        connect();
    }

    public synchronized void close() { terminate("closed"); }
    public synchronized void revoke() { terminate("revoked"); }
    public synchronized String state() { return state; }

    private void terminate(String reason) {
        if (terminal) return;
        terminal = true;
        detach();
        clear();
        changeState(reason);
    }

    private void connect() {
        final long attempt = ++epoch;
        changeState("connecting");
        try {
            peer = peers.create(feed);
            pending = timer.after(CONNECT_TIMEOUT_MS,
                    () -> expire(attempt, 0, "connecting", "reconnecting"));
            peer.start(new Callback() {
                @Override public void onFrame(byte[] data) { frame(attempt, data); }
                @Override public void onClosed(Throwable error) { failed(attempt, error); }
            });
        } catch (Exception error) {
            failed(attempt, error);
        }
    }

    private synchronized void frame(long attempt, byte[] data) {
        if (epoch != attempt || peer == null || data == null || data.length == 0) return;
        cancelTimer();
        final long version = ++frameVersion;
        pending = timer.after(FRAME_MAX_AGE_MS,
                () -> expire(attempt, version, "receiving", "stale"));
        failures = 0;
        listener.onFrame(feed, data);
        if (!"receiving".equals(state)) changeState("receiving");
    }

    private synchronized void expire(long attempt, long version, String expected, String reason) {
        if (epoch == attempt && expected.equals(state) &&
                ("connecting".equals(expected) || frameVersion == version)) {
            reconnect(reason);
        }
    }

    private synchronized void failed(long attempt, Throwable error) {
        if (epoch != attempt) return;
        if (isFeedUnavailable(error)) {
            // Keep this tile covered and retry only this feed with the same
            // bounded backoff used for transport loss. A source/capacity 503
            // can clear when the sender's demand changes.
            reconnect("feed_unavailable");
        } else if (isPermissionFailure(error) || isAuthenticationFailure(error) || error instanceof SSLHandshakeException ||
                error instanceof SSLPeerUnverifiedException) {
            detach();
            clear();
            changeState(isPermissionFailure(error) ? "permission_denied" :
                    isAuthenticationFailure(error) ? "authentication_failed" : "trust_failed");
        } else {
            reconnect("reconnecting");
        }
    }

    private static boolean isAuthenticationFailure(Throwable error) {
        if (error instanceof UnauthorizedException) return true;
        if (!(error instanceof LanOfferClient.OfferRejectedException)) return false;
        int status = ((LanOfferClient.OfferRejectedException) error).status;
        return status == 401;
    }

    private static boolean isPermissionFailure(Throwable error) {
        return error instanceof LanOfferClient.OfferRejectedException &&
                ((LanOfferClient.OfferRejectedException) error).status == 403;
    }

    private static boolean isFeedUnavailable(Throwable error) {
        // The sender uses 503 when media/source capacity is not currently
        // available. The caller keeps only this feed covered while retrying it
        // with bounded backoff; sibling sessions remain independent.
        return error instanceof LanOfferClient.OfferRejectedException &&
                ((LanOfferClient.OfferRejectedException) error).status == 503;
    }

    private void reconnect(String reason) {
        detach();
        clear();
        changeState(reason);
        final long waiting = epoch;
        long delay = Math.min(RETRY_BASE_MS << Math.min(failures, 7), RETRY_MAX_MS);
        failures = Math.min(failures + 1, 7);
        pending = timer.after(delay, () -> retry(waiting));
    }

    private synchronized void retry(long waiting) {
        if (epoch != waiting) return;
        pending = null;
        connect();
    }

    private void detach() {
        ++epoch;
        cancelTimer();
        Peer detached = peer;
        peer = null;
        if (detached != null) detached.close();
    }

    private void cancelTimer() {
        if (pending != null) pending.cancel();
        pending = null;
    }

    private void clear() {
        if (feed != null) listener.onFrame(feed, null);
    }

    private void changeState(String next) {
        state = next;
        listener.onState(next, feed);
    }

    public static final class UnauthorizedException extends IOException {
        public UnauthorizedException() { super("viewer authorization rejected"); }
    }
}
