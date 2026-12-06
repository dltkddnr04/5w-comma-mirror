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
import java.net.InetSocketAddress;
import java.net.Proxy;
import java.net.Socket;
import java.net.URL;
import java.security.KeyStore;

public final class LanOfferClient {
    private static final int MAX_BODY = 256 * 1024;
    private final SSLSocketFactory socketFactory;
    private final URL endpoint;
    private final String bearer;
    private final InetAddress localAddress;
    private final Discovery.NetworkRoute selectedRoute;

    public LanOfferClient(String endpoint, String bearer, KeyStore enrolledTrust, String localAddress,
                          Discovery.NetworkRoute selectedRoute) throws Exception {
        URL parsed = new URL(endpoint);
        if (!"https".equals(parsed.getProtocol()) || parsed.getUserInfo() != null || parsed.getQuery() != null ||
                parsed.getRef() != null || !"/v1/offer".equals(parsed.getPath()) || enrolledTrust == null || !isCanonicalBearer(bearer)) {
            throw new IllegalArgumentException("HTTPS offer endpoint, enrolled trust, and 32-byte bearer are required");
        }
        InetAddress bind = InetAddress.getByName(localAddress);
        if (!(bind instanceof java.net.Inet4Address) || !bind.getHostAddress().equals(localAddress) ||
                bind.isAnyLocalAddress() || (selectedRoute != null &&
                (!localAddress.equals(selectedRoute.localAddress()) || !selectedRoute.containsHost(parsed.getHost())))) {
            throw new IllegalArgumentException("A bound local IPv4 address on the enrolled route is required");
        }
        socketFactory = boundTlsSocketFactory(enrolledTrust, localAddress);
        this.endpoint = parsed;
        this.bearer = bearer;
        this.localAddress = bind;
        this.selectedRoute = selectedRoute;
    }

    /** Create the same hostname-verified, enrolled-trust TLS transport bound to one local IPv4. */
    public static SSLSocketFactory boundTlsSocketFactory(KeyStore enrolledTrust, String localAddress)
            throws Exception {
        if (enrolledTrust == null || localAddress == null) throw new IllegalArgumentException("Enrolled TLS route required");
        InetAddress bind = InetAddress.getByName(localAddress);
        if (!(bind instanceof java.net.Inet4Address) || !bind.getHostAddress().equals(localAddress) ||
                bind.isAnyLocalAddress()) throw new IllegalArgumentException("Bound local IPv4 required");
        TrustManagerFactory trust = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        trust.init(enrolledTrust);
        SSLContext sslContext = SSLContext.getInstance("TLS");
        sslContext.init(null, trust.getTrustManagers(), null);
        return new BoundTlsSockets(sslContext.getSocketFactory(), bind);
    }

    public byte[] postOffer(String sdp, String feed, String profile) throws IOException {
        if (!("ui".equals(feed) || "wide".equals(feed) || "narrow".equals(feed)) ||
                !("primary".equals(profile) || "secondary".equals(profile)) || sdp == null || sdp.length() > 200000) {
            throw new IOException("invalid offer selection");
        }
        byte[] body = ("{\"offer\":{\"type\":\"offer\",\"sdp\":" + quote(sdp) + "},\"feeds\":[{\"id\":" +
                quote(feed) + ",\"profile\":" + quote(profile) + "}]}").getBytes("UTF-8");
        if (body.length > MAX_BODY) throw new IOException("offer too large");
        requireSelectedRoute();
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
            byte[] response = readBounded(connection.getInputStream());
            requireSelectedRoute();
            return response;
        } finally {
            connection.disconnect();
        }
    }

    private void requireSelectedRoute() throws IOException {
        if (selectedRoute == null) return;
        Discovery.NetworkRoute current = Discovery.routeForHost(endpoint.getHost(), selectedRoute.interfaceName());
        if (!selectedRoute.sameRoute(current) || !current.containsHost(endpoint.getHost()) ||
                !localAddress.equals(current.localAddress())) {
            throw new IOException("Enrolled network route changed; offer was not sent on another interface");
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
    static final class BoundTlsSockets extends SSLSocketFactory {
        private final SSLSocketFactory delegate;
        private final InetAddress local;

        BoundTlsSockets(SSLSocketFactory delegate, InetAddress local) {
            this.delegate = delegate;
            this.local = local;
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
            Socket socket = delegate.createSocket();
            socket.bind(new InetSocketAddress(local, 0));
            return configure(socket);
        }
        @Override public Socket createSocket(Socket socket, String host, int port, boolean autoClose) throws IOException {
            if (socket == null || !local.equals(socket.getLocalAddress())) {
                throw new IOException("TLS socket is not bound to the enrolled route");
            }
            return configure(delegate.createSocket(socket, host, port, autoClose));
        }
        @Override public Socket createSocket(String host, int port) throws IOException {
            return configure(delegate.createSocket(host, port, local, 0));
        }
        @Override public Socket createSocket(String host, int port, InetAddress source, int sourcePort) throws IOException {
            requireBoundSource(source);
            return configure(delegate.createSocket(host, port, source, sourcePort));
        }
        @Override public Socket createSocket(InetAddress host, int port) throws IOException {
            return configure(delegate.createSocket(host, port, local, 0));
        }
        @Override public Socket createSocket(InetAddress host, int port, InetAddress source, int sourcePort) throws IOException {
            requireBoundSource(source);
            return configure(delegate.createSocket(host, port, source, sourcePort));
        }
        private void requireBoundSource(InetAddress source) throws IOException {
            if (source == null || !local.equals(source)) throw new IOException("TLS source address changed");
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
