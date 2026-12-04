package com.nemesis.viewer;

import java.io.IOException;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.InterfaceAddress;
import java.net.NetworkInterface;
import java.net.SocketException;
import java.net.SocketTimeoutException;
import java.security.SecureRandom;
import java.util.ArrayList;
import java.util.Enumeration;
import java.util.List;

/** Tokenless nonce-based UDP discovery. Call off the UI thread. */
public final class Discovery {
    public static final int UDP_PORT = 8767;
    /** Existing JPEG viewer's HTTP service port and legacy discovery contract. */
    public static final int LEGACY_HTTP_PORT = 8765;
    /** HTTPS offer endpoint port; the unauthenticated UDP port hint never selects a port. */
    public static final int SECURE_HTTPS_PORT = 8769;
    public static final int DEFAULT_TIMEOUT_MS = 800;
    private static final byte[] MAGIC = new byte[] {'C', '5', 'W', 'D'};
    private static final int VERSION = 1;
    private static final int NONCE_BYTES = 16;
    private static final int REQUEST_BYTES = 4 + 1 + NONCE_BYTES;
    private static final int RESPONSE_BYTES = REQUEST_BYTES + 2;
    private static final SecureRandom RANDOM = new SecureRandom();

    private Discovery() {}

    public static final class Result {
        public final String host;
        public final int port;
        private Result(String host, int port) { this.host = host; this.port = port; }
    }

    /** Route chosen from one active interface; package-visible for host tests. */
    static final class NetworkRoute {
        final String interfaceName;
        final Inet4Address local;
        final Inet4Address broadcast;
        final int prefixLength;

        NetworkRoute(String interfaceName, Inet4Address local, Inet4Address broadcast, int prefixLength) {
            this.interfaceName = interfaceName;
            this.local = local;
            this.broadcast = broadcast;
            this.prefixLength = prefixLength;
        }

        boolean eligible() {
            if (interfaceName == null || interfaceName.length() == 0 || local == null || broadcast == null ||
                    prefixLength < 16 || prefixLength > 30 || !isPrivateIpv4(local.getAddress()) ||
                    !isPrivateIpv4(broadcast.getAddress())) return false;
            return sameAddress(directedBroadcast(local.getAddress(), prefixLength), broadcast.getAddress());
        }

        boolean contains(InetAddress address) {
            return eligible() && address instanceof Inet4Address &&
                    sameSubnet(local.getAddress(), address.getAddress(), prefixLength);
        }
    }

    /** One request-scoped verifier. It accepts at most one matching response. */
    public static final class ResponseVerifier {
        private final byte[] nonce;
        private boolean accepted;

        private final NetworkRoute route;
        private final int requiredAdvertisedPort;
        private final int selectedPort;

        public ResponseVerifier(byte[] nonce, NetworkRoute route) {
            this(nonce, route, 0, SECURE_HTTPS_PORT);
        }

        ResponseVerifier(byte[] nonce, NetworkRoute route, int requiredAdvertisedPort, int selectedPort) {
            if (nonce == null || nonce.length != NONCE_BYTES || route == null || !route.eligible()) {
                throw new IllegalArgumentException("a 16-byte nonce and one valid private IPv4 route are required");
            }
            if (requiredAdvertisedPort < 0 || requiredAdvertisedPort > 65535 ||
                    selectedPort < 1 || selectedPort > 65535) {
                throw new IllegalArgumentException("discovery port policy is invalid");
            }
            this.nonce = nonce.clone();
            this.route = route;
            this.requiredAdvertisedPort = requiredAdvertisedPort;
            this.selectedPort = selectedPort;
        }

        public synchronized Result accept(byte[] data, int length, InetAddress source) {
            if (accepted) return null;
            Result result = verify(data, length, nonce, source, route,
                    requiredAdvertisedPort, selectedPort);
            if (result != null) accepted = true;
            return result;
        }
    }

    /** Broadcast one nonce and return the first private IPv4 responder that echoes it. */
    public static Result discover() throws IOException {
        return discover(DEFAULT_TIMEOUT_MS);
    }

    public static Result discover(int timeoutMs) throws IOException {
        return discover(timeoutMs, 0, SECURE_HTTPS_PORT);
    }

    /** Discover only a valid legacy JPEG sender advertising its HTTP port. */
    public static Result discoverLegacy() throws IOException {
        return discoverLegacy(DEFAULT_TIMEOUT_MS);
    }

    public static Result discoverLegacy(int timeoutMs) throws IOException {
        return discover(timeoutMs, LEGACY_HTTP_PORT, LEGACY_HTTP_PORT);
    }

    private static Result discover(int timeoutMs, int requiredAdvertisedPort, int selectedPort) throws IOException {
        int boundedTimeout = Math.max(1, Math.min(DEFAULT_TIMEOUT_MS, timeoutMs));
        NetworkRoute route = selectPrivateRoute();
        byte[] nonce = new byte[NONCE_BYTES];
        RANDOM.nextBytes(nonce);
        byte[] request = new byte[REQUEST_BYTES];
        System.arraycopy(MAGIC, 0, request, 0, MAGIC.length);
        request[4] = VERSION;
        System.arraycopy(nonce, 0, request, 5, nonce.length);

        ResponseVerifier verifier = new ResponseVerifier(nonce, route, requiredAdvertisedPort, selectedPort);
        long deadline = System.nanoTime() + boundedTimeout * 1_000_000L;
        try (DatagramSocket socket = new DatagramSocket(null)) {
            socket.bind(new InetSocketAddress(route.local, 0));
            socket.setBroadcast(true);
            socket.send(new DatagramPacket(request, request.length, route.broadcast, UDP_PORT));
            while (true) {
                long remaining = deadline - System.nanoTime();
                if (remaining <= 0) return null;
                socket.setSoTimeout((int) Math.max(1,
                        Math.min(boundedTimeout, (remaining + 999_999L) / 1_000_000L)));
                byte[] buffer = new byte[RESPONSE_BYTES + 1];
                DatagramPacket packet = new DatagramPacket(buffer, buffer.length);
                try {
                    socket.receive(packet);
                } catch (SocketTimeoutException timeout) {
                    return null;
                }
                Result result = verifier.accept(packet.getData(), packet.getLength(), packet.getAddress());
                if (result != null) return result;
            }
        }
    }

    static NetworkRoute selectRoute(List<NetworkRoute> candidates) throws IOException {
        NetworkRoute selected = null;
        for (NetworkRoute candidate : candidates) {
            if (candidate == null || !candidate.eligible()) continue;
            if (selected != null) throw new IOException("Multiple private IPv4 routes; enter sender address manually");
            selected = candidate;
        }
        if (selected == null) throw new IOException("No active private IPv4 route; enter sender address manually");
        return selected;
    }

    private static NetworkRoute selectPrivateRoute() throws IOException {
        Enumeration<NetworkInterface> interfaces = NetworkInterface.getNetworkInterfaces();
        if (interfaces == null) throw new IOException("No network interface; enter sender address manually");
        List<NetworkRoute> candidates = new ArrayList<>();
        while (interfaces.hasMoreElements()) {
            NetworkInterface network = interfaces.nextElement();
            try {
                if (!network.isUp() || network.isLoopback() || network.isPointToPoint()) continue;
            } catch (SocketException unavailable) {
                continue;
            }
            for (InterfaceAddress address : network.getInterfaceAddresses()) {
                InetAddress ip = address.getAddress();
                InetAddress broadcast = address.getBroadcast();
                if (!(ip instanceof Inet4Address) || !(broadcast instanceof Inet4Address)) continue;
                candidates.add(new NetworkRoute(network.getName(), (Inet4Address) ip,
                        (Inet4Address) broadcast, address.getNetworkPrefixLength()));
            }
        }
        return selectRoute(candidates);
    }

    private static Result verify(byte[] data, int length, byte[] nonce, InetAddress source,
                                 NetworkRoute route, int requiredAdvertisedPort, int selectedPort) {
        if (length != RESPONSE_BYTES || !(source instanceof Inet4Address)
                || !route.contains(source) || !isPrivateIpv4(source.getAddress())) return null;
        for (int i = 0; i < MAGIC.length; i++) if (data[i] != MAGIC[i]) return null;
        if ((data[4] & 0xff) != VERSION) return null;
        for (int i = 0; i < NONCE_BYTES; i++) if (data[5 + i] != nonce[i]) return null;
        int advertisedPort = ((data[21] & 0xff) << 8) | (data[22] & 0xff);
        if (advertisedPort == 0 ||
                (requiredAdvertisedPort != 0 && advertisedPort != requiredAdvertisedPort)) return null;
        // The response is unauthenticated discovery metadata. Its port may refer
        // to a legacy endpoint, so it must never redirect the HTTPS offer client.
        return new Result(source.getHostAddress(), selectedPort);
    }

    private static boolean isPrivateIpv4(byte[] address) {
        int first = address[0] & 0xff;
        int second = address[1] & 0xff;
        return first == 10 || (first == 172 && second >= 16 && second <= 31)
                || (first == 192 && second == 168);
    }

    private static byte[] directedBroadcast(byte[] address, int prefix) {
        byte[] out = address.clone();
        for (int bit = prefix; bit < 32; bit++) out[bit / 8] |= (byte) (1 << (7 - bit % 8));
        return out;
    }

    private static boolean sameSubnet(byte[] left, byte[] right, int prefix) {
        if (left.length != 4 || right.length != 4) return false;
        for (int bit = 0; bit < prefix; bit++) {
            if (((left[bit / 8] ^ right[bit / 8]) & (1 << (7 - bit % 8))) != 0) return false;
        }
        return true;
    }

    private static boolean sameAddress(byte[] left, byte[] right) {
        if (left.length != right.length) return false;
        for (int i = 0; i < left.length; i++) if (left[i] != right[i]) return false;
        return true;
    }
}
