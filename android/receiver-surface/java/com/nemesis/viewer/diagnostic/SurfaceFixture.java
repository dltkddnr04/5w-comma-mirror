package com.nemesis.viewer.diagnostic;

import com.nemesis.viewer.ViewerSession;
import java.util.concurrent.atomic.AtomicBoolean;

final class SurfaceFixture implements ViewerSession.Peer {
    static final byte[] ACCESS_UNIT = FixtureBytes.hex("000000016742c00adc47b011000003000100000300280f122780"
            + "0000000168ce0f2c8000000165888404bc98a00038a327e1fff87a28000afa793aebaebaebaebc");
    private final AtomicBoolean stopped = new AtomicBoolean();
    private final SurfaceDecoder.Target target;
    private Thread worker;

    SurfaceFixture(SurfaceDecoder.Target target) { this.target = target; }

    @Override public void start(ViewerSession.Callback callback) {
        worker = new Thread(() -> {
            try (SurfaceDecoder decoder = target.open(() -> !stopped.get())) {
                while (!stopped.get()) {
                    byte[] marker = decoder.decode(ACCESS_UNIT);
                    if (marker != null && !stopped.get()) callback.onFrame(marker);
                    Thread.sleep(50);
                }
            } catch (Exception failure) {
                if (!stopped.get()) callback.onClosed(failure);
            }
        }, "codec-surface-fixture");
        worker.setDaemon(true);
        worker.start();
    }

    @Override public void close() {
        stopped.set(true);
        if (worker != null && worker != Thread.currentThread()) worker.interrupt();
    }

}
