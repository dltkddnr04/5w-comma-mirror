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
import java.util.Collections;
import java.util.Enumeration;
import java.util.List;

/** Tokenless nonce-based UDP discovery. Call off the UI thread. */
public final class Discovery {
    static final int HTTPS_UDP_PORT = 8770;
    /** HTTPS offer endpoint port; the unauthenticated UDP port hint never selects a port. */
    public static final int SECURE_HTTPS_PORT = 8769;
    public static final int DEFAULT_TIMEOUT_MS = 800;
    private static final byte[] MAGIC = new byte[] {'C', '5', 'W', 'D'};
    private static final int HTTPS_VERSION = 2;
    static final int HTTPS_ATTEMPTS = 3;
    private static final int SOCKET_RETRY_PAUSE_MS = 100;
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

    /** An eligible local IPv4 address and its directed broadcast endpoint. */
    public static final class NetworkRoute {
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
            return sameAddress(directedBroadcast(local.getAddress(), prefixLength), broadcast.getAddress()) &&
                    usableHost(local.getAddress(), prefixLength);
        }

        boolean contains(InetAddress address) {
            return eligible() && address instanceof Inet4Address && usableHost(address.getAddress(), prefixLength)
                    && sameSubnet(local.getAddress(), address.getAddress(), prefixLength);
        }

        public boolean sameRoute(NetworkRoute other) {
            return other != null && interfaceName.equals(other.interfaceName) && local.equals(other.local)
                    && prefixLength == other.prefixLength && broadcast.equals(other.broadcast);
        }

        public String interfaceName() { return interfaceName; }

        /** Local IPv4 used to bind both signaling sockets and ICE gathering. */
        public String localAddress() { return local.getHostAddress(); }

        public boolean containsHost(String host) {
            try { return contains(InetAddress.getByName(host)); }
            catch (IOException invalid) { return false; }
        }

        @Override public String toString() {
            return interfaceName + " · " + local.getHostAddress() + "/" + prefixLength;
        }
    }

    /** One request-scoped verifier. It accepts at most one matching response. */
    static final class ResponseVerifier {
        private final byte[] nonce;
        private boolean accepted;

        private final NetworkRoute route;
        ResponseVerifier(byte[] nonce, NetworkRoute route) {
            if (nonce == null || nonce.length != NONCE_BYTES || route == null || !route.eligible()) {
                throw new IllegalArgumentException("a 16-byte nonce and one valid private IPv4 route are required");
            }
            this.nonce = nonce.clone();
            this.route = route;
        }

        synchronized Result accept(byte[] data, int length, InetAddress source) {
            if (accepted) return null;
            Result result = verify(data, length, nonce, source, route);
            if (result != null) accepted = true;
            return result;
        }
    }

    /** Cancellation closes the socket so a dismissed screen need not wait for UDP timeout. */
    public static final class Cancellation {
        private DatagramSocket active;
        private boolean cancelled;

        public synchronized void cancel() {
            cancelled = true;
            if (active != null) active.close();
            notifyAll();
        }

        synchronized boolean cancelled() { return cancelled; }

        synchronized void awaitSocketRetry() {
            long deadline = System.nanoTime() + SOCKET_RETRY_PAUSE_MS * 1_000_000L;
            while (!cancelled) {
                long remaining = deadline - System.nanoTime();
                if (remaining <= 0) return;
                try {
                    wait((remaining + 999_999L) / 1_000_000L);
                } catch (InterruptedException interrupted) {
                    cancel();
                    Thread.currentThread().interrupt();
                    return;
                }
            }
        }

        synchronized boolean attach(DatagramSocket socket) {
            if (cancelled) return false;
            active = socket;
            return true;
        }

        synchronized void release(DatagramSocket socket) {
            if (active == socket) active = null;
        }
    }

    interface Probe {
        Result query(NetworkRoute route, byte[] nonce, Cancellation cancellation) throws IOException;
    }

    interface RouteSnapshot {
        List<NetworkRoute> get() throws IOException;
    }

    /** Send at most three v2 broadcasts, bound to just the requested eligible route. */
    public static Result discover(NetworkRoute route, Cancellation cancellation) throws IOException {
        return retry(route, cancellation, Discovery::eligibleRoutes,
                (chosen, nonce, stop) -> query(chosen, nonce, DEFAULT_TIMEOUT_MS, stop));
    }

    static Result retry(NetworkRoute route, Cancellation cancellation, RouteSnapshot snapshot,
                        Probe probe) throws IOException {
        if (route == null || !route.eligible() || cancellation == null) {
            throw new IllegalArgumentException("Select an eligible private IPv4 route");
        }
        SocketException lastSocketFailure = null;
        boolean checkedForResponse = false;
        for (int attempt = 0; attempt < HTTPS_ATTEMPTS && !cancellation.cancelled(); attempt++) {
            // DHCP or another interface may have made this exact route unsafe since the picker.
            requireCurrentRoute(route, snapshot);
            if (cancellation.cancelled()) return null;
            Result result;
            try {
                result = probe.query(route, nonce(), cancellation);
                checkedForResponse = true;
            } catch (SocketException failure) {
                lastSocketFailure = failure;
                if (attempt + 1 < HTTPS_ATTEMPTS) cancellation.awaitSocketRetry();
                continue;
            }
            if (cancellation.cancelled()) return null;
            if (result != null) {
                requireCurrentRoute(route, snapshot);
                return cancellation.cancelled() ? null : result;
            }
        }
        if (!cancellation.cancelled() && !checkedForResponse && lastSocketFailure != null) {
            throw lastSocketFailure;
        }
        return null;
    }

    private static void requireCurrentRoute(NetworkRoute selected, RouteSnapshot snapshot)
            throws IOException {
        for (NetworkRoute route : snapshot.get()) {
            if (route.sameRoute(selected)) return;
        }
        throw new IOException("Selected route changed; choose it again");
    }

    private static byte[] nonce() {
        byte[] nonce = new byte[NONCE_BYTES];
        RANDOM.nextBytes(nonce);
        return nonce;
    }

    private static Result query(NetworkRoute route, byte[] nonce, int timeout,
                                Cancellation cancellation) throws IOException {
        byte[] request = new byte[REQUEST_BYTES];
        System.arraycopy(MAGIC, 0, request, 0, MAGIC.length);
        request[4] = (byte) HTTPS_VERSION;
        System.arraycopy(nonce, 0, request, 5, nonce.length);
        ResponseVerifier verifier = new ResponseVerifier(nonce, route);
        long deadline = System.nanoTime() + timeout * 1_000_000L;
        DatagramSocket socket = new DatagramSocket(null);
        try {
            if (!cancellation.attach(socket)) return null;
            socket.bind(new InetSocketAddress(route.local, 0));
            socket.setBroadcast(true);
            socket.send(new DatagramPacket(request, request.length, route.broadcast, HTTPS_UDP_PORT));
            byte[] buffer = new byte[RESPONSE_BYTES + 1];
            DatagramPacket packet = new DatagramPacket(buffer, buffer.length);
            while (!cancellation.cancelled()) {
                long remaining = deadline - System.nanoTime();
                if (remaining <= 0) return null;
                socket.setSoTimeout((int) Math.max(1,
                        Math.min(timeout, (remaining + 999_999L) / 1_000_000L)));
                packet.setLength(buffer.length);
                try {
                    socket.receive(packet);
                } catch (SocketTimeoutException expired) {
                    return null;
                }
                if (packet.getPort() != HTTPS_UDP_PORT) continue;
                Result result = verifier.accept(packet.getData(), packet.getLength(), packet.getAddress());
                if (result != null && !cancellation.cancelled()) return result;
            }
            return null;
        } catch (SocketException failed) {
            if (cancellation.cancelled()) return null;
            throw failed;
        } finally {
            socket.close();
            cancellation.release(socket);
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

    public static List<NetworkRoute> eligibleRoutes() throws IOException {
        return usableRoutes(enumerateRoutes());
    }

    /** Resolve one current route for an enrolled numeric endpoint. Ambiguity fails closed. */
    public static NetworkRoute routeForHost(String host) throws IOException {
        return routeForHost(host, null);
    }

    /** Resolve only on the previously selected interface; never fall back to another route. */
    public static NetworkRoute routeForHost(String host, String selectedInterface) throws IOException {
        return matchingRouteForHost(eligibleRoutes(), host, selectedInterface);
    }

    static NetworkRoute matchingRouteForHost(List<NetworkRoute> routes, String host,
                                             String selectedInterface) throws IOException {
        if (host == null || !host.matches("[0-9]{1,3}(\\.[0-9]{1,3}){3}")) {
            throw new IOException("Enrolled endpoint is not a numeric IPv4 address");
        }
        InetAddress endpoint = InetAddress.getByName(host);
        NetworkRoute found = null;
        for (NetworkRoute route : routes) {
            if ((selectedInterface == null || selectedInterface.equals(route.interfaceName)) &&
                    route.contains(endpoint)) {
                if (found != null) throw new IOException("Enrolled endpoint matches multiple local routes");
                found = route;
            }
        }
        if (found == null) throw new IOException("No eligible selected route for enrolled endpoint");
        return found;
    }

    private static List<NetworkRoute> enumerateRoutes() throws IOException {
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
        return candidates;
    }

    static List<NetworkRoute> usableRoutes(List<NetworkRoute> candidates) {
        List<NetworkRoute> unique = new ArrayList<>();
        for (NetworkRoute candidate : candidates) {
            if (candidate == null || !candidate.eligible()) continue;
            boolean duplicate = false;
            for (NetworkRoute entry : unique) duplicate |= entry.sameRoute(candidate);
            if (!duplicate) unique.add(candidate);
        }
        List<NetworkRoute> routes = new ArrayList<>();
        for (NetworkRoute candidate : unique) {
            boolean overlapping = false;
            for (NetworkRoute other : unique) {
                if (!candidate.interfaceName.equals(other.interfaceName) &&
                        sameSubnet(candidate.local.getAddress(), other.local.getAddress(),
                                Math.min(candidate.prefixLength, other.prefixLength))) {
                    overlapping = true;
                    break;
                }
            }
            if (!overlapping) routes.add(candidate);
        }
        Collections.sort(routes, (left, right) -> left.toString().compareTo(right.toString()));
        return Collections.unmodifiableList(routes);
    }

    private static Result verify(byte[] data, int length, byte[] nonce, InetAddress source,
                                 NetworkRoute route) {
        if (data == null || data.length < length || length != RESPONSE_BYTES || !(source instanceof Inet4Address)
                || !route.contains(source) || !isPrivateIpv4(source.getAddress())) return null;
        for (int i = 0; i < MAGIC.length; i++) if (data[i] != MAGIC[i]) return null;
        if ((data[4] & 0xff) != HTTPS_VERSION) return null;
        for (int i = 0; i < NONCE_BYTES; i++) if (data[5 + i] != nonce[i]) return null;
        int advertisedPort = ((data[21] & 0xff) << 8) | (data[22] & 0xff);
        if (advertisedPort != SECURE_HTTPS_PORT) return null;
        return new Result(source.getHostAddress(), SECURE_HTTPS_PORT);
    }

    private static boolean usableHost(byte[] address, int prefix) {
        boolean zero = true;
        boolean ones = true;
        for (int bit = prefix; bit < 32; bit++) {
            boolean set = (address[bit / 8] & (1 << (7 - bit % 8))) != 0;
            zero &= !set;
            ones &= set;
        }
        return !zero && !ones;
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
