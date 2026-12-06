package com.nemesis.viewer.diagnostic;

public final class EndpointRecoveryTest {
    public static void main(String[] args) {
        oldEndpointLossAutoRecoversOnlyAfterTlsIdentityVerification();
        routeLossAndStaleCallbacksAreRejected();
        retriesAreBoundedAndFreshFramesResetTheBudget();
        System.out.println("EndpointRecoveryTest: PASS");
    }

    private static void oldEndpointLossAutoRecoversOnlyAfterTlsIdentityVerification() {
        EndpointRecovery recovery = new EndpointRecovery();
        EndpointRecovery.Attempt attempt = recovery.begin();
        check(attempt != null, "first bounded recovery attempt starts");
        EndpointRecovery.Suggestion suggestion = recovery.complete(attempt, "192.168.25.43",
                "192.168.25.44", 8769, "wlan0", true, true);
        check(suggestion != null && recovery.isCurrent(suggestion), "same-route, TLS-verified address is recoverable");
        check(recovery.accept(suggestion), "verified suggestion is consumed for automatic reconnect");
        check(!recovery.isCurrent(suggestion), "accepted suggestion cannot be replayed");
        EndpointRecovery.Attempt failedReconnect = recovery.begin();
        check(failedReconnect != null, "transient first reconnect failure may use remaining bounded retry");
        recovery.complete(failedReconnect, "192.168.25.44", null, 0, "wlan0", true, false);
        EndpointRecovery.Attempt finalRetry = recovery.begin();
        check(finalRetry != null, "last bounded discovery cycle remains available");
        recovery.complete(finalRetry, "192.168.25.44", null, 0, "wlan0", true, false);
        check(recovery.begin() == null, "accepted address cannot reset or exceed the retry budget");
    }

    private static void routeLossAndStaleCallbacksAreRejected() {
        EndpointRecovery recovery = new EndpointRecovery();
        EndpointRecovery.Attempt attempt = recovery.begin();
        check(recovery.complete(attempt, "192.168.25.43", "192.168.25.44", 8769,
                "wlan0", false, true) == null, "reply outside selected route is not suggested");
        EndpointRecovery.Attempt publicHint = recovery.begin();
        check(recovery.complete(publicHint, "192.168.25.43", "8.8.8.8", 8769,
                "wlan0", true, true) == null, "non-private address can never be suggested");
        recovery.onFrame();
        EndpointRecovery.Attempt untrusted = recovery.begin();
        check(recovery.rejectIdentity(untrusted), "current changed certificate exhausts only its own generation");
        check(recovery.begin() == null, "untrusted candidate is terminal until fresh playback");
        recovery.onFrame();
        EndpointRecovery.Attempt stale = recovery.begin();
        recovery.cancel();
        check(recovery.complete(stale, "192.168.25.43", "192.168.25.44", 8769,
                "wlan0", true, true) == null, "cancelled activity rejects late discovery callback");
        EndpointRecovery.Attempt replacement = recovery.begin();
        check(replacement != null, "replacement generation can start after cancellation");
        check(!recovery.rejectIdentity(stale), "stale certificate result cannot exhaust replacement generation");
        check(recovery.inFlight(), "replacement discovery remains active after stale rejection");
        check(recovery.complete(replacement, "192.168.25.43", "192.168.25.44", 8769,
                "wlan0", true, true) != null, "current verified replacement can complete");
    }

    private static void retriesAreBoundedAndFreshFramesResetTheBudget() {
        EndpointRecovery recovery = new EndpointRecovery();
        for (int i = 0; i < EndpointRecovery.MAX_DISCOVERY_CYCLES; i++) {
            EndpointRecovery.Attempt attempt = recovery.begin();
            check(attempt != null, "bounded cycle starts");
            check(recovery.complete(attempt, "192.168.25.43", null, 0, "wlan0", true, false) == null,
                    "empty discovery leaves enrolled endpoint unchanged");
        }
        check(recovery.begin() == null, "recovery stops after the bounded cycle limit");
        recovery.onFrame();
        check(recovery.begin() != null, "a fresh frame starts a new recovery window");
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
