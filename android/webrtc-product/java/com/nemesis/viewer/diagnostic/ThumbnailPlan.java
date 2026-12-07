package com.nemesis.viewer.diagnostic;

import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;

/** Bounded product subscription plan. Additional public feeds require explicit UI opt-in. */
final class ThumbnailPlan {
    static final int MAX_DECODERS = 3;
    static final int MAX_SECONDARIES = 2;

    static List<String> subscriptions(String primary, boolean visible) {
        if (!FeedSelectorModel.supports(primary)) throw new IllegalArgumentException("Feed unavailable");
        if (!visible) return Collections.emptyList();
        List<String> result = new ArrayList<>(MAX_DECODERS);
        result.add(primary);
        for (String feed : FeedSelectorModel.FEEDS) {
            if (!feed.equals(primary) && result.size() <= MAX_SECONDARIES) result.add(feed);
        }
        if (result.size() > MAX_DECODERS) throw new IllegalStateException("decoder budget exceeded");
        return Collections.unmodifiableList(result);
    }

    static boolean acceptsFrame(String feed, String primary, boolean visible) {
        return subscriptions(primary, visible).contains(feed);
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

    /** Main-thread retry state for decoders whose output stops reaching the Surface. */
    static final class FreshnessRecovery {
        private int failures;
        private long retryAtUptimeMs;

        long delay(long nowUptimeMs) {
            return Math.max(0L, retryAtUptimeMs - nowUptimeMs);
        }

        long failed(long nowUptimeMs) {
            long delay = Math.min(250L << Math.min(failures, 7), 32_000L);
            failures = Math.min(failures + 1, 7);
            retryAtUptimeMs = nowUptimeMs + delay;
            return delay;
        }

        void recovered() {
            failures = 0;
            retryAtUptimeMs = 0L;
        }
    }

    /**
     * Main-thread deadline for the next reconcile wake. A later feed retry
     * must not postpone an earlier feed's already scheduled retry.
     */
    static final class RetryWake {
        private long deadlineUptimeMs;

        boolean schedule(long nowUptimeMs, long delayMs) {
            if (nowUptimeMs < 0 || delayMs <= 0) {
                throw new IllegalArgumentException("retry deadline must be positive");
            }
            long candidate = nowUptimeMs > Long.MAX_VALUE - delayMs
                    ? Long.MAX_VALUE : nowUptimeMs + delayMs;
            if (deadlineUptimeMs != 0 && deadlineUptimeMs <= candidate) return false;
            deadlineUptimeMs = candidate;
            return true;
        }

        long deadlineUptimeMs() { return deadlineUptimeMs; }

        void clear() { deadlineUptimeMs = 0; }
    }

    enum RetryAction { MOUNT, DEFER_FEED, WAIT_FOR_STARTUP }

    static RetryAction retryAction(long startupDelayMs, long feedRetryDelayMs) {
        if (startupDelayMs < 0 || feedRetryDelayMs < 0) {
            throw new IllegalArgumentException("retry delays cannot be negative");
        }
        if (startupDelayMs > 0) return RetryAction.WAIT_FOR_STARTUP;
        if (feedRetryDelayMs > 0) return RetryAction.DEFER_FEED;
        return RetryAction.MOUNT;
    }

    /**
     * Tracks decoder/Surface ownership across Activities. Call only from the
     * main thread. A feed remains leased after it is no longer
     * selected until its Surface target has actually been released and the
     * owner calls {@link #release(String)}.
     */
    static final class Leases {
        private final Set<String> held = new LinkedHashSet<>();

        boolean acquire(String feed) {
            if (!FeedSelectorModel.supports(feed) || held.contains(feed)) return false;
            if (held.size() >= MAX_DECODERS) return false;
            held.add(feed);
            return true;
        }

        void release(String feed) {
            if (FeedSelectorModel.supports(feed)) held.remove(feed);
        }

        boolean available(String feed) {
            if (!FeedSelectorModel.supports(feed) || held.contains(feed)) return false;
            return held.size() < MAX_DECODERS;
        }
    }

    private ThumbnailPlan() { }
}
