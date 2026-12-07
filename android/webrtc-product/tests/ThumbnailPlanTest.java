package com.nemesis.viewer.diagnostic;

import java.util.Arrays;
import java.util.Collections;

public final class ThumbnailPlanTest {
    public static void main(String[] args) {
        for (String primary : FeedSelectorModel.FEEDS) {
            check(ThumbnailPlan.subscriptions(primary, false).isEmpty(), "background closes all feeds");
            check(ThumbnailPlan.subscriptions(primary, true).size() == ThumbnailPlan.MAX_DECODERS,
                    "explicit product opt-in plans all public feeds within the hard cap");
            check(ThumbnailPlan.subscriptions(primary, true).get(0).equals(primary),
                    "primary remains first");
            check(ThumbnailPlan.acceptsFrame(primary, primary, true), "focused frame accepted");
            for (String other : FeedSelectorModel.FEEDS) {
                if (!other.equals(primary)) {
                    check(!ThumbnailPlan.acceptsFrame(other, primary, false), "secondary denied until user opt-in");
                    check(ThumbnailPlan.acceptsFrame(other, primary, true), "visible secondary may be requested");
                    check(!ThumbnailPlan.acceptsFrame(other, primary, false), "background frame denied");
                }
            }
        }
        for (String forbidden : Arrays.asList("driver", "unknown")) {
            try {
                ThumbnailPlan.subscriptions(forbidden, true);
                throw new AssertionError("accepted unavailable feed " + forbidden);
            } catch (IllegalArgumentException expected) { }
        }
        testDefaultSingleViewAndExplicitPublicPlan();
        testMultiLeaseCapAndDuplicates();
        testStartupPacesOnlyNewThumbnails();
        testSurfaceRecoveryBackoff();
        testEarlierRetryWakeIsNeverMovedLater();
        testRetryDecisionPreservesStartupAndPerFeedScheduling();
        check(ThumbnailPlan.subscriptions("wide", true).equals(Arrays.asList("wide", "ui", "narrow")),
                "moving Wide to primary preserves canonical thumbnail order");
        check(Arrays.equals(ProductConnection.fit(120, 64, 536, 240), new int[]{120, 53}),
                "wide UI is letterboxed in the thumbnail");
        check(Arrays.equals(ProductConnection.fit(120, 64, 1344, 760), new int[]{113, 64}),
                "road video is pillarboxed in the thumbnail");
        testUnsupportedLeaseFeeds();
        System.out.println("ThumbnailPlanTest: PASS");
    }

    private static void testDefaultSingleViewAndExplicitPublicPlan() {
        ThumbnailPlan.Leases leases = new ThumbnailPlan.Leases();
        check(ThumbnailPlan.subscriptions("ui", false).isEmpty(),
                "normal product launch keeps secondary demand off");
        check(ThumbnailPlan.subscriptions("ui", true).equals(Arrays.asList("ui", "wide", "narrow")),
                "the user-facing opt-in plans three public sessions");
        check(leases.available("ui") && leases.acquire("ui"), "initial primary lease acquired");
        check(!leases.acquire("ui"), "duplicate acquisition rejected");
        check(leases.acquire("wide"), "explicitly requested wide gets its own lease");
        check(leases.acquire("narrow"), "explicitly requested narrow gets its own lease");
        check(!leases.acquire("driver"), "Driver never receives a lease");
        check(!leases.available("ui") && !leases.acquire("ui"), "hard cap rejects fourth decoder");
        // The owner releases only after its Surface has detached.
        leases.release("wide");
        check(leases.available("wide") && leases.acquire("wide"), "released tile can be reacquired");
        check(!leases.acquire("ui"), "reacquisition cannot exceed the hard cap");
    }

    private static void testMultiLeaseCapAndDuplicates() {
        ThumbnailPlan.Leases leases = new ThumbnailPlan.Leases();
        check(leases.acquire("ui"), "primary acquired");
        check(leases.acquire("wide"), "first secondary acquired");
        check(!leases.acquire("wide"), "same feed cannot be leased twice");
        check(leases.acquire("narrow"), "second secondary acquired");
        check(!leases.available("ui"), "leased feed unavailable");
        check(!leases.acquire("ui"), "fourth lease rejected");
        leases.release("wide");
        check(leases.available("wide"), "released secondary slot available");
        check(leases.acquire("wide"), "released secondary can be reacquired");
        check(!leases.acquire("ui"), "reacquire cannot exceed cap");
    }

    private static void testUnsupportedLeaseFeeds() {
        ThumbnailPlan.Leases leases = new ThumbnailPlan.Leases();
        for (String forbidden : Arrays.asList("driver", "unknown", "")) {
            check(!leases.available(forbidden), "unsupported feed unavailable: " + forbidden);
            check(!leases.acquire(forbidden), "unsupported feed denied: " + forbidden);
        }
        check(leases.acquire("ui"), "denied feeds consume no lease slots");
        leases.release("driver");
        check(leases.acquire("wide"), "unsupported release does not consume the bounded public slot");
    }

    private static void testStartupPacesOnlyNewThumbnails() {
        ThumbnailPlan.Startup startup = new ThumbnailPlan.Startup();
        startup.primaryStarted(100);
        check(startup.delay(200) == 2_400, "primary gets a head start");
        check(startup.delay(2_600) == 0, "slow primary cannot block thumbnails indefinitely");
        startup.primaryReady();
        check(startup.delay(350) == 0, "first frame permits the first thumbnail");
        startup.thumbnailMounted(350);
        check(startup.delay(351) == 749, "second thumbnail cannot mount in the same burst");
        check(startup.delay(1_100) == 0, "spacing expires without another frame");

        startup.primaryStarted(500);
        startup.primaryReady();
        check(startup.delay(600) == 500, "a primary switch does not erase thumbnail spacing");
        startup.primaryRejected();
        check(!startup.admitsThumbnails(), "enrollment rejection prevents further tile startup");
        startup.primaryStarted(1_500);
        check(startup.admitsThumbnails() && startup.delay(1_500) == 2_500,
                "a replacement primary starts with its own bounded head start");
    }

    private static void testSurfaceRecoveryBackoff() {
        ThumbnailPlan.FreshnessRecovery recovery = new ThumbnailPlan.FreshnessRecovery();
        long now = 1_000;
        long expected = 250;
        for (int i = 0; i < 10; i++) {
            long delay = recovery.failed(now);
            check(delay == expected, "surface retry delay is bounded and exponential");
            check(recovery.delay(now) == delay, "retry gate retains its deadline");
            now += delay;
            check(recovery.delay(now) == 0, "retry gate opens at its deadline");
            expected = Math.min(expected * 2, 32_000);
        }
        recovery.recovered();
        check(recovery.delay(now) == 0 && recovery.failed(now) == 250,
                "a fresh texture update resets recovery backoff");
    }

    private static void testEarlierRetryWakeIsNeverMovedLater() {
        ThumbnailPlan.RetryWake wake = new ThumbnailPlan.RetryWake();
        check(wake.schedule(100, 1_000) && wake.deadlineUptimeMs() == 1_100,
                "first feed schedules its retry deadline");
        check(!wake.schedule(150, 5_000) && wake.deadlineUptimeMs() == 1_100,
                "a later feed or repeated reconcile cannot postpone the pending wake");
        check(wake.schedule(200, 300) && wake.deadlineUptimeMs() == 500,
                "a newly discovered earlier retry replaces the later wake");
        wake.clear();
        check(wake.deadlineUptimeMs() == 0 && wake.schedule(400, 250)
                        && wake.deadlineUptimeMs() == 650,
                "explicit lifecycle cancellation allows a fresh retry schedule");
    }

    private static void testRetryDecisionPreservesStartupAndPerFeedScheduling() {
        check(ThumbnailPlan.retryAction(250, 0) == ThumbnailPlan.RetryAction.WAIT_FOR_STARTUP,
                "global startup pacing waits before mounting any thumbnail");
        check(ThumbnailPlan.retryAction(0, 1_000) == ThumbnailPlan.RetryAction.DEFER_FEED,
                "a local recovery deadline defers only its own feed");
        check(ThumbnailPlan.retryAction(0, 0) == ThumbnailPlan.RetryAction.MOUNT,
                "a ready feed can mount during another feed's local cooldown");
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
