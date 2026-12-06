package com.nemesis.viewer;

public final class FeedPlaybackStateTest {
    public static void main(String[] args) {
        trackProgressRequiresTextureUpdate();
        reconnectRejectsLateCallbacks();
        feedCountersRemainIndependent();
        driverIsDeniedUntilAuthorizedAndRevokeInvalidatesFrames();
        decoderFailureAndStaleFramesAreVisible();
        canonicalIdsAreEnforced();
        System.out.println("FeedPlaybackStateTest: PASS");
    }

    private static void trackProgressRequiresTextureUpdate() {
        FeedPlaybackState state = new FeedPlaybackState("wide");
        check(!state.accessUnitReceived(0), "unregistered track rejected");
        long generation = state.beginTrack(true);
        check(state.snapshot(0, 1500).status == FeedPlaybackState.Status.WAITING, "initial status");
        check(state.accessUnitReceived(generation), "receive event");
        check(state.decoderOutputEvent(generation, 1344, 760, 100), "decoder output event");
        FeedPlaybackState.Snapshot decoded = state.snapshot(100, 1500);
        check(decoded.status == FeedPlaybackState.Status.WAITING, "decoder output is not a texture update");
        check(decoded.receivedAccessUnits == 1 && decoded.decoderOutputEvents == 1, "stage counters");
        check(state.textureUpdated(generation, 120), "texture update event");
        FeedPlaybackState.Snapshot shown = state.snapshot(120, 1500);
        check(shown.status == FeedPlaybackState.Status.RECEIVING, "texture update status");
        check(shown.width == 1344 && shown.height == 760, "display dimensions");
    }

    private static void reconnectRejectsLateCallbacks() {
        FeedPlaybackState state = new FeedPlaybackState("ui");
        long oldGeneration = state.beginTrack(true);
        long newGeneration = state.beginTrack(true);
        check(newGeneration > oldGeneration, "generation advances");
        check(!state.textureUpdated(oldGeneration, 1), "old callback rejected");
        check(!state.textureUpdated(newGeneration, 2), "texture update requires decode evidence");
        check(state.decoderOutputEvent(newGeneration, 536, 240, 1), "current decode accepted");
        check(state.textureUpdated(newGeneration, 2), "current callback accepted");
        check(!state.textureUpdated(newGeneration, 3), "duplicate texture callback rejected");
    }

    private static void feedCountersRemainIndependent() {
        FeedPlaybackState ui = new FeedPlaybackState("ui");
        FeedPlaybackState wide = new FeedPlaybackState("wide");
        FeedPlaybackState narrow = new FeedPlaybackState("narrow");
        long uiGeneration = ui.beginTrack(true);
        long wideGeneration = wide.beginTrack(true);
        long narrowGeneration = narrow.beginTrack(true);
        ui.accessUnitReceived(uiGeneration);
        ui.decoderOutputEvent(uiGeneration, 536, 240, 100);
        ui.textureUpdated(uiGeneration, 100);
        for (int i = 0; i < 3; i++) {
            wide.accessUnitReceived(wideGeneration);
            wide.decoderOutputEvent(wideGeneration, 1344, 760, 100 + i * 200);
        }
        wide.textureUpdated(wideGeneration, 650);
        check(narrow.accessUnitReceived(narrowGeneration), "independent narrow receive");
        FeedPlaybackState.Snapshot uiSnapshot = ui.snapshot(200, 1500);
        FeedPlaybackState.Snapshot wideSnapshot = wide.snapshot(700, 1500);
        FeedPlaybackState.Snapshot narrowSnapshot = narrow.snapshot(700, 1500);
        check(uiSnapshot.receivedAccessUnits == 1 && uiSnapshot.decoderOutputEvents == 1
                && uiSnapshot.textureUpdates == 1, "ui per-feed counters");
        check(wideSnapshot.receivedAccessUnits == 3 && wideSnapshot.decoderOutputEvents == 3
                && wideSnapshot.textureUpdates == 1, "wide per-feed stage counters remain independent");
        check(narrowSnapshot.receivedAccessUnits == 1 && narrowSnapshot.decoderOutputEvents == 0
                && narrowSnapshot.textureUpdates == 0, "narrow per-feed counters");
    }

    private static void driverIsDeniedUntilAuthorizedAndRevokeInvalidatesFrames() {
        FeedPlaybackState state = new FeedPlaybackState("driver");
        check(state.snapshot(0, 1500).status == FeedPlaybackState.Status.DENIED, "driver default deny");
        long denied = state.beginTrack(false);
        check(!state.accessUnitReceived(denied), "denied track has no frames");
        long authorized = state.beginTrack(true);
        check(state.decoderOutputEvent(authorized, 1344, 760, 1), "authorized decoder output");
        check(state.textureUpdated(authorized, 10), "authorized texture update");
        state.revokeAuthorization();
        check(!state.textureUpdated(authorized, 11), "revoked generation rejected");
        check(state.snapshot(11, 1500).status == FeedPlaybackState.Status.DENIED, "revoked state");
    }

    private static void decoderFailureAndStaleFramesAreVisible() {
        FeedPlaybackState state = new FeedPlaybackState("narrow");
        long generation = state.beginTrack(true);
        check(!state.decoderOutputEvent(generation, 0, 760, 0), "invalid dimensions rejected");
        check(state.snapshot(0, 1500).status == FeedPlaybackState.Status.DECODER_ERROR, "decode error state");
        generation = state.beginTrack(true);
        check(state.decoderOutputEvent(generation, 1344, 760, 100), "decoder recovered");
        check(state.textureUpdated(generation, 100), "fresh texture update");
        check(state.snapshot(1601, 1500).status == FeedPlaybackState.Status.STALE, "stale state");
        check(!state.accessUnitReceived(generation), "stale generation cannot count a late packet");
        check(!state.decoderOutputEvent(generation, 1344, 760, 1602), "stale generation cannot revive on decode");
        check(!state.textureUpdated(generation, 1602), "stale generation cannot report texture update");
        generation = state.beginTrack(true);
        check(state.accessUnitReceived(generation), "reconnect starts a fresh generation");

        FeedPlaybackState surfaceStalled = new FeedPlaybackState("wide");
        long stalledGeneration = surfaceStalled.beginTrack(true);
        check(surfaceStalled.accessUnitReceived(stalledGeneration), "stalled surface received AU");
        check(surfaceStalled.decoderOutputEvent(stalledGeneration, 1344, 760, 100), "stalled surface decoded");
        check(surfaceStalled.decoderOutputEvent(stalledGeneration, 1344, 760, 600), "continued decoder output");
        check(surfaceStalled.decoderOutputEvent(stalledGeneration, 1344, 760, 1100), "continued decoder output");
        check(surfaceStalled.snapshot(1601, 1500).status == FeedPlaybackState.Status.STALE,
                "continuous decoder output without a texture update becomes stale");
        check(!surfaceStalled.textureUpdated(stalledGeneration, 1602),
                "late texture callback cannot revive a stale surface");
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
