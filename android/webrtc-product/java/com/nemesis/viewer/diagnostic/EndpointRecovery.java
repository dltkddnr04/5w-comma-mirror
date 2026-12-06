package com.nemesis.viewer.diagnostic;

import com.nemesis.viewer.Discovery;

/** Bounded, generation-scoped address recovery for one enrolled viewer session. */
final class EndpointRecovery {
    static final int MAX_DISCOVERY_CYCLES = 3;

    static final class Attempt {
        final long generation;
        final Discovery.Cancellation cancellation = new Discovery.Cancellation();
        private Attempt(long generation) { this.generation = generation; }
    }

    static final class Suggestion {
        final long generation;
        final String host;
        final int port;
        final String routeInterface;
        private Suggestion(long generation, String host, int port, String routeInterface) {
            this.generation = generation;
            this.host = host;
            this.port = port;
            this.routeInterface = routeInterface;
        }
    }

    private long generation;
    private int cycles;
    private Attempt active;
    private Suggestion pending;

    synchronized Attempt begin() {
        if (active != null || pending != null || cycles >= MAX_DISCOVERY_CYCLES) return null;
        cycles++;
        active = new Attempt(++generation);
        return active;
    }

    synchronized Suggestion complete(Attempt attempt, String oldHost, String suggestedHost, int port,
                                     String routeInterface, boolean sameSelectedRoute, boolean identityVerified) {
        if (attempt == null || active != attempt) return null;
        active = null;
        if (!identityVerified || suggestedHost == null || routeInterface == null || routeInterface.isEmpty() || !sameSelectedRoute ||
                oldHost == null || oldHost.equals(suggestedHost) || port != Discovery.SECURE_HTTPS_PORT) return null;
        try { ProductConnection.endpoint(suggestedHost, Integer.toString(port)); }
        catch (IllegalArgumentException invalid) { return null; }
        pending = new Suggestion(attempt.generation, suggestedHost, port, routeInterface);
        return pending;
    }

    synchronized boolean isCurrent(Suggestion suggestion) {
        return suggestion != null && pending == suggestion && suggestion.generation == generation;
    }

    synchronized boolean accept(Suggestion suggestion) {
        if (!isCurrent(suggestion)) return false;
        pending = null;
        generation++;
        return true;
    }

    synchronized void dismiss(Suggestion suggestion) {
        if (isCurrent(suggestion)) {
            pending = null;
            generation++;
        }
    }

    synchronized boolean rejectIdentity(Attempt attempt) {
        if (attempt == null || active != attempt) return false;
        active = null;
        attempt.cancellation.cancel();
        pending = null;
        cycles = MAX_DISCOVERY_CYCLES;
        generation++;
        return true;
    }

    synchronized void onFrame() {
        cancelActive();
        pending = null;
        cycles = 0;
        generation++;
    }

    synchronized void cancel() {
        cancelActive();
        pending = null;
        generation++;
    }

    private void cancelActive() {
        if (active != null) active.cancellation.cancel();
        active = null;
    }

    synchronized int cycles() { return cycles; }
    synchronized boolean inFlight() { return active != null; }
}
