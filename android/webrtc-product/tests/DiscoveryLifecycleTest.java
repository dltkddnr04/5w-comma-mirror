package com.nemesis.viewer.diagnostic;

public final class DiscoveryLifecycleTest {
    public static void main(String[] args) {
        DiscoveryLifecycle lifecycle = new DiscoveryLifecycle();
        long cancelled = lifecycle.begin();
        lifecycle.cancelActive();
        check(!lifecycle.complete(cancelled), "dismissed dialog rejects late callback");

        long previous = lifecycle.begin();
        long current = lifecycle.begin();
        check(!lifecycle.complete(previous), "new attempt rejects older callback");
        check(lifecycle.complete(current), "current hint is accepted once");
        check(!lifecycle.complete(current), "duplicate completion is rejected");

        long destroyed = lifecycle.begin();
        lifecycle.close();
        check(!lifecycle.complete(destroyed), "destroyed activity rejects callback");
        try {
            lifecycle.begin();
            throw new AssertionError("closed lifecycle accepts a new attempt");
        } catch (IllegalStateException expected) {
            // Activity teardown is terminal.
        }
        System.out.println("DiscoveryLifecycleTest: PASS");
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
