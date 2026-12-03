package com.nemesis.viewer;

public final class FeedPlaybackStateTest {
    public static void main(String[] args) {
        trackProgressRequiresDisplay();
        reconnectRejectsLateCallbacks();
        driverIsDeniedUntilAuthorizedAndRevokeInvalidatesFrames();
        decoderFailureAndStaleFramesAreVisible();
        canonicalIdsAreEnforced();
        System.out.println("FeedPlaybackStateTest: PASS");
    }

    private static void trackProgressRequiresDisplay() {
        FeedPlaybackState state = new FeedPlaybackState("wide");
        check(!state.frameReceived(0), "unregistered track rejected");
        long generation = state.beginTrack(true);
        check(state.snapshot(0, 1500).status == FeedPlaybackState.Status.WAITING, "initial status");
        check(state.frameReceived(generation), "receive event");
        check(state.frameDecoded(generation, 1344, 760), "decode event");
        FeedPlaybackState.Snapshot decoded = state.snapshot(100, 1500);
        check(decoded.status == FeedPlaybackState.Status.WAITING, "decode is not display");
        check(decoded.receivedFrames == 1 && decoded.decodedFrames == 1, "stage counters");
        check(state.frameDisplayed(generation, 120), "display event");
        FeedPlaybackState.Snapshot shown = state.snapshot(120, 1500);
        check(shown.status == FeedPlaybackState.Status.RECEIVING, "display status");
        check(shown.width == 1344 && shown.height == 760, "display dimensions");
    }

    private static void reconnectRejectsLateCallbacks() {
        FeedPlaybackState state = new FeedPlaybackState("ui");
        long oldGeneration = state.beginTrack(true);
        long newGeneration = state.beginTrack(true);
        check(newGeneration > oldGeneration, "generation advances");
        check(!state.frameDisplayed(oldGeneration, 1), "old callback rejected");
        check(!state.frameDisplayed(newGeneration, 2), "presentation requires decode evidence");
        check(state.frameDecoded(newGeneration, 536, 240), "current decode accepted");
        check(state.frameDisplayed(newGeneration, 2), "current callback accepted");
        check(!state.frameDisplayed(newGeneration, 3), "duplicate presentation rejected");
    }

    private static void driverIsDeniedUntilAuthorizedAndRevokeInvalidatesFrames() {
        FeedPlaybackState state = new FeedPlaybackState("driver");
        check(state.snapshot(0, 1500).status == FeedPlaybackState.Status.DENIED, "driver default deny");
        long denied = state.beginTrack(false);
        check(!state.frameReceived(denied), "denied track has no frames");
        long authorized = state.beginTrack(true);
        check(state.frameDecoded(authorized, 1344, 760), "authorized decode");
        check(state.frameDisplayed(authorized, 10), "authorized display");
        state.revokeAuthorization();
        check(!state.frameDisplayed(authorized, 11), "revoked generation rejected");
        check(state.snapshot(11, 1500).status == FeedPlaybackState.Status.DENIED, "revoked state");
    }

    private static void decoderFailureAndStaleFramesAreVisible() {
        FeedPlaybackState state = new FeedPlaybackState("narrow");
        long generation = state.beginTrack(true);
        check(!state.frameDecoded(generation, 0, 760), "invalid dimensions rejected");
        check(state.snapshot(0, 1500).status == FeedPlaybackState.Status.DECODER_ERROR, "decode error state");
        generation = state.beginTrack(true);
        check(state.frameDecoded(generation, 1344, 760), "decoder recovered");
        check(state.frameDisplayed(generation, 100), "fresh frame");
        check(state.snapshot(1601, 1500).status == FeedPlaybackState.Status.STALE, "stale state");
    }

    private static void canonicalIdsAreEnforced() {
        try {
            new FeedPlaybackState("cabin");
            throw new AssertionError("unknown feed accepted");
        } catch (IllegalArgumentException expected) {
            // expected
        }
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
