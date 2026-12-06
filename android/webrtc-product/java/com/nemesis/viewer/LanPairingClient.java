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
import java.net.Proxy;
import java.net.Socket;
import java.net.URL;
import java.security.KeyStore;
import java.util.HashMap;
import java.util.Map;

/** One-time HTTPS PIN exchange. Returned credentials must be stored by the caller in protected storage. */
public final class LanPairingClient {
    private static final int MAX_RESPONSE = 1024;
    private static final String CLIENT_TYPE = "gen5w";
    private final URL endpoint;
    private final SSLSocketFactory sockets;

    public LanPairingClient(String endpoint, KeyStore enrolledTrust) throws Exception {
        URL parsed = new URL(endpoint);
        if (!"https".equals(parsed.getProtocol()) || parsed.getUserInfo() != null ||
                parsed.getQuery() != null || parsed.getRef() != null || !"/v1/pair".equals(parsed.getPath()) ||
                enrolledTrust == null || !privateIPv4OrLoopback(parsed.getHost())) {
            throw new IllegalArgumentException("Private HTTPS pairing endpoint and enrolled trust are required");
        }
        TrustManagerFactory trust = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        trust.init(enrolledTrust);
        SSLContext context = SSLContext.getInstance("TLS");
        context.init(null, trust.getTrustManagers(), null);
        sockets = new Tls12Sockets(context.getSocketFactory());
        this.endpoint = parsed;
    }

    public Result pair(String pin) throws IOException {
        byte[] body = pairingRequest(pin);
        HttpsURLConnection connection = (HttpsURLConnection) endpoint.openConnection(Proxy.NO_PROXY);
        connection.setSSLSocketFactory(sockets);
        connection.setInstanceFollowRedirects(false);
        connection.setConnectTimeout(3000);
        connection.setReadTimeout(4000);
        connection.setRequestMethod("POST");
        connection.setDoOutput(true);
        connection.setFixedLengthStreamingMode(body.length);
        connection.setRequestProperty("Content-Type", "application/json");
        connection.setRequestProperty("Origin", origin(endpoint));
        connection.setRequestProperty("Cache-Control", "no-store");
        try {
            try (OutputStream out = connection.getOutputStream()) { out.write(body); }
            int status = connection.getResponseCode();
            if (status != 200) throw new PairingRejectedException(status);
            String contentType = connection.getContentType();
            if (contentType == null || !"application/json".equalsIgnoreCase(contentType.split(";", 2)[0].trim())) {
                throw new IOException("pairing response type is invalid");
            }
            return parsePairingResponse(readBounded(connection.getInputStream()));
        } finally {
            connection.disconnect();
        }
    }

    static byte[] pairingRequest(String pin) throws IOException {
        String digits;
        try {
            digits = normalizePin(pin);
        } catch (IllegalArgumentException invalid) {
            throw new IOException("pairing PIN is invalid");
        }
        return ("{\"schema\":1,\"pin\":\"" + digits + "\",\"client_type\":\"" +
                CLIENT_TYPE + "\"}").getBytes("UTF-8");
    }

    static Result parsePairingResponse(byte[] bytes) throws IOException {
        if (bytes == null || bytes.length > MAX_RESPONSE) throw new IOException("pairing response too large");
        Map<String, String> fields = parseResponse(bytes);
        if (!"1".equals(fields.get("schema")) || !CLIENT_TYPE.equals(fields.get("client_type")) ||
                !canonicalDeviceId(fields.get("device_id")) ||
                !LanOfferClient.isCanonicalBearer(fields.get("credential"))) {
            throw new IOException("pairing response is invalid");
        }
        return new Result(fields.get("device_id"), fields.get("credential"), CLIENT_TYPE);
    }

    public static String normalizePin(String value) {
        if (value == null) throw new IllegalArgumentException("Enter the current pairing PIN");
        String digits = value.replace("-", "");
        if (!digits.matches("[0-9]{8}") || !(value.length() == 8 || value.matches("[0-9]{4}-[0-9]{4}"))) {
            throw new IllegalArgumentException("Enter the eight-digit pairing PIN");
        }
        return digits;
    }

    private static String origin(URL url) {
        int port = url.getPort();
        return "https://" + url.getHost() + (port == -1 || port == 443 ? "" : ":" + port);
    }

    private static boolean privateIPv4OrLoopback(String value) {
        String[] parts = value.split("\\.", -1);
        if (parts.length != 4) return false;
        int[] octets = new int[4];
        for (int i = 0; i < parts.length; i++) {
            if (!parts[i].matches("0|[1-9][0-9]{0,2}")) return false;
            octets[i] = Integer.parseInt(parts[i]);
            if (octets[i] > 255) return false;
        }
        return octets[0] == 127 || octets[0] == 10 || octets[0] == 192 && octets[1] == 168 ||
                octets[0] == 172 && octets[1] >= 16 && octets[1] <= 31;
    }

    private static boolean canonicalDeviceId(String id) {
        return id != null && id.matches("[A-Za-z0-9_-]{21}[AQgw]");
    }

    // Go's encoder emits a compact object with exactly four ASCII values. Reject
    // escaped/duplicate/unknown fields instead of implementing permissive JSON.
    private static Map<String, String> parseResponse(byte[] bytes) throws IOException {
        String text = new String(bytes, "UTF-8");
        Cursor cursor = new Cursor(text);
        Map<String, String> fields = new HashMap<>();
        cursor.space(); cursor.take('{'); cursor.space();
        while (cursor.peek() != '}') {
            String key = cursor.string(); cursor.space(); cursor.take(':'); cursor.space();
            String value;
            if (cursor.peek() == '"') value = cursor.string();
            else value = cursor.number();
            if (fields.put(key, value) != null || fields.size() > 4) throw new IOException("pairing response is invalid");
            cursor.space();
            if (cursor.peek() == ',') { cursor.take(','); cursor.space(); continue; }
            break;
        }
        cursor.take('}'); cursor.space();
        if (!cursor.done() || fields.size() != 4 || !fields.keySet().contains("schema") ||
                !fields.keySet().contains("device_id") || !fields.keySet().contains("credential") ||
                !fields.keySet().contains("client_type")) {
            throw new IOException("pairing response is invalid");
        }
        return fields;
    }

    private static final class Cursor {
        final String text; int at;
        Cursor(String text) { this.text = text; }
        void space() { while (at < text.length() && (text.charAt(at) == ' ' || text.charAt(at) == '\n' ||
                text.charAt(at) == '\r' || text.charAt(at) == '\t')) at++; }
        char peek() throws IOException { if (at >= text.length()) throw new IOException("pairing response is invalid"); return text.charAt(at); }
        void take(char expected) throws IOException { if (peek() != expected) throw new IOException("pairing response is invalid"); at++; }
        boolean done() { return at == text.length(); }
        String string() throws IOException {
            take('"'); int start = at;
            while (at < text.length() && text.charAt(at) != '"') {
                char c = text.charAt(at++);
                if (c < 0x20 || c == '\\' || c > 0x7e) throw new IOException("pairing response is invalid");
            }
            if (at >= text.length()) throw new IOException("pairing response is invalid");
            String result = text.substring(start, at); at++; return result;
        }
        String number() throws IOException {
            int start = at;
            while (at < text.length() && text.charAt(at) >= '0' && text.charAt(at) <= '9') at++;
            if (start == at) throw new IOException("pairing response is invalid");
            return text.substring(start, at);
        }
    }

    private static byte[] readBounded(InputStream input) throws IOException {
        try (InputStream in = input; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[256]; int count;
            while ((count = in.read(buffer)) != -1) {
                if (out.size() + count > MAX_RESPONSE) throw new IOException("pairing response too large");
                out.write(buffer, 0, count);
            }
            return out.toByteArray();
        }
    }

    public static final class Result {
        public final String deviceId;
        public final String credential;
        public final String clientType;
        Result(String deviceId, String credential, String clientType) {
            this.deviceId = deviceId; this.credential = credential; this.clientType = clientType;
        }
    }

    public static final class PairingRejectedException extends IOException {
        public final int status;
        PairingRejectedException(int status) { super("sender rejected pairing"); this.status = status; }
    }

    private static final class Tls12Sockets extends SSLSocketFactory {
        private final SSLSocketFactory delegate;
        Tls12Sockets(SSLSocketFactory delegate) { this.delegate = delegate; }
        private static Socket configure(Socket socket) throws IOException {
            SSLSocket ssl = (SSLSocket) socket;
            boolean supported = false;
            for (String protocol : ssl.getSupportedProtocols()) supported |= "TLSv1.2".equals(protocol);
            if (!supported) { socket.close(); throw new IOException("TLS 1.2 is required"); }
            ssl.setEnabledProtocols(new String[]{"TLSv1.2"});
            return ssl;
        }
        @Override public String[] getDefaultCipherSuites() { return delegate.getDefaultCipherSuites(); }
        @Override public String[] getSupportedCipherSuites() { return delegate.getSupportedCipherSuites(); }
        @Override public Socket createSocket() throws IOException { return configure(delegate.createSocket()); }
        @Override public Socket createSocket(Socket s, String h, int p, boolean close) throws IOException { return configure(delegate.createSocket(s, h, p, close)); }
        @Override public Socket createSocket(String h, int p) throws IOException { return configure(delegate.createSocket(h, p)); }
        @Override public Socket createSocket(String h, int p, java.net.InetAddress l, int lp) throws IOException { return configure(delegate.createSocket(h, p, l, lp)); }
        @Override public Socket createSocket(java.net.InetAddress h, int p) throws IOException { return configure(delegate.createSocket(h, p)); }
        @Override public Socket createSocket(java.net.InetAddress h, int p, java.net.InetAddress l, int lp) throws IOException { return configure(delegate.createSocket(h, p, l, lp)); }
    }
}
