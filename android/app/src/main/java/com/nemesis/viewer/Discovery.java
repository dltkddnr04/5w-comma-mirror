package com.nemesis.viewer;

import java.io.IOException;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.SecureRandom;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

/** Authenticated UDP discovery for the local frame viewer. Call off the UI thread. */
public final class Discovery {
    public static final int UDP_PORT = 8767;
    public static final int DEFAULT_TIMEOUT_MS = 800;
    private static final byte[] MAGIC = new byte[] {'C', '5', 'W', 'D'};
    private static final int VERSION = 1;
    private static final int NONCE_BYTES = 16;
    private static final int REQUEST_BYTES = 4 + 1 + NONCE_BYTES;
    private static final int PREFIX_BYTES = REQUEST_BYTES + 2;
    private static final int RESPONSE_BYTES = PREFIX_BYTES + 32;
    private static final SecureRandom RANDOM = new SecureRandom();

    private Discovery() {}

    /** Verified responder, with host taken from its private IPv4 source address. */
    public static final class Result {
        public final String host;
        public final int port;

        private Result(String host, int port) {
            this.host = host;
            this.port = port;
        }
    }

    /** Broadcast one request and return the first valid response, or null on timeout. */
    public static Result discover(String token) throws IOException {
        return discover(token, DEFAULT_TIMEOUT_MS);
    }

    /** Timeout is clamped to at most 800ms. Run on a network executor. */
    public static Result discover(String token, int timeoutMs) throws IOException {
        if (token == null || token.isEmpty()) throw new IllegalArgumentException("A viewer token is required");
        int boundedTimeout = Math.max(1, Math.min(DEFAULT_TIMEOUT_MS, timeoutMs));
        byte[] nonce = new byte[NONCE_BYTES];
        RANDOM.nextBytes(nonce);
        byte[] request = new byte[REQUEST_BYTES];
        System.arraycopy(MAGIC, 0, request, 0, MAGIC.length);
        request[4] = VERSION;
        System.arraycopy(nonce, 0, request, 5, nonce.length);

        InetAddress broadcast = InetAddress.getByAddress(new byte[] {(byte) 255, (byte) 255, (byte) 255, (byte) 255});
        long deadline = System.nanoTime() + boundedTimeout * 1_000_000L;
        try (DatagramSocket socket = new DatagramSocket()) {
            socket.setBroadcast(true);
            socket.setSoTimeout(boundedTimeout);
            socket.send(new DatagramPacket(request, request.length, broadcast, UDP_PORT));
            while (true) {
                long remaining = deadline - System.nanoTime();
                if (remaining <= 0) return null;
                socket.setSoTimeout((int) Math.max(1, Math.min(boundedTimeout, (remaining + 999_999L) / 1_000_000L)));
                byte[] buffer = new byte[RESPONSE_BYTES + 1];
                DatagramPacket packet = new DatagramPacket(buffer, buffer.length);
                try {
                    socket.receive(packet);
                } catch (SocketTimeoutException timeout) {
                    return null;
                }
                Result result = verify(packet.getData(), packet.getLength(), nonce, token, packet.getAddress());
                if (result != null) return result;
            }
        }
    }

    private static Result verify(byte[] data, int length, byte[] nonce, String token, InetAddress source) {
        if (length != RESPONSE_BYTES || !(source instanceof Inet4Address) || !isPrivateIpv4(source.getAddress())) return null;
        for (int i = 0; i < MAGIC.length; i++) if (data[i] != MAGIC[i]) return null;
        if ((data[4] & 0xff) != VERSION) return null;
        byte[] echoedNonce = new byte[NONCE_BYTES];
        System.arraycopy(data, 5, echoedNonce, 0, NONCE_BYTES);
        if (!MessageDigest.isEqual(nonce, echoedNonce)) return null;
        int port = ((data[21] & 0xff) << 8) | (data[22] & 0xff);
        if (port == 0) return null;
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(token.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
            byte[] expected = mac.doFinal(slice(data, PREFIX_BYTES));
            byte[] supplied = new byte[32];
            System.arraycopy(data, PREFIX_BYTES, supplied, 0, supplied.length);
            if (!MessageDigest.isEqual(expected, supplied)) return null;
            return new Result(source.getHostAddress(), port);
        } catch (GeneralSecurityException error) {
            return null;
        }
    }

    private static byte[] slice(byte[] bytes, int length) {
        byte[] prefix = new byte[length];
        System.arraycopy(bytes, 0, prefix, 0, length);
        return prefix;
    }

    private static boolean isPrivateIpv4(byte[] address) {
        int first = address[0] & 0xff;
        int second = address[1] & 0xff;
        return first == 10 || (first == 172 && second >= 16 && second <= 31)
                || (first == 192 && second == 168);
    }
}
