package com.nemesis.viewer;

import java.io.BufferedReader;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.InetAddress;
import java.security.KeyFactory;
import java.security.KeyStore;
import java.security.cert.Certificate;
import java.security.cert.CertificateFactory;
import java.security.spec.PKCS8EncodedKeySpec;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;
import javax.net.ssl.KeyManagerFactory;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLServerSocket;
import javax.net.ssl.SSLSocket;

public final class TlsSmoke {
    private static final String TOKEN = new String(new char[43]).replace('\0', 'A');
    private static final String SDP = "v=0";

    public static void main(String[] args) throws Exception {
        Certificate certificate;
        try (FileInputStream input = new FileInputStream(args[0])) {
            certificate = CertificateFactory.getInstance("X.509").generateCertificate(input);
        }
        byte[] key;
        try (FileInputStream input = new FileInputStream(args[1])) {
            java.io.ByteArrayOutputStream bytes = new java.io.ByteArrayOutputStream();
            byte[] buffer = new byte[4096];
            int count;
            while ((count = input.read(buffer)) != -1) bytes.write(buffer, 0, count);
            key = bytes.toByteArray();
        }
        char[] password = "fixture".toCharArray();
        KeyStore identity = KeyStore.getInstance(KeyStore.getDefaultType());
        identity.load(null);
        identity.setKeyEntry("fixture", KeyFactory.getInstance("RSA").generatePrivate(
                new PKCS8EncodedKeySpec(key)), password, new Certificate[] { certificate });
        KeyManagerFactory manager = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
        manager.init(identity, password);
        KeyStore trust = KeyStore.getInstance(KeyStore.getDefaultType());
        trust.load(null);
        trust.setCertificateEntry("fixture", certificate);
        SSLContext tls = SSLContext.getInstance("TLSv1.2");
        tls.init(manager.getKeyManagers(), null, null);
        try (SSLServerSocket server = (SSLServerSocket) tls.getServerSocketFactory()
                .createServerSocket(0, 4, InetAddress.getByName("127.0.0.1"))) {
            server.setEnabledProtocols(new String[] { "TLSv1.2" });
            server.setSoTimeout(8000);
            String origin = "https://127.0.0.1:" + server.getLocalPort();
            FutureTask<Void> checks = new FutureTask<>(() -> {
                serve(server, origin, TOKEN, 200);
                serve(server, origin, TOKEN.substring(0, 42) + "E", 401);
                try (SSLSocket untrusted = (SSLSocket) server.accept()) {
                    untrusted.setSoTimeout(5000);
                    try {
                        // Android can reject certificate trust after the peer sees
                        // a completed handshake. No HTTP bytes may cross that boundary.
                        untrusted.startHandshake();
                        if (untrusted.getInputStream().read() >= 0)
                            throw new AssertionError("Untrusted endpoint received request bytes");
                        return null;
                    } catch (javax.net.ssl.SSLException expected) {
                        return null;
                    }
                }
            });
            Thread worker = new Thread(checks, "loopback-tls-fixture");
            worker.setDaemon(true);
            worker.start();
            String endpoint = origin + "/v1/offer";
            String response = new String(new LanOfferClient(endpoint, TOKEN, trust, "127.0.0.1", null)
                    .postOffer(SDP, "ui", "primary"), "UTF-8");
            if (!"{}".equals(response)) throw new AssertionError("Unexpected answer");
            try {
                new LanOfferClient(endpoint, TOKEN.substring(0, 42) + "E", trust, "127.0.0.1", null)
                        .postOffer(SDP, "ui", "primary");
                throw new AssertionError("Wrong bearer accepted");
            } catch (IOException expected) {
                if (!"offer rejected".equals(expected.getMessage())) throw expected;
            }
            KeyStore emptyTrust = KeyStore.getInstance(KeyStore.getDefaultType());
            emptyTrust.load(null);
            try {
                new LanOfferClient(endpoint, TOKEN, emptyTrust, "127.0.0.1", null).postOffer(SDP, "ui", "primary");
                throw new AssertionError("Untrusted certificate accepted");
            } catch (javax.net.ssl.SSLHandshakeException expected) {
                checks.get(10, TimeUnit.SECONDS);
            }
            System.out.println("ANDROID_TLS_SMOKE_PASS");
        }
    }

    private static void serve(SSLServerSocket server, String origin, String bearer, int status)
            throws IOException {
        try (SSLSocket socket = (SSLSocket) server.accept()) {
            socket.setSoTimeout(5000);
            socket.startHandshake();
            if (!"TLSv1.2".equals(socket.getSession().getProtocol())) throw new AssertionError("TLS version");
            BufferedReader reader = new BufferedReader(new InputStreamReader(socket.getInputStream(), "UTF-8"));
            if (!"POST /v1/offer HTTP/1.1".equals(reader.readLine())) throw new AssertionError("Offer route");
            boolean sawOrigin = false;
            boolean sawBearer = false;
            int length = -1;
            String line;
            while ((line = reader.readLine()) != null && !line.isEmpty()) {
                int separator = line.indexOf(':');
                if (separator < 0) throw new AssertionError("Malformed header");
                String name = line.substring(0, separator);
                String value = line.substring(separator + 1).trim();
                if ("Origin".equalsIgnoreCase(name)) sawOrigin = origin.equals(value);
                if ("Authorization".equalsIgnoreCase(name)) sawBearer = ("Bearer " + bearer).equals(value);
                if ("Content-Length".equalsIgnoreCase(name)) length = Integer.parseInt(value);
            }
            if (!sawOrigin || !sawBearer || length <= 0 || length > 1024) {
                throw new AssertionError("Offer headers missing or invalid");
            }
            char[] body = new char[length];
            for (int offset = 0; offset < length;) {
                int count = reader.read(body, offset, length - offset);
                if (count < 0) throw new AssertionError("Incomplete offer");
                offset += count;
            }
            if (!new String(body).equals("{\"offer\":{\"type\":\"offer\",\"sdp\":\"v=0\"}," +
                    "\"feeds\":[{\"id\":\"ui\",\"profile\":\"primary\"}]}")) {
                throw new AssertionError("Unexpected offer");
            }
            OutputStream output = socket.getOutputStream();
            output.write(("HTTP/1.1 " + status + (status == 200 ? " OK" : " Unauthorized") +
                    "\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}").getBytes("US-ASCII"));
            output.flush();
        }
    }
}
