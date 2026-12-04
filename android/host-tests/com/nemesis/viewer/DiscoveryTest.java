package com.nemesis.viewer;

import java.net.InetAddress;
import java.net.DatagramSocket;
import java.net.Inet4Address;
import java.io.IOException;
import java.util.Arrays;
import java.util.Collections;
import java.util.ArrayList;
import java.util.List;

public final class DiscoveryTest {
    private static final byte[] NONCE = new byte[] {
        0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15
    };

    public static void main(String[] args) throws Exception {
        acceptsOnlyPrivateFreshResponseAndUsesFixedHttpsPort();
        rejectsMalformedOrStaleResponses();
        verifierAcceptsAtMostOneResponse();
        nonceIsCopiedAndMustHaveExactLength();
        selectsOnePrivateRouteOrRequiresManualAddress();
        legacyCallerUsesOnlyLegacyHttpDiscoveryPort();
        listsSafeRoutesAndRetriesOnlySelectedRoute();
        cancellationClosesTheSocketAndStopsRetries();
        System.out.println("DiscoveryTest: PASS");
    }

    private static void legacyCallerUsesOnlyLegacyHttpDiscoveryPort() throws Exception {
        Discovery.NetworkRoute route = route("wlan0", "192.168.25.43", "192.168.25.255", 24);
        InetAddress source = InetAddress.getByName("192.168.25.43");
        byte[] legacy = response(NONCE, 1, Discovery.LEGACY_HTTP_PORT);
        Discovery.ResponseVerifier legacyVerifier = new Discovery.ResponseVerifier(
                NONCE, route, 1, Discovery.LEGACY_HTTP_PORT);
        Discovery.Result result = legacyVerifier.accept(legacy, legacy.length, source);
        check(result != null && result.port == 8765, "legacy JPEG result retains its advertised HTTP port");

        byte[] secureOnly = response(NONCE, Discovery.SECURE_HTTPS_PORT);
        check(new Discovery.ResponseVerifier(NONCE, route, Discovery.LEGACY_HTTP_PORT,
                        Discovery.LEGACY_HTTP_PORT).accept(secureOnly, secureOnly.length, source) == null,
                "legacy JPEG caller rejects secure WebRTC-only discovery port");
        check(new Discovery.ResponseVerifier(NONCE, route).accept(legacy, legacy.length, source) == null,
                "secure product ignores legacy HTTP responders");
        byte[] wrongHint = response(NONCE, 2, Discovery.LEGACY_HTTP_PORT);
        check(new Discovery.ResponseVerifier(NONCE, route).accept(wrongHint, wrongHint.length, source) == null,
                "an arbitrary v2 advertised port is ignored");
        check(Discovery.HTTPS_UDP_PORT != Discovery.LEGACY_UDP_PORT,
                "legacy and secure listeners do not contend for the same UDP port");
    }

    private static void acceptsOnlyPrivateFreshResponseAndUsesFixedHttpsPort() throws Exception {
        byte[] requestNonce = NONCE.clone();
        byte[] response = response(requestNonce, 8769);
        Discovery.NetworkRoute route = route("wlan0", "192.168.25.43", "192.168.25.255", 24);
        Discovery.Result result = new Discovery.ResponseVerifier(requestNonce, route).accept(
                response, response.length, InetAddress.getByName("192.168.25.43"));
        check(result != null, "private nonce-matched responder accepted");
        check("192.168.25.43".equals(result.host), "source IPv4 is authoritative");
        check(result.port == 8769 && result.port == Discovery.SECURE_HTTPS_PORT,
                "untrusted UDP port cannot choose the HTTPS endpoint");
    }

    private static void rejectsMalformedOrStaleResponses() throws Exception {
        Discovery.NetworkRoute route = route("wlan0", "10.2.3.4", "10.2.3.255", 24);
        Discovery.ResponseVerifier verifier = new Discovery.ResponseVerifier(NONCE, route);
        InetAddress privateSource = InetAddress.getByName("10.2.3.4");
        byte[] valid = response(NONCE, 8769);
        check(verifier.accept(Arrays.copyOf(valid, valid.length - 1), valid.length - 1, privateSource) == null,
                "truncated response rejected");
        check(verifier.accept(Arrays.copyOf(valid, valid.length + 1), valid.length + 1, privateSource) == null,
                "trailing response bytes rejected");

        byte[] wrongMagic = valid.clone();
        wrongMagic[0] = 'X';
        check(verifier.accept(wrongMagic, wrongMagic.length, privateSource) == null, "wrong magic rejected");
        byte[] wrongVersion = valid.clone();
        wrongVersion[4] = 1;
        check(verifier.accept(wrongVersion, wrongVersion.length, privateSource) == null, "wrong version rejected");
        byte[] staleNonce = response(new byte[16], 8769);
        check(verifier.accept(staleNonce, staleNonce.length, privateSource) == null, "stale nonce rejected");
        byte[] noPort = response(NONCE, 0);
        check(verifier.accept(noPort, noPort.length, privateSource) == null, "zero port rejected");

        for (String address : new String[] {"8.8.8.8", "100.64.0.1", "169.254.1.2"}) {
            check(new Discovery.ResponseVerifier(NONCE, route).accept(valid, valid.length,
                    InetAddress.getByName(address)) == null, "non-private source rejected: " + address);
        }
        check(new Discovery.ResponseVerifier(NONCE, route).accept(valid, valid.length,
                InetAddress.getByName("2001:db8::1")) == null, "IPv6 source rejected");
        check(new Discovery.ResponseVerifier(NONCE, route).accept(valid, valid.length,
                InetAddress.getByName("10.2.4.8")) == null, "off-subnet private source rejected");
        for (String reserved : new String[]{"10.2.3.0", "10.2.3.255"}) {
            check(new Discovery.ResponseVerifier(NONCE, route).accept(valid, valid.length,
                    InetAddress.getByName(reserved)) == null, "network/broadcast source rejected");
        }
    }

    private static void verifierAcceptsAtMostOneResponse() throws Exception {
        Discovery.NetworkRoute route = route("wlan0", "172.20.1.7", "172.20.1.255", 24);
        Discovery.ResponseVerifier verifier = new Discovery.ResponseVerifier(NONCE, route);
        byte[] response = response(NONCE, 8769);
        InetAddress source = InetAddress.getByName("172.20.1.7");
        check(verifier.accept(response, response.length, source) != null, "first matching response accepted");
        check(verifier.accept(response, response.length, source) == null, "duplicate responder ignored");
        check(verifier.accept(response, response.length, InetAddress.getByName("172.20.1.8")) == null,
                "later responder cannot replace selected hint");
    }

    private static void nonceIsCopiedAndMustHaveExactLength() throws Exception {
        byte[] nonce = NONCE.clone();
        Discovery.NetworkRoute route = route("wlan0", "192.168.0.2", "192.168.0.255", 24);
        Discovery.ResponseVerifier verifier = new Discovery.ResponseVerifier(nonce, route);
        nonce[0] ^= 0x7f;
        byte[] response = response(NONCE, 8769);
        check(verifier.accept(response, response.length, InetAddress.getByName("192.168.0.2")) != null,
                "caller cannot mutate request nonce after verifier creation");
        try {
            new Discovery.ResponseVerifier(new byte[15], route);
            throw new AssertionError("short nonce accepted");
        } catch (IllegalArgumentException expected) {
            // Expected.
        }
    }

    private static void selectsOnePrivateRouteOrRequiresManualAddress() throws Exception {
        Discovery.NetworkRoute wifi = route("wlan0", "192.168.25.43", "192.168.25.255", 24);
        check(Discovery.selectRoute(Collections.singletonList(wifi)) == wifi, "single route selected");
        Discovery.NetworkRoute vpn = route("tun0", "10.9.0.2", "10.9.0.255", 24);
        try {
            Discovery.selectRoute(Arrays.asList(wifi, vpn));
            throw new AssertionError("ambiguous private routes accepted");
        } catch (IOException expected) {
            check(expected.getMessage().contains("manually"), "manual fallback explained");
        }
        try {
            Discovery.selectRoute(Collections.<Discovery.NetworkRoute>emptyList());
            throw new AssertionError("missing route accepted");
        } catch (IOException expected) {
            // Expected.
        }
        try {
            Discovery.selectRoute(Collections.singletonList(
                    route("wlan0", "192.168.25.43", "192.168.0.255", 24)));
            throw new AssertionError("broadcast outside the selected subnet accepted");
        } catch (IOException expected) {
            // Expected.
        }
        try {
            Discovery.selectRoute(Collections.singletonList(route("eth0", "10.2.3.4", "10.255.255.255", 8)));
            throw new AssertionError("oversized broadcast domain accepted");
        } catch (IOException expected) {
            // Broad private networks fall back to manual address entry.
        }
    }

    private static void listsSafeRoutesAndRetriesOnlySelectedRoute() throws Exception {
        Discovery.NetworkRoute wifi = route("wlan0", "192.168.25.43", "192.168.25.255", 24);
        Discovery.NetworkRoute ethernet = route("eth0", "10.4.2.8", "10.4.2.255", 24);
        Discovery.NetworkRoute duplicate = route("wlan0", "192.168.25.43", "192.168.25.255", 24);
        Discovery.NetworkRoute ambiguous = route("eth1", "192.168.25.9", "192.168.25.255", 24);
        check(Discovery.usableRoutes(Arrays.asList(wifi, duplicate, ethernet)).size() == 2,
                "distinct routes offered once each");
        check(Discovery.usableRoutes(Arrays.asList(wifi, ambiguous, ethernet)).equals(
                Collections.singletonList(ethernet)), "overlapping interfaces omitted");
        List<byte[]> nonces = new ArrayList<>();
        InetAddress sender = InetAddress.getByName("192.168.25.42");
        Discovery.Result result = Discovery.retry(wifi, new Discovery.Cancellation(), (chosen, fresh, stop) -> {
            check(chosen == wifi, "all probes use the user's selected route");
            Discovery.ResponseVerifier verifier = new Discovery.ResponseVerifier(fresh, chosen);
            if (!nonces.isEmpty()) {
                byte[] old = response(nonces.get(0), 8769);
                check(verifier.accept(old, old.length, sender) == null, "old attempt reply ignored");
            }
            nonces.add(fresh);
            byte[] valid = response(fresh, 8769);
            return nonces.size() == 2 ? verifier.accept(valid, valid.length, sender) : null;
        });
        check(result != null && result.host.equals("192.168.25.42") && nonces.size() == 2,
                "later retry succeeds on the same route");
        int[] count = {0};
        check(Discovery.retry(wifi, new Discovery.Cancellation(), (chosen, fresh, stop) -> {
            count[0]++;
            return null;
        }) == null && count[0] == Discovery.HTTPS_ATTEMPTS, "retry limit is enforced");
    }

    private static void cancellationClosesTheSocketAndStopsRetries() throws Exception {
        Discovery.Cancellation cancellation = new Discovery.Cancellation();
        try (DatagramSocket socket = new DatagramSocket(null)) {
            check(cancellation.attach(socket), "probe binds a cancellable socket");
            cancellation.cancel();
            check(socket.isClosed(), "dismissal closes the active socket");
        }
        Discovery.NetworkRoute wifi = route("wlan0", "192.168.25.43", "192.168.25.255", 24);
        check(Discovery.retry(wifi, cancellation, (route, nonce, stop) -> {
            throw new AssertionError("cancelled discovery performed another probe");
        }) == null, "cancelled attempt returns no suggestion");
        check(Discovery.retry(wifi, new Discovery.Cancellation(), (route, nonce, stop) -> {
            InetAddress source = InetAddress.getByName("192.168.25.42");
            byte[] valid = response(nonce, 8769);
            Discovery.Result late = new Discovery.ResponseVerifier(nonce, route).accept(valid, valid.length, source);
            stop.cancel();
            return late;
        }) == null, "cancellation discards a simultaneous valid hint");
    }

    private static Discovery.NetworkRoute route(String name, String local, String broadcast, int prefix)
            throws Exception {
        return new Discovery.NetworkRoute(name, (Inet4Address) InetAddress.getByName(local),
                (Inet4Address) InetAddress.getByName(broadcast), prefix);
    }

    private static byte[] response(byte[] nonce, int port) {
        return response(nonce, 2, port);
    }

    private static byte[] response(byte[] nonce, int version, int port) {
        byte[] result = new byte[23];
        result[0] = 'C'; result[1] = '5'; result[2] = 'W'; result[3] = 'D'; result[4] = (byte) version;
        System.arraycopy(nonce, 0, result, 5, nonce.length);
        result[21] = (byte) (port >>> 8);
        result[22] = (byte) port;
        return result;
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
