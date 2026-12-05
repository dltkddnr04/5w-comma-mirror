package com.nemesis.viewer;

import java.io.IOException;
import java.util.ArrayList;
import java.util.List;

public final class ViewerSessionTest {
    private static final class Task {
        final long delay;
        final Runnable run;
        boolean canceled;
        Task(long delay, Runnable run) { this.delay = delay; this.run = run; }
    }

    private static final class FakePeer implements ViewerSession.Peer {
        ViewerSession.Callback callback;
        int closes;
        @Override public void start(ViewerSession.Callback callback) { this.callback = callback; }
        @Override public void close() {
            closes++;
            callback.onClosed(new IOException("synchronous close"));
        }
        void frame() { callback.onFrame(new byte[]{1}); }
        void lose() { callback.onClosed(new IOException("transport lost")); }
    }

    private static final class Fixture implements ViewerSession.Listener {
        final List<Task> tasks = new ArrayList<>();
        final List<FakePeer> peers = new ArrayList<>();
        final ViewerSession session = new ViewerSession(this::schedule, feed -> {
            FakePeer peer = new FakePeer();
            peers.add(peer);
            return peer;
        }, this);
        byte[] frame;

        ViewerSession.Cancel schedule(long delay, Runnable run) {
            Task task = new Task(delay, run);
            tasks.add(task);
            return () -> task.canceled = true;
        }
        Task last() { return tasks.get(tasks.size() - 1); }
        FakePeer peer() { return peers.get(peers.size() - 1); }
        void fire(long delay) {
            Task task = last();
            check(task.delay == delay && !task.canceled, "active timer " + delay);
            task.run.run();
        }
        void state(String expected, boolean visible) {
            check(expected.equals(session.state()), "expected " + expected + " got " + session.state());
            check((frame != null) == visible, "frame visibility for " + expected);
        }
        @Override public void onFrame(String feed, byte[] frame) { this.frame = frame; }
        @Override public void onState(String state, String feed) { }
    }

    public static void main(String[] args) {
        Fixture fixture = new Fixture();
        fixture.session.switchFeed("ui");
        fixture.state("connecting", false);
        FakePeer first = fixture.peer();
        Task connectTimeout = fixture.last();
        first.frame();
        fixture.state("receiving", true);
        Task obsoleteWatchdog = fixture.last();
        first.frame();
        connectTimeout.run.run();
        obsoleteWatchdog.run.run();
        fixture.state("receiving", true);
        fixture.fire(1500);
        fixture.state("stale", false);
        check(first.closes == 1, "stale peer closes exactly once");
        fixture.fire(250);
        fixture.state("connecting", false);
        first.frame();
        first.lose();
        fixture.state("connecting", false);
        fixture.fire(8000);
        fixture.state("reconnecting", false);
        fixture.fire(500);
        fixture.peer().frame();
        fixture.peer().lose();
        fixture.state("reconnecting", false);
        fixture.fire(250);
        FakePeer current = fixture.peer();
        current.frame();
        int scheduled = fixture.tasks.size();
        current.callback.onClosed(new LanOfferClient.OfferRejectedException(403));
        current.frame();
        fixture.state("permission_denied", false);
        check(fixture.tasks.size() == scheduled, "permission denial must be terminal and must not retry");
        fixture.session.switchFeed("ui");
        current = fixture.peer();
        current.frame();
        scheduled = fixture.tasks.size();
        current.callback.onClosed(new LanOfferClient.OfferRejectedException(401));
        current.frame();
        current.lose();
        fixture.state("authentication_failed", false);
        check(fixture.tasks.size() == scheduled, "authentication must not retry");
        fixture.session.switchFeed("ui");
        FakePeer untrusted = fixture.peer();
        scheduled = fixture.tasks.size();
        untrusted.callback.onClosed(new javax.net.ssl.SSLHandshakeException("untrusted"));
        untrusted.frame();
        fixture.state("trust_failed", false);
        check(fixture.tasks.size() == scheduled, "TLS trust failure must not retry");
        try {
            fixture.session.switchFeed("driver");
            throw new AssertionError("driver accepted");
        } catch (IllegalArgumentException expected) { }
        fixture.session.switchFeed("wide");
        FakePeer wide = fixture.peer();
        wide.frame();
        fixture.session.switchFeed("narrow");
        wide.frame();
        fixture.state("connecting", false);
        FakePeer narrow = fixture.peer();
        narrow.frame();
        fixture.session.revoke();
        fixture.session.close();
        narrow.frame();
        fixture.state("revoked", false);
        check(narrow.closes == 1, "revocation closes once");
        Fixture closing = new Fixture();
        closing.session.switchFeed("ui");
        closing.peer().frame();
        closing.session.close();
        closing.state("closed", false);
        System.out.println("ViewerSessionTest: PASS");
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
