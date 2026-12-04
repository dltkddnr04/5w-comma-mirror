package com.nemesis.viewer.diagnostic;

import com.nemesis.viewer.Discovery;

/** One cancellable discovery worker with callbacks scoped to its owning dialog. */
final class DiscoveryLifecycle {
    private Attempt active;
    private boolean closed;

    static final class Attempt {
        final Discovery.Cancellation cancellation = new Discovery.Cancellation();
    }

    synchronized Attempt begin() {
        if (closed) throw new IllegalStateException("discovery owner is closed");
        cancelActive();
        active = new Attempt();
        return active;
    }

    synchronized boolean complete(Attempt attempt) {
        if (closed || attempt == null || active != attempt) return false;
        active = null;
        return true;
    }

    synchronized void cancelActive() {
        if (active != null) active.cancellation.cancel();
        active = null;
    }

    synchronized void close() {
        closed = true;
        cancelActive();
    }
}
