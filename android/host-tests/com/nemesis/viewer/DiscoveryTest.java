package com.nemesis.viewer;

import java.net.InetAddress;
import java.net.Inet4Address;
import java.io.IOException;
import java.util.Arrays;
import java.util.Collections;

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
        System.out.println("DiscoveryTest: PASS");
    }

    private static void legacyCallerUsesOnlyLegacyHttpDiscoveryPort() throws Exception {
        Discovery.NetworkRoute route = route("wlan0", "192.168.25.43", "192.168.25.255", 24);
        InetAddress source = InetAddress.getByName("192.168.25.43");
        byte[] legacy = response(NONCE, Discovery.LEGACY_HTTP_PORT);
        Discovery.ResponseVerifier legacyVerifier = new Discovery.ResponseVerifier(
                NONCE, route, Discovery.LEGACY_HTTP_PORT, Discovery.LEGACY_HTTP_PORT);
        Discovery.Result result = legacyVerifier.accept(legacy, legacy.length, source);
        check(result != null && result.port == 8765, "legacy JPEG result retains its advertised HTTP port");

        byte[] secureOnly = response(NONCE, Discovery.SECURE_HTTPS_PORT);
        check(new Discovery.ResponseVerifier(NONCE, route, Discovery.LEGACY_HTTP_PORT,
                        Discovery.LEGACY_HTTP_PORT).accept(secureOnly, secureOnly.length, source) == null,
                "legacy JPEG caller rejects secure WebRTC-only discovery port");
        check(new Discovery.ResponseVerifier(NONCE, route).accept(legacy, legacy.length, source).port == 8769,
                "secure product discovery ignores UDP port hint and retains fixed HTTPS port");
    }

    private static void acceptsOnlyPrivateFreshResponseAndUsesFixedHttpsPort() throws Exception {
        byte[] requestNonce = NONCE.clone();
        byte[] response = response(requestNonce, 8765);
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
        wrongVersion[4] = 2;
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
    }

    private static void verifierAcceptsAtMostOneResponse() throws Exception {
        Discovery.NetworkRoute route = route("wlan0", "172.20.1.7", "172.20.1.255", 24);
        Discovery.ResponseVerifier verifier = new Discovery.ResponseVerifier(NONCE, route);
        byte[] response = response(NONCE, 1);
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
        byte[] response = response(NONCE, 65535);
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

    private static Discovery.NetworkRoute route(String name, String local, String broadcast, int prefix)
            throws Exception {
        return new Discovery.NetworkRoute(name, (Inet4Address) InetAddress.getByName(local),
                (Inet4Address) InetAddress.getByName(broadcast), prefix);
    }

    private static byte[] response(byte[] nonce, int port) {
        byte[] result = new byte[23];
        result[0] = 'C'; result[1] = '5'; result[2] = 'W'; result[3] = 'D'; result[4] = 1;
        System.arraycopy(nonce, 0, result, 5, nonce.length);
        result[21] = (byte) (port >>> 8);
        result[22] = (byte) port;
        return result;
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
