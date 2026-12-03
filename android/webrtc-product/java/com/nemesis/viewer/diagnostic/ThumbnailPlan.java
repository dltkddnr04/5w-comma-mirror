package com.nemesis.viewer.diagnostic;

import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;

/** Bounded subscription plan. Multi-feed stays disabled until decoder capability is proven. */
final class ThumbnailPlan {
    static final int MAX_DECODERS = 3;
    static final int MAX_SECONDARIES = 2;

    static List<String> subscriptions(String primary, boolean visible, boolean multiDecoderCapable) {
        if (!FeedSelectorModel.supports(primary)) throw new IllegalArgumentException("Feed unavailable");
        if (!visible) return Collections.emptyList();
        // The product currently verifies one Surface decoder only. Never infer
        // simultaneous decoder support from the number of H.264 tracks offered.
        if (!multiDecoderCapable) return Collections.singletonList(primary);
        List<String> result = new ArrayList<>(MAX_DECODERS);
        result.add(primary);
        for (String feed : FeedSelectorModel.FEEDS) {
            if (!feed.equals(primary) && result.size() <= MAX_SECONDARIES) result.add(feed);
        }
        if (result.size() > MAX_DECODERS) throw new IllegalStateException("decoder budget exceeded");
        return Collections.unmodifiableList(result);
    }

    static boolean acceptsFrame(String feed, String primary, boolean visible, boolean capable) {
        return subscriptions(primary, visible, capable).contains(feed);
    }

    /**
     * Main thread only. Give the primary a bounded head start and stagger newly
     * mounted thumbnails. Existing sessions keep running through a focus switch.
     */
    static final class Startup {
        static final long PRIMARY_HEAD_START_MS = 2_500;
        static final long THUMBNAIL_SPACING_MS = 750;
        private long primaryStarted;
        private long nextThumbnail;
        private boolean primaryReady;
        private boolean primaryRejected;

        void primaryStarted(long now) {
            primaryStarted = now;
            primaryReady = false;
            primaryRejected = false;
        }

        void primaryReady() {
            primaryReady = true;
        }

        void primaryRejected() {
            primaryRejected = true;
        }

        boolean admitsThumbnails() {
            return !primaryRejected;
        }

        long delay(long now) {
            long primaryDeadline = primaryReady ? now : primaryStarted + PRIMARY_HEAD_START_MS;
            return Math.max(0, Math.max(primaryDeadline, nextThumbnail) - now);
        }

        void thumbnailMounted(long now) {
            nextThumbnail = now + THUMBNAIL_SPACING_MS;
        }
    }

    /**
     * Tracks decoder/Surface ownership across Activities. Call only from the
     * main thread. A feed remains leased after it is no longer
     * selected until its Surface target has actually been released and the
     * owner calls {@link #release(String)}.
     */
    static final class Leases {
        private final Set<String> held = new LinkedHashSet<>();

        boolean acquire(String feed, boolean multi) {
            if (!FeedSelectorModel.supports(feed) || held.contains(feed)) return false;
            int limit = multi ? MAX_DECODERS : 1;
            if (held.size() >= limit) return false;
            held.add(feed);
            return true;
        }

        void release(String feed) {
            if (FeedSelectorModel.supports(feed)) held.remove(feed);
        }

        boolean available(String feed, boolean multi) {
            if (!FeedSelectorModel.supports(feed) || held.contains(feed)) return false;
            return held.size() < (multi ? MAX_DECODERS : 1);
        }
    }

    private ThumbnailPlan() { }
}
