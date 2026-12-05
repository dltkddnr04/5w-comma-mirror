package com.nemesis.viewer;

import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.SSLSocketFactory;
import javax.net.ssl.TrustManagerFactory;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.Proxy;
import java.net.Socket;
import java.net.URL;
import java.security.KeyStore;

public final class LanOfferClient {
    private static final int MAX_BODY = 256 * 1024;
    private final SSLSocketFactory socketFactory;
    private final URL endpoint;
    private final String bearer;

    public LanOfferClient(String endpoint, String bearer, KeyStore enrolledTrust) throws Exception {
        URL parsed = new URL(endpoint);
        if (!"https".equals(parsed.getProtocol()) || parsed.getUserInfo() != null || parsed.getQuery() != null ||
                parsed.getRef() != null || !"/v1/offer".equals(parsed.getPath()) || enrolledTrust == null || !isCanonicalBearer(bearer)) {
            throw new IllegalArgumentException("HTTPS offer endpoint, enrolled trust, and 32-byte bearer are required");
        }
        TrustManagerFactory trust = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        trust.init(enrolledTrust);
        SSLContext sslContext = SSLContext.getInstance("TLS");
        sslContext.init(null, trust.getTrustManagers(), null);
        socketFactory = new ModernTlsSockets(sslContext.getSocketFactory());
        this.endpoint = parsed;
        this.bearer = bearer;
    }

    public byte[] postOffer(String sdp, String feed, String profile) throws IOException {
        if (!("ui".equals(feed) || "wide".equals(feed) || "narrow".equals(feed)) ||
                !("primary".equals(profile) || "secondary".equals(profile)) || sdp == null || sdp.length() > 200000) {
            throw new IOException("invalid offer selection");
        }
        byte[] body = ("{\"offer\":{\"type\":\"offer\",\"sdp\":" + quote(sdp) + "},\"feeds\":[{\"id\":" +
                quote(feed) + ",\"profile\":" + quote(profile) + "}]}").getBytes("UTF-8");
        if (body.length > MAX_BODY) throw new IOException("offer too large");
        HttpsURLConnection connection = (HttpsURLConnection) endpoint.openConnection(Proxy.NO_PROXY);
        connection.setSSLSocketFactory(socketFactory);
        connection.setInstanceFollowRedirects(false);
        connection.setConnectTimeout(3000);
        connection.setReadTimeout(5000);
        connection.setRequestMethod("POST");
        connection.setDoOutput(true);
        connection.setFixedLengthStreamingMode(body.length);
        connection.setRequestProperty("Content-Type", "application/json");
        connection.setRequestProperty("Origin", "https://" + endpoint.getAuthority());
        connection.setRequestProperty("Authorization", "Bearer " + bearer);
        try {
            try (OutputStream output = connection.getOutputStream()) {
                output.write(body);
            }
            int status = connection.getResponseCode();
            if (status != 200) throw new OfferRejectedException(status);
            return readBounded(connection.getInputStream());
        } finally {
            connection.disconnect();
        }
    }

    public static final class OfferRejectedException extends IOException {
        public final int status;

        OfferRejectedException(int status) {
            super("offer rejected");
            this.status = status;
        }
    }

    // Android 4.4 supports TLS 1.2, but its client sockets do not enable it
    // by default. Keep the enrolled trust manager and URL hostname checks.
    private static final class ModernTlsSockets extends SSLSocketFactory {
        private final SSLSocketFactory delegate;

        ModernTlsSockets(SSLSocketFactory delegate) {
            this.delegate = delegate;
        }

        private static Socket configure(Socket socket) throws IOException {
            try {
                SSLSocket ssl = (SSLSocket) socket;
                boolean tls12 = false, tls13 = false;
                for (String protocol : ssl.getSupportedProtocols()) {
                    tls12 |= "TLSv1.2".equals(protocol);
                    tls13 |= "TLSv1.3".equals(protocol);
                }
                if (!tls12 && !tls13) throw new IOException("TLS 1.2 or newer is required");
                ssl.setEnabledProtocols(tls12 && tls13 ? new String[]{"TLSv1.3", "TLSv1.2"}
                        : new String[]{tls13 ? "TLSv1.3" : "TLSv1.2"});
                return ssl;
            } catch (IOException | RuntimeException e) {
                socket.close();
                throw e;
            }
        }

        @Override public String[] getDefaultCipherSuites() { return delegate.getDefaultCipherSuites(); }
        @Override public String[] getSupportedCipherSuites() { return delegate.getSupportedCipherSuites(); }
        @Override public Socket createSocket() throws IOException {
            return configure(delegate.createSocket());
        }
        @Override public Socket createSocket(Socket socket, String host, int port, boolean autoClose) throws IOException {
            return configure(delegate.createSocket(socket, host, port, autoClose));
        }
        @Override public Socket createSocket(String host, int port) throws IOException {
            return configure(delegate.createSocket(host, port));
        }
        @Override public Socket createSocket(String host, int port, InetAddress local, int localPort) throws IOException {
            return configure(delegate.createSocket(host, port, local, localPort));
        }
        @Override public Socket createSocket(InetAddress host, int port) throws IOException {
            return configure(delegate.createSocket(host, port));
        }
        @Override public Socket createSocket(InetAddress host, int port, InetAddress local, int localPort) throws IOException {
            return configure(delegate.createSocket(host, port, local, localPort));
        }
    }

    public static boolean isCanonicalBearer(String token) {
        // 32 bytes leave two unused bits in the final base64url character.
        return token != null && token.matches("[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]");
    }

    private static String quote(String value) {
        StringBuilder out = new StringBuilder("\"");
        for (char c : value.toCharArray()) {
            if (c == '"' || c == '\\') out.append('\\').append(c);
            else if (c < 32) out.append(String.format("\\u%04x", (int)c));
            else out.append(c);
        }
        return out.append('"').toString();
    }

    private static byte[] readBounded(InputStream input) throws IOException {
        try (InputStream in = input; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[4096];
            int count;
            while ((count = in.read(buffer)) != -1) {
                if (out.size() + count > MAX_BODY) throw new IOException("offer response too large");
                out.write(buffer, 0, count);
            }
            return out.toByteArray();
        }
    }
}
