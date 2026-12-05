package com.nemesis.viewer;

/**
 * Android-framework-free lifecycle and freshness contract for one negotiated
 * WebRTC feed. A receiver adapter can map track callbacks and renderer events
 * into this class without making transport or UI code share mutable counters.
 *
 * Times passed to this class must come from SystemClock.elapsedRealtime().
 */
public final class FeedPlaybackState {
    public enum Status {
        UNAVAILABLE, WAITING, RECEIVING, STALE, DECODER_ERROR, CLOSED, DENIED
    }

    public static final long DEFAULT_STALE_AFTER_MS = 1500L;

    private final String feedId;
    private final boolean privateFeed;
    private Status status;
    private long generation;
    private long receivedFrames;
    private long decodedFrames;
    private long displayedFrames;
    private long lastDisplayedAtMs;
    private int width;
    private int height;

    public FeedPlaybackState(String feedId) {
        if (!isCanonical(feedId)) throw new IllegalArgumentException("unknown feed");
        this.feedId = feedId;
        this.privateFeed = "driver".equals(feedId);
        this.status = privateFeed ? Status.DENIED : Status.WAITING;
    }

    public synchronized long beginTrack(boolean authorized) {
        generation++;
        receivedFrames = decodedFrames = displayedFrames = 0L;
        lastDisplayedAtMs = 0L;
        width = height = 0;
        if (privateFeed && !authorized) {
            status = Status.DENIED;
        } else {
            status = Status.WAITING;
        }
        return generation;
    }

    public synchronized boolean frameReceived(long trackGeneration) {
        if (!isActive(trackGeneration)) return false;
        receivedFrames++;
        return true;
    }

    public synchronized boolean frameDecoded(long trackGeneration, int frameWidth,
                                             int frameHeight) {
        if (!isActive(trackGeneration)) return false;
        if (frameWidth <= 0 || frameHeight <= 0) {
            status = Status.DECODER_ERROR;
            return false;
        }
        width = frameWidth;
        height = frameHeight;
        decodedFrames++;
        return true;
    }

    public synchronized boolean frameDisplayed(long trackGeneration, long nowElapsedMs) {
        if (!isActive(trackGeneration) || nowElapsedMs < lastDisplayedAtMs ||
                displayedFrames >= decodedFrames) return false;
        displayedFrames++;
        lastDisplayedAtMs = nowElapsedMs;
        status = Status.RECEIVING;
        return true;
    }

    public synchronized void updateFreshness(long nowElapsedMs, long staleAfterMs) {
        if (status == Status.RECEIVING && staleAfterMs >= 0L &&
                nowElapsedMs >= lastDisplayedAtMs &&
                nowElapsedMs - lastDisplayedAtMs > staleAfterMs) {
            status = Status.STALE;
        }
    }

    public synchronized void decoderFailed(long trackGeneration) {
        if (isActive(trackGeneration)) status = Status.DECODER_ERROR;
    }

    public synchronized void closeTrack(long trackGeneration) {
        if (trackGeneration != generation) return;
        generation++;
        status = Status.CLOSED;
        lastDisplayedAtMs = 0L;
        width = height = 0;
    }

    public synchronized void revokeAuthorization() {
        if (!privateFeed) return;
        generation++;
        status = Status.DENIED;
        receivedFrames = decodedFrames = displayedFrames = 0L;
        lastDisplayedAtMs = 0L;
        width = height = 0;
    }

    public synchronized Snapshot snapshot(long nowElapsedMs, long staleAfterMs) {
        updateFreshness(nowElapsedMs, staleAfterMs);
        return new Snapshot(feedId, status, generation, receivedFrames, decodedFrames,
                displayedFrames, lastDisplayedAtMs, width, height);
    }

    private boolean isActive(long trackGeneration) {
        return generation > 0L && trackGeneration == generation &&
                status != Status.CLOSED && status != Status.DENIED &&
                status != Status.DECODER_ERROR;
    }

    private static boolean isCanonical(String id) {
        return "ui".equals(id) || "wide".equals(id) ||
                "narrow".equals(id) || "driver".equals(id);
    }

    public static final class Snapshot {
        public final String feedId;
        public final Status status;
        public final long generation;
        public final long receivedFrames;
        public final long decodedFrames;
        public final long displayedFrames;
        public final long lastDisplayedAtMs;
        public final int width;
        public final int height;

        private Snapshot(String feedId, Status status, long generation,
                         long receivedFrames, long decodedFrames, long displayedFrames,
                         long lastDisplayedAtMs, int width, int height) {
            this.feedId = feedId;
            this.status = status;
            this.generation = generation;
            this.receivedFrames = receivedFrames;
            this.decodedFrames = decodedFrames;
            this.displayedFrames = displayedFrames;
            this.lastDisplayedAtMs = lastDisplayedAtMs;
            this.width = width;
            this.height = height;
        }
    }
}
