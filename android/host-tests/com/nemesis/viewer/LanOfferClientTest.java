package com.nemesis.viewer;

import com.sun.net.httpserver.HttpsConfigurator;
import com.sun.net.httpserver.HttpsServer;
import com.nemesis.viewer.LanPairingClient;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.security.KeyStore;
import java.util.Arrays;
import java.util.concurrent.atomic.AtomicInteger;
import javax.net.ssl.KeyManagerFactory;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLHandshakeException;

public final class LanOfferClientTest {
    private interface Attempt { void run() throws Exception; }

    private static void rejects(Class<? extends Exception> expected, Attempt attempt) throws Exception {
        try {
            attempt.run();
        } catch (Exception error) {
            if (expected.isInstance(error)) return;
            throw error;
        }
        throw new AssertionError("Expected " + expected.getSimpleName());
    }

    public static void main(String[] args) throws Exception {
        char[] password = "fixture".toCharArray();
        KeyStore identity = KeyStore.getInstance("PKCS12");
        try (var stream = Files.newInputStream(Paths.get(args[0]))) {
            identity.load(stream, password);
        }
        KeyStore trust = KeyStore.getInstance("PKCS12");
        trust.load(null);
        trust.setCertificateEntry("local", identity.getCertificate("local"));
        KeyStore unrelated = KeyStore.getInstance("PKCS12");
        try (var stream = Files.newInputStream(Paths.get(args[1]))) {
            unrelated.load(stream, password);
        }
        KeyStore otherTrust = KeyStore.getInstance("PKCS12");
        otherTrust.load(null);
        otherTrust.setCertificateEntry("other", unrelated.getCertificate("local"));
        KeyManagerFactory keys = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
        keys.init(identity, password);
        SSLContext tls = SSLContext.getInstance("TLS");
        tls.init(keys.getKeyManagers(), null, null);
        HttpsServer server = HttpsServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        server.setHttpsConfigurator(new HttpsConfigurator(tls));
        String origin = "https://127.0.0.1:" + server.getAddress().getPort();
        String endpoint = origin + "/v1/offer";
        String bearer = "A".repeat(43);
        AtomicInteger hits = new AtomicInteger();
        AtomicInteger pairHits = new AtomicInteger();
        AtomicInteger sourceBoundHits = new AtomicInteger();
        server.createContext("/v1/offer", exchange -> {
            hits.incrementAndGet();
            try {
                if ("127.0.0.1".equals(exchange.getRemoteAddress().getAddress().getHostAddress())) {
                    sourceBoundHits.incrementAndGet();
                }
                String body = new String(exchange.getRequestBody().readAllBytes(), "UTF-8");
                byte[] answer = "{}".getBytes("UTF-8");
                int status = 200;
                if (!("Bearer " + bearer).equals(exchange.getRequestHeaders().getFirst("Authorization"))) {
                    status = 401;
                } else if (!origin.equals(exchange.getRequestHeaders().getFirst("Origin")) ||
                        !body.equals("{\"offer\":{\"type\":\"offer\",\"sdp\":\"v=0\\u000d\\u000a\\\"\\\\\"}," +
                                "\"feeds\":[{\"id\":\"ui\",\"profile\":\"primary\"}]}")) {
                    status = 400;
                }
                exchange.sendResponseHeaders(status, answer.length);
                exchange.getResponseBody().write(answer);
            } finally {
                exchange.close();
            }
        });
        server.createContext("/v1/pair", exchange -> {
            pairHits.incrementAndGet();
            try {
                String body = new String(exchange.getRequestBody().readAllBytes(), "UTF-8");
                byte[] answer = "{\"schema\":1,\"device_id\":\"AAAAAAAAAAAAAAAAAAAAAA\",\"credential\":\"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\",\"client_type\":\"gen5w\"}"
                        .getBytes("UTF-8");
                int status = 200;
                if (!origin.equals(exchange.getRequestHeaders().getFirst("Origin")) ||
                        exchange.getRequestHeaders().getFirst("Authorization") != null ||
                        !"application/json".equals(exchange.getRequestHeaders().getFirst("Content-Type")) ||
                        !"no-store".equals(exchange.getRequestHeaders().getFirst("Cache-Control")) ||
                        !"{\"schema\":1,\"pin\":\"48279163\",\"client_type\":\"gen5w\"}".equals(body)) status = 401;
                exchange.getResponseHeaders().set("Content-Type", "application/json");
                exchange.getResponseHeaders().set("Cache-Control", "no-store");
                exchange.sendResponseHeaders(status, answer.length);
                exchange.getResponseBody().write(answer);
            } finally {
                exchange.close();
            }
        });
        server.start();
        try {
            String sdp = "v=0\r\n\"\\";
            LanOfferClient client = new LanOfferClient(endpoint, bearer, trust, "127.0.0.1", null);
            if (!Arrays.equals(client.postOffer(sdp, "ui", "primary"), "{}".getBytes("UTF-8"))) {
                throw new AssertionError("Wrong response bytes");
            }
            rejects(IOException.class, () -> client.postOffer(sdp, "driver", "primary"));
            rejects(IllegalArgumentException.class, () -> new LanOfferClient(endpoint, bearer, null, "127.0.0.1", null));
            rejects(IllegalArgumentException.class, () -> new LanOfferClient(endpoint, "A".repeat(42) + "B", trust,
                    "127.0.0.1", null));
            rejects(SSLHandshakeException.class,
                    () -> new LanOfferClient(endpoint, bearer, otherTrust, "127.0.0.1", null)
                            .postOffer(sdp, "ui", "primary"));
            rejects(IOException.class, () -> new LanOfferClient(endpoint.replace("127.0.0.1", "localhost"),
                    bearer, trust, "127.0.0.1", null).postOffer(sdp, "ui", "primary"));
            if (hits.get() != 1) throw new AssertionError("Rejected requests reached the handler");
            rejects(IOException.class, () -> new LanOfferClient(endpoint, "A".repeat(42) + "E", trust,
                    "127.0.0.1", null)
                    .postOffer(sdp, "ui", "primary"));
            if (sourceBoundHits.get() != hits.get()) throw new AssertionError("HTTPS escaped selected local bind");
            Discovery.NetworkRoute staleRoute = new Discovery.NetworkRoute("wlan0",
                    (java.net.Inet4Address) java.net.InetAddress.getByName("192.168.25.10"),
                    (java.net.Inet4Address) java.net.InetAddress.getByName("192.168.25.255"), 24);
            LanOfferClient staleRouteClient = new LanOfferClient(
                    "https://192.168.25.43:8769/v1/offer", bearer, trust, staleRoute.localAddress(), staleRoute);
            rejects(IOException.class, () -> staleRouteClient.postOffer(sdp, "ui", "primary"));
            if (hits.get() != 2) throw new AssertionError("Mismatched route sent an offer");
            if (hits.get() != 2) throw new AssertionError("Wrong canonical bearer did not reach server");
            LanPairingClient pairing = new LanPairingClient(origin + "/v1/pair", trust);
            LanPairingClient.Result paired = pairing.pair("4827-9163");
            if (!"AAAAAAAAAAAAAAAAAAAAAA".equals(paired.deviceId) ||
                    !"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA".equals(paired.credential) || pairHits.get() != 1) {
                throw new AssertionError("PIN pairing response did not pass canonical validation");
            }
            rejects(java.io.IOException.class, () -> pairing.pair("1234-56x8"));
            rejects(IllegalArgumentException.class, () -> new LanPairingClient(origin + "/v1/offer", trust));
            rejects(IllegalArgumentException.class, () -> new LanPairingClient(origin + "/v1/pair", null));
            rejects(SSLHandshakeException.class, () -> new LanPairingClient(origin + "/v1/pair", otherTrust)
                    .pair("48279163"));
            rejects(IllegalArgumentException.class, () -> new LanPairingClient(origin.replace("127.0.0.1", "localhost")
                    + "/v1/pair", trust));
            if (pairHits.get() != 1) throw new AssertionError("Untrusted pairing request reached the handler");
            System.out.println("LanOfferClientTest: PASS");
        } finally {
            server.stop(0);
        }
    }
}
