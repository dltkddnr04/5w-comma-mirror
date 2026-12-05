package com.nemesis.viewer.diagnostic;

import com.nemesis.viewer.LanOfferClient;
import java.io.ByteArrayInputStream;
import java.nio.ByteBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.CharsetDecoder;
import java.nio.charset.CodingErrorAction;
import java.nio.charset.Charset;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.Collection;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/** Strict, bounded parser for the installer's local viewer-enrollment.json export. */
final class ViewerEnrollmentFile {
    static final int MAX_BYTES = 32 * 1024;
    private static final Set<String> FIELDS = new HashSet<String>();
    static {
        FIELDS.add("schema");
        FIELDS.add("host");
        FIELDS.add("port");
        FIELDS.add("endpoint");
        FIELDS.add("credential");
        FIELDS.add("certificate_pem");
    }

    static final class Imported {
        final String host;
        final int port;
        final String credential;
        final String certificatePem;

        Imported(String host, int port, String credential, String certificatePem) {
            this.host = host;
            this.port = port;
            this.credential = credential;
            this.certificatePem = certificatePem;
        }
    }

    private ViewerEnrollmentFile() { }

    static Imported parse(byte[] bytes) {
        if (bytes == null || bytes.length == 0 || bytes.length > MAX_BYTES) {
            throw invalid();
        }
        final String json;
        try {
            CharsetDecoder decoder = Charset.forName("UTF-8").newDecoder()
                    .onMalformedInput(CodingErrorAction.REPORT)
                    .onUnmappableCharacter(CodingErrorAction.REPORT);
            json = decoder.decode(ByteBuffer.wrap(bytes)).toString();
        } catch (CharacterCodingException e) {
            throw invalid();
        }
        Map<String, Object> values = new FlatJsonObject(json).parse();
        if (!values.keySet().equals(FIELDS) || !Long.valueOf(1).equals(values.get("schema"))) {
            throw invalid();
        }
        String host = string(values.get("host"));
        Object portValue = values.get("port");
        if (!(portValue instanceof Long)) throw invalid();
        long portLong = ((Long) portValue).longValue();
        if (portLong < 1 || portLong > 65535) throw invalid();
        int port = (int) portLong;
        String endpoint = string(values.get("endpoint"));
        String credential = string(values.get("credential"));
        String pem = string(values.get("certificate_pem")).trim();
        if (!privateIpv4(host) || !endpoint.equals("https://" + host + ":" + port + "/v1/offer") ||
                !LanOfferClient.isCanonicalBearer(credential) || pem.length() > 16 * 1024 ||
                !pem.matches("-----BEGIN CERTIFICATE-----[\\sA-Za-z0-9+/=]+-----END CERTIFICATE-----")) {
            throw invalid();
        }
        verifyCertificate(pem, host);
        return new Imported(host, port, credential, pem);
    }

    private static String string(Object value) {
        if (!(value instanceof String) || ((String) value).length() == 0) throw invalid();
        return (String) value;
    }

    private static boolean privateIpv4(String host) {
        if (host == null || !host.matches("(0|[1-9][0-9]{0,2})(\\.(0|[1-9][0-9]{0,2})){3}")) return false;
        String[] octets = host.split("\\.");
        int[] parts = new int[4];
        for (int i = 0; i < parts.length; i++) {
            parts[i] = Integer.parseInt(octets[i]);
            if (parts[i] > 255) return false;
        }
        return parts[0] == 10 || (parts[0] == 172 && parts[1] >= 16 && parts[1] <= 31) ||
                (parts[0] == 192 && parts[1] == 168);
    }

    private static void verifyCertificate(String pem, String host) {
        try {
            X509Certificate certificate = (X509Certificate) CertificateFactory.getInstance("X.509")
                    .generateCertificate(new ByteArrayInputStream(pem.getBytes("US-ASCII")));
            certificate.checkValidity();
            Collection<List<?>> names = certificate.getSubjectAlternativeNames();
            if (names == null || names.isEmpty()) throw invalid();
            int matchingIpSan = 0;
            for (List<?> name : names) {
                if (name.size() < 2 || !(name.get(0) instanceof Integer)) throw invalid();
                int type = ((Integer) name.get(0)).intValue();
                if (type != 7 || !(name.get(1) instanceof String) || !host.equals(name.get(1))) {
                    throw invalid();
                }
                matchingIpSan++;
            }
            if (matchingIpSan != 1) throw invalid();
        } catch (Exception e) {
            throw invalid();
        }
    }

    private static IllegalArgumentException invalid() {
        // Deliberately omit parsed values: imports contain a bearer and trust anchor.
        return new IllegalArgumentException("Enrollment file is invalid or does not match this sender");
    }

    /** Parses only a flat JSON object of strings and unsigned integers, rejecting duplicate keys. */
    private static final class FlatJsonObject {
        private final String input;
        private int offset;

        FlatJsonObject(String input) { this.input = input; }

        Map<String, Object> parse() {
            Map<String, Object> result = new HashMap<String, Object>();
            space();
            expect('{');
            space();
            if (peek('}')) {
                offset++;
            } else {
                while (true) {
                    space();
                    String key = quoted();
                    if (result.containsKey(key)) throw invalid();
                    space();
                    expect(':');
                    space();
                    Object value = peek('"') ? quoted() : integer();
                    result.put(key, value);
                    space();
                    if (peek('}')) { offset++; break; }
                    expect(',');
                }
            }
            space();
            if (offset != input.length()) throw invalid();
            return result;
        }

        private String quoted() {
            expect('"');
            StringBuilder out = new StringBuilder();
            while (offset < input.length()) {
                char c = input.charAt(offset++);
                if (c == '"') return out.toString();
                if (c < 0x20) throw invalid();
                if (c != '\\') { out.append(c); continue; }
                if (offset >= input.length()) throw invalid();
                char escape = input.charAt(offset++);
                switch (escape) {
                    case '"': case '\\': case '/': out.append(escape); break;
                    case 'b': out.append('\b'); break;
                    case 'f': out.append('\f'); break;
                    case 'n': out.append('\n'); break;
                    case 'r': out.append('\r'); break;
                    case 't': out.append('\t'); break;
                    case 'u':
                        if (offset + 4 > input.length()) throw invalid();
                        int code = 0;
                        for (int i = 0; i < 4; i++) {
                            int digit = Character.digit(input.charAt(offset++), 16);
                            if (digit < 0) throw invalid();
                            code = (code << 4) | digit;
                        }
                        out.append((char) code);
                        break;
                    default: throw invalid();
                }
            }
            throw invalid();
        }

        private Long integer() {
            int start = offset;
            while (offset < input.length()) {
                char c = input.charAt(offset);
                if (c < '0' || c > '9') break;
                offset++;
            }
            if (start == offset || (input.charAt(start) == '0' && offset - start > 1)) throw invalid();
            try { return Long.valueOf(input.substring(start, offset)); }
            catch (NumberFormatException e) { throw invalid(); }
        }

        private void space() {
            while (offset < input.length()) {
                char c = input.charAt(offset);
                if (c != ' ' && c != '\n' && c != '\r' && c != '\t') return;
                offset++;
            }
        }

        private boolean peek(char c) { return offset < input.length() && input.charAt(offset) == c; }
        private void expect(char c) { if (!peek(c)) throw invalid(); offset++; }
    }
}
