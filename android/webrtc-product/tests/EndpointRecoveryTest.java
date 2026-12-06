package com.nemesis.viewer.diagnostic;

public final class EndpointRecoveryTest {
    public static void main(String[] args) {
        oldEndpointLossProducesExplicitSuggestionAndAcceptsOnlyCurrentAttempt();
        routeLossAndStaleCallbacksAreRejected();
        retriesAreBoundedAndFreshFramesResetTheBudget();
        System.out.println("EndpointRecoveryTest: PASS");
    }

    private static void oldEndpointLossProducesExplicitSuggestionAndAcceptsOnlyCurrentAttempt() {
        EndpointRecovery recovery = new EndpointRecovery();
        EndpointRecovery.Attempt attempt = recovery.begin();
        check(attempt != null, "first bounded recovery attempt starts");
        EndpointRecovery.Suggestion suggestion = recovery.complete(attempt, "192.168.25.43",
                "192.168.25.44", 8769, "wlan0", true);
        check(suggestion != null && recovery.isCurrent(suggestion), "same-route new address is only a pending suggestion");
        check(!recovery.accept(null), "missing user acceptance rejected");
        check(recovery.accept(suggestion), "explicit acceptance consumes current suggestion");
        check(!recovery.isCurrent(suggestion), "accepted suggestion cannot be replayed");
    }

    private static void routeLossAndStaleCallbacksAreRejected() {
        EndpointRecovery recovery = new EndpointRecovery();
        EndpointRecovery.Attempt attempt = recovery.begin();
        check(recovery.complete(attempt, "192.168.25.43", "192.168.25.44", 8769,
                "wlan0", false) == null, "reply outside selected route is not suggested");
        EndpointRecovery.Attempt publicHint = recovery.begin();
        check(recovery.complete(publicHint, "192.168.25.43", "8.8.8.8", 8769,
                "wlan0", true) == null, "non-private address can never be suggested");
        EndpointRecovery.Attempt stale = recovery.begin();
        recovery.cancel();
        check(recovery.complete(stale, "192.168.25.43", "192.168.25.44", 8769,
                "wlan0", true) == null, "cancelled activity rejects late discovery callback");
    }

    private static void retriesAreBoundedAndFreshFramesResetTheBudget() {
        EndpointRecovery recovery = new EndpointRecovery();
        for (int i = 0; i < EndpointRecovery.MAX_DISCOVERY_CYCLES; i++) {
            EndpointRecovery.Attempt attempt = recovery.begin();
            check(attempt != null, "bounded cycle starts");
            check(recovery.complete(attempt, "192.168.25.43", null, 0, "wlan0", true) == null,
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
