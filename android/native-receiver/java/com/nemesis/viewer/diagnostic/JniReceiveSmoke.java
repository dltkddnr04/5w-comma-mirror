package com.nemesis.viewer.diagnostic;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.util.concurrent.TimeUnit;

public final class JniReceiveSmoke {
    public static void main(String[] args) throws Exception {
        NativeReceiver disposable = new NativeReceiver("127.0.0.1");
        String initialOffer = disposable.localOffer();
        if (!initialOffer.contains("H264/90000") || !initialOffer.contains("a=recvonly")) {
            throw new AssertionError("Missing receive-only H.264 in SDP");
        }
        try {
            disposable.remoteAnswer(null);
            throw new AssertionError("Missing SDP answer accepted");
        } catch (IOException expected) {
            // JNI failures must be reported without leaking the SDP.
        }
        disposable.close();
        disposable.close();
        try {
            disposable.nextAccessUnit();
            throw new AssertionError("Closed handle accepted");
        } catch (IllegalStateException expected) {
            // The worker must never call JNI on a closed handle.
        }
        if (args.length == 1 && "--probe".equals(args[0])) {
            System.out.println("ANDROID_JNI_RECEIVER_PROBE_PASS");
            return;
        }
        try (NativeReceiver peer = new NativeReceiver("127.0.0.1")) {
            System.out.println(peer.localOffer());
            System.out.println("END_OFFER");
            BufferedReader stdin = new BufferedReader(new InputStreamReader(System.in, "US-ASCII"));
            StringBuilder answer = new StringBuilder();
            String line;
            while ((line = stdin.readLine()) != null && !"END_ANSWER".equals(line)) {
                answer.append(line).append('\n');
                if (answer.length() > 256 * 1024) throw new IOException("Oversize test answer");
            }
            if (line == null) throw new IOException("Missing test answer");
            peer.remoteAnswer(answer.toString());
            long end = System.nanoTime() + TimeUnit.SECONDS.toNanos(10);
            while (System.nanoTime() - end < 0) {
                byte[] unit = peer.nextAccessUnit();
                if (unit != null) {
                    System.out.write(unit);
                    return;
                }
            }
            throw new IOException("No H.264 access unit received");
        }
    }
}
