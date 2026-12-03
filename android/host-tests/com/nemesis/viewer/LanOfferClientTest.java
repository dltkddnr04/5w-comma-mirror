package com.nemesis.viewer;

import com.sun.net.httpserver.HttpsConfigurator;
import com.sun.net.httpserver.HttpsServer;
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
        server.createContext("/v1/offer", exchange -> {
            hits.incrementAndGet();
            try {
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
        server.start();
        try {
            String sdp = "v=0\r\n\"\\";
            LanOfferClient client = new LanOfferClient(endpoint, bearer, trust);
            if (!Arrays.equals(client.postOffer(sdp, "ui", "primary"), "{}".getBytes("UTF-8"))) {
                throw new AssertionError("Wrong response bytes");
            }
            rejects(IOException.class, () -> client.postOffer(sdp, "driver", "primary"));
            rejects(IllegalArgumentException.class, () -> new LanOfferClient(endpoint, bearer, null));
            rejects(IllegalArgumentException.class, () -> new LanOfferClient(endpoint, "A".repeat(42) + "B", trust));
            rejects(SSLHandshakeException.class,
                    () -> new LanOfferClient(endpoint, bearer, otherTrust).postOffer(sdp, "ui", "primary"));
            rejects(IOException.class, () -> new LanOfferClient(endpoint.replace("127.0.0.1", "localhost"),
                    bearer, trust).postOffer(sdp, "ui", "primary"));
            if (hits.get() != 1) throw new AssertionError("Rejected requests reached the handler");
            rejects(IOException.class, () -> new LanOfferClient(endpoint, "A".repeat(42) + "E", trust)
                    .postOffer(sdp, "ui", "primary"));
            if (hits.get() != 2) throw new AssertionError("Wrong canonical bearer did not reach server");
            System.out.println("LanOfferClientTest: PASS");
        } finally {
            server.stop(0);
        }
    }
}
