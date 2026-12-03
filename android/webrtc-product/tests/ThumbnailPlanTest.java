package com.nemesis.viewer.diagnostic;

import java.util.Arrays;
import java.util.Collections;

public final class ThumbnailPlanTest {
    public static void main(String[] args) {
        for (String primary : FeedSelectorModel.FEEDS) {
            check(ThumbnailPlan.subscriptions(primary, true, false).equals(Collections.singletonList(primary)),
                    "single decoder default for " + primary);
            check(ThumbnailPlan.subscriptions(primary, true, true).size() == ThumbnailPlan.MAX_DECODERS,
                    "three decoder cap for " + primary);
            check(ThumbnailPlan.subscriptions(primary, true, true).get(0).equals(primary),
                    "primary remains first");
            check(ThumbnailPlan.subscriptions(primary, false, true).isEmpty(), "background closes all feeds");
            check(ThumbnailPlan.acceptsFrame(primary, primary, true, false), "focused frame accepted");
            for (String other : FeedSelectorModel.FEEDS) {
                if (!other.equals(primary)) {
                    check(!ThumbnailPlan.acceptsFrame(other, primary, true, false), "secondary denied by default");
                    check(ThumbnailPlan.acceptsFrame(other, primary, true, true), "visible secondary allowed when capable");
                    check(!ThumbnailPlan.acceptsFrame(other, primary, false, true), "background frame denied");
                }
            }
        }
        for (String forbidden : Arrays.asList("driver", "unknown")) {
            try {
                ThumbnailPlan.subscriptions(forbidden, true, true);
                throw new AssertionError("accepted unavailable feed " + forbidden);
            } catch (IllegalArgumentException expected) { }
        }
        testSingleLeaseSwitchWaitsForSurfaceRelease();
        testMultiLeaseCapAndDuplicates();
        testStartupPacesOnlyNewThumbnails();
        check(ThumbnailPlan.subscriptions("wide", true, true).equals(Arrays.asList("wide", "ui", "narrow")),
                "moving Wide to primary preserves canonical thumbnail order");
        check(Arrays.equals(ProductConnection.fit(120, 64, 536, 240), new int[]{120, 53}),
                "wide UI is letterboxed in the thumbnail");
        check(Arrays.equals(ProductConnection.fit(120, 64, 1344, 760), new int[]{113, 64}),
                "road video is pillarboxed in the thumbnail");
        testUnsupportedLeaseFeeds();
        System.out.println("ThumbnailPlanTest: PASS");
    }

    private static void testSingleLeaseSwitchWaitsForSurfaceRelease() {
        ThumbnailPlan.Leases leases = new ThumbnailPlan.Leases();
        check(leases.available("ui", false), "initial single slot available");
        check(leases.acquire("ui", false), "acquire initial primary");
        check(!leases.acquire("ui", false), "duplicate acquisition rejected");
        // A focus switch must not free a decoder while its old Surface target
        // is still alive. The owner releases only after Surface detachment.
        check(!leases.available("wide", false), "retired target still consumes single slot");
        check(!leases.acquire("wide", false), "switch waits for actual target release");
        leases.release("ui");
        check(leases.available("wide", false), "slot available after actual release");
        check(leases.acquire("wide", false), "new primary acquired after release");
        check(!leases.available("ui", false), "new target consumes single slot");
    }

    private static void testMultiLeaseCapAndDuplicates() {
        ThumbnailPlan.Leases leases = new ThumbnailPlan.Leases();
        check(leases.acquire("ui", true), "multi primary acquired");
        check(leases.acquire("wide", true), "first secondary acquired");
        check(!leases.acquire("wide", true), "same feed cannot be leased twice");
        check(leases.acquire("narrow", true), "second secondary acquired");
        check(!leases.available("ui", true), "leased feed unavailable");
        check(!leases.available("ui", false), "single profile cannot fit current leases");
        check(!leases.acquire("ui", true), "fourth lease rejected");
        leases.release("wide");
        check(leases.available("wide", true), "released secondary slot available");
        check(leases.acquire("wide", true), "released secondary can be reacquired");
        check(!leases.acquire("ui", true), "reacquire cannot exceed cap");
    }

    private static void testUnsupportedLeaseFeeds() {
        ThumbnailPlan.Leases leases = new ThumbnailPlan.Leases();
        for (String forbidden : Arrays.asList("driver", "unknown", "")) {
            check(!leases.available(forbidden, true), "unsupported feed unavailable: " + forbidden);
            check(!leases.acquire(forbidden, true), "unsupported feed denied: " + forbidden);
        }
        check(leases.acquire("ui", false), "denied feeds consume no lease slots");
        leases.release("driver");
        check(!leases.acquire("wide", false), "unsupported release does not free a valid lease");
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

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
