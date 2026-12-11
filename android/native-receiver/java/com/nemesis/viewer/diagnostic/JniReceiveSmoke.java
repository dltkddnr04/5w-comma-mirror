package com.nemesis.viewer.diagnostic;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.util.concurrent.TimeUnit;

public final class JniReceiveSmoke {
    public static void main(String[] args) throws Exception {
        NativeReceiver disposable = new NativeReceiver("127.0.0.1", NativeReceiver.H264CapabilityPolicy.LEVEL_31);
        String initialOffer = disposable.localOffer();
        if (!initialOffer.contains("H264/90000") || !initialOffer.contains("a=recvonly") ||
                !initialOffer.contains("profile-level-id=42e01f") || !hasH264Payload(initialOffer, 102, "42e01f")) {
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
        try (NativeReceiver level32 = new NativeReceiver("127.0.0.1", NativeReceiver.H264CapabilityPolicy.LEVEL_32)) {
            String offer = level32.localOffer();
            if (!offer.contains("profile-level-id=42e020") || !hasH264Payload(offer, 103, "42e020")) {
                throw new AssertionError("Level 3.2 receive capability missing from SDP");
            }
        }
        if (args.length == 1 && "--probe".equals(args[0])) {
            System.out.println("ANDROID_JNI_RECEIVER_PROBE_PASS");
            return;
        }
        try (NativeReceiver peer = new NativeReceiver("127.0.0.1", NativeReceiver.H264CapabilityPolicy.LEVEL_31)) {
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

    private static boolean hasH264Payload(String sdp, int payloadType, String profileLevelId) {
        String payload = Integer.toString(payloadType);
        boolean inVideoSection = false;
        boolean listed = false;
        boolean mapped = false;
        boolean profiled = false;
        for (String line : sdp.split("\\r\\n|\\n|\\r")) {
            if (line.startsWith("m=")) inVideoSection = line.startsWith("m=video ");
            if (!inVideoSection) continue;
            if (line.startsWith("m=video ")) {
                for (String field : line.split("[ \\t]+")) listed |= payload.equals(field);
            } else if (line.equals("a=rtpmap:" + payload + " H264/90000")) {
                mapped = true;
            } else if (line.startsWith("a=fmtp:" + payload + " ") && line.contains("profile-level-id=" + profileLevelId)) {
                profiled = true;
            }
        }
        return listed && mapped && profiled;
    }
}
