package com.nemesis.viewer;

/**
 * Android-framework-free lifecycle and freshness contract for one negotiated
 * WebRTC feed. Access-unit, decoder-output, and TextureView events are counted
 * separately; their independent counters are not frame-ID correlations.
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
    private long receivedAccessUnits;
    private long decoderOutputEvents;
    private long textureUpdates;
    private long lastDecodedAtMs;
    private long lastTextureUpdateAtMs;
    private long pendingPresentationSinceMs;
    private boolean presentationPending;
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
        receivedAccessUnits = decoderOutputEvents = textureUpdates = 0L;
        lastDecodedAtMs = lastTextureUpdateAtMs = pendingPresentationSinceMs = 0L;
        presentationPending = false;
        width = height = 0;
        if (privateFeed && !authorized) {
            status = Status.DENIED;
        } else {
            status = Status.WAITING;
        }
        return generation;
    }

    public synchronized boolean accessUnitReceived(long trackGeneration) {
        if (!isActive(trackGeneration)) return false;
        receivedAccessUnits++;
        return true;
    }

    public synchronized boolean decoderOutputEvent(long trackGeneration, int frameWidth,
                                                    int frameHeight, long nowElapsedMs) {
        if (!isActive(trackGeneration)) return false;
        if (frameWidth <= 0 || frameHeight <= 0 || nowElapsedMs < lastDecodedAtMs) {
            status = Status.DECODER_ERROR;
            return false;
        }
        if (!presentationPending) pendingPresentationSinceMs = nowElapsedMs;
        presentationPending = true;
        width = frameWidth;
        height = frameHeight;
        lastDecodedAtMs = nowElapsedMs;
        decoderOutputEvents++;
        return true;
    }

    public synchronized boolean textureUpdated(long trackGeneration, long nowElapsedMs) {
        if (!isActive(trackGeneration) || !presentationPending ||
                nowElapsedMs < lastTextureUpdateAtMs || nowElapsedMs < lastDecodedAtMs) return false;
        textureUpdates++;
        lastTextureUpdateAtMs = nowElapsedMs;
        presentationPending = false;
        pendingPresentationSinceMs = 0L;
        status = Status.RECEIVING;
        return true;
    }

    public synchronized void updateFreshness(long nowElapsedMs, long staleAfterMs) {
        boolean decodedButNotPresented = presentationPending && staleAfterMs >= 0L
                && nowElapsedMs >= pendingPresentationSinceMs
                && nowElapsedMs - pendingPresentationSinceMs > staleAfterMs;
        boolean presentedButStalled = status == Status.RECEIVING && staleAfterMs >= 0L
                && nowElapsedMs >= lastTextureUpdateAtMs
                && nowElapsedMs - lastTextureUpdateAtMs > staleAfterMs;
        if (decodedButNotPresented || presentedButStalled) {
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
        lastDecodedAtMs = lastTextureUpdateAtMs = pendingPresentationSinceMs = 0L;
        presentationPending = false;
        width = height = 0;
    }

    public synchronized void revokeAuthorization() {
        if (!privateFeed) return;
        generation++;
        status = Status.DENIED;
        receivedAccessUnits = decoderOutputEvents = textureUpdates = 0L;
        lastDecodedAtMs = lastTextureUpdateAtMs = pendingPresentationSinceMs = 0L;
        presentationPending = false;
        width = height = 0;
    }

    public synchronized Snapshot snapshot(long nowElapsedMs, long staleAfterMs) {
        updateFreshness(nowElapsedMs, staleAfterMs);
        return new Snapshot(feedId, status, generation, receivedAccessUnits, decoderOutputEvents,
                textureUpdates, lastDecodedAtMs, lastTextureUpdateAtMs, width, height);
    }

    private boolean isActive(long trackGeneration) {
        return generation > 0L && trackGeneration == generation &&
                status != Status.CLOSED && status != Status.DENIED &&
                status != Status.DECODER_ERROR && status != Status.STALE;
    }

    private static boolean isCanonical(String id) {
        return "ui".equals(id) || "wide".equals(id) ||
                "narrow".equals(id) || "driver".equals(id);
    }

    public static final class Snapshot {
        public final String feedId;
        public final Status status;
        public final long generation;
        public final long receivedAccessUnits;
        public final long decoderOutputEvents;
        public final long textureUpdates;
        public final long lastDecodedAtMs;
        public final long lastTextureUpdateAtMs;
        public final int width;
        public final int height;

        private Snapshot(String feedId, Status status, long generation,
                         long receivedAccessUnits, long decoderOutputEvents, long textureUpdates,
                         long lastDecodedAtMs, long lastTextureUpdateAtMs, int width, int height) {
            this.feedId = feedId;
            this.status = status;
            this.generation = generation;
            this.receivedAccessUnits = receivedAccessUnits;
            this.decoderOutputEvents = decoderOutputEvents;
            this.textureUpdates = textureUpdates;
            this.lastDecodedAtMs = lastDecodedAtMs;
            this.lastTextureUpdateAtMs = lastTextureUpdateAtMs;
            this.width = width;
            this.height = height;
        }
    }
}
