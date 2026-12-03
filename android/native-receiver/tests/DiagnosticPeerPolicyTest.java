package com.nemesis.viewer.diagnostic;

import java.io.IOException;

public final class DiagnosticPeerPolicyTest {
    private static final String HOST = "192.168.0.12";
    private static final String CANDIDATE = "a=candidate:1 1 udp 2122260223 " + HOST + " 8769 typ host\r\n";

    public static void main(String[] args) throws Exception {
        DiagnosticPeer.requireLocalCandidates("v=0\r\nc=IN IP4 " + HOST + "\r\n" + CANDIDATE, HOST);
        reject(CANDIDATE.replace(HOST, "192.168.0.13"));
        reject(CANDIDATE.replace(HOST, "203.0.113.1"));
        reject(CANDIDATE.replace("typ host", "typ relay"));
        reject(CANDIDATE.replace(" udp ", " tcp "));
        reject("c=IN IP4 203.0.113.1\r\n" + CANDIDATE);
        reject("v=0\r\n");
        try {
            new DiagnosticPeer(HOST, "https://" + HOST + ":8769/v1/offer", null, null, "driver", null);
            throw new AssertionError("Driver peer accepted");
        } catch (IllegalArgumentException expected) {
            if (!"Feed unavailable".equals(expected.getMessage())) throw expected;
        }
        System.out.println("DiagnosticPeerPolicyTest: PASS");
    }

    private static void reject(String answer) throws IOException {
        try {
            DiagnosticPeer.requireLocalCandidates(answer, HOST);
        } catch (IOException expected) {
            return;
        }
        throw new AssertionError("Out-of-policy ICE answer accepted");
    }
}
