package com.nemesis.viewer.diagnostic;

import java.io.IOException;

final class NativeReceiver implements AutoCloseable {
    static { System.loadLibrary("comma_receiver"); }

    // The attempt worker exclusively owns the handle, including destruction.
    private long handle;

    NativeReceiver(String localAddress) throws IOException { handle = open(localAddress); }
    String localOffer() throws IOException { return offer(active()); }
    void remoteAnswer(String sdp) throws IOException { answer(active(), sdp); }
    byte[] nextAccessUnit() throws IOException { return poll(active()); }

    private long active() {
        if (handle == 0) throw new IllegalStateException("Receiver closed");
        return handle;
    }

    @Override public void close() {
        long owned = handle;
        handle = 0;
        if (owned != 0) destroy(owned);
    }

    private static native long open(String localAddress) throws IOException;
    private static native String offer(long handle) throws IOException;
    private static native void answer(long handle, String sdp) throws IOException;
    private static native byte[] poll(long handle) throws IOException;
    private static native void destroy(long handle);
}
