package com.nemesis.viewer.diagnostic;

/** Rejects discovery callbacks belonging to a dismissed dialog or prior attempt. */
final class DiscoveryLifecycle {
    private long generation;
    private boolean active;
    private boolean closed;

    synchronized long begin() {
        if (closed) throw new IllegalStateException("discovery owner is closed");
        generation++;
        active = true;
        return generation;
    }

    synchronized boolean complete(long attempt) {
        if (closed || !active || attempt != generation) return false;
        active = false;
        return true;
    }

    synchronized void cancelActive() {
        active = false;
        generation++;
    }

    synchronized void close() {
        closed = true;
        active = false;
        generation++;
    }
}
