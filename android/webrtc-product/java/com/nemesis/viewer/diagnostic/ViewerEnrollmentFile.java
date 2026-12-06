package com.nemesis.viewer.diagnostic;

import java.io.ByteArrayInputStream;
import java.nio.ByteBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.Charset;
import java.nio.charset.CharsetDecoder;
import java.nio.charset.CodingErrorAction;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.Collection;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/** Strict parser for the installer's local, public viewer-enrollment.json export. */
final class ViewerEnrollmentFile {
    static final int MAX_BYTES = 16 * 1024;
    static final int MAX_PEM_CHARS = 16 * 1024;
    static final int MAX_TRUSTED_PEM_CHARS = 64 * 1024;
    static final int MAX_IP_SAN_COUNT = 254;
    static final int MAX_TRUSTED_IP_SAN_COUNT = 4094;
    private static final Set<String> FIELDS = new HashSet<String>();
    static {
        FIELDS.add("schema"); FIELDS.add("host"); FIELDS.add("port");
        FIELDS.add("endpoint"); FIELDS.add("certificate_pem");
    }

    static final class Imported {
        final String host;
        final int port;
        final String certificatePem;
        Imported(String host, int port, String certificatePem) {
            this.host = host; this.port = port; this.certificatePem = certificatePem;
        }
    }

    private ViewerEnrollmentFile() { }

    static Imported parse(byte[] bytes) {
        if (bytes == null || bytes.length == 0 || bytes.length > MAX_BYTES) throw invalid();
        final String json;
        try {
            CharsetDecoder decoder = Charset.forName("UTF-8").newDecoder()
                    .onMalformedInput(CodingErrorAction.REPORT).onUnmappableCharacter(CodingErrorAction.REPORT);
            json = decoder.decode(ByteBuffer.wrap(bytes)).toString();
        } catch (CharacterCodingException e) { throw invalid(); }
        Map<String, Object> values = new FlatJsonObject(json).parse();
        if (!values.keySet().equals(FIELDS) || !Long.valueOf(1).equals(values.get("schema"))) throw invalid();
        String host = string(values.get("host"));
        Object rawPort = values.get("port");
        if (!(rawPort instanceof Long)) throw invalid();
        long portValue = ((Long) rawPort).longValue();
        if (portValue < 1 || portValue > 65535) throw invalid();
        int port = (int) portValue;
        String endpoint = string(values.get("endpoint"));
        String pem = string(values.get("certificate_pem")).trim();
        if (!privateIPv4(host) || !endpoint.equals("https://" + host + ":" + port + "/v1/pair") ||
                pem.length() > MAX_PEM_CHARS ||
                !pem.matches("-----BEGIN CERTIFICATE-----[\\sA-Za-z0-9+/=]+-----END CERTIFICATE-----")) throw invalid();
        verifyCertificate(pem, host);
        return new Imported(host, port, pem);
    }

    private static String string(Object value) {
        if (!(value instanceof String) || ((String) value).length() == 0) throw invalid();
        return (String) value;
    }

    private static boolean privateIPv4(String host) {
        if (!host.matches("(0|[1-9][0-9]{0,2})(\\.(0|[1-9][0-9]{0,2})){3}")) return false;
        String[] octets = host.split("\\."); int[] part = new int[4];
        for (int i = 0; i < 4; i++) { part[i] = Integer.parseInt(octets[i]); if (part[i] > 255) return false; }
        return part[0] == 10 || part[0] == 172 && part[1] >= 16 && part[1] <= 31 ||
                part[0] == 192 && part[1] == 168;
    }

    static void verifyCertificate(String pem, String host) {
        verifyCertificate(pem, host, MAX_IP_SAN_COUNT);
    }

    static void verifyTrustedCertificate(String pem, String host) {
        verifyCertificate(pem, host, MAX_TRUSTED_IP_SAN_COUNT);
    }

    private static void verifyCertificate(String pem, String host, int maxSanCount) {
        try {
            X509Certificate certificate = (X509Certificate) CertificateFactory.getInstance("X.509")
                    .generateCertificate(new ByteArrayInputStream(pem.getBytes("US-ASCII")));
            certificate.checkValidity();
            Collection<List<?>> names = certificate.getSubjectAlternativeNames();
            verifyIpSubjectAlternativeNames(names, host, maxSanCount);
        } catch (Exception e) { throw invalid(); }
    }

    static void verifyIpSubjectAlternativeNames(Collection<List<?>> names, String host) {
        verifyIpSubjectAlternativeNames(names, host, MAX_IP_SAN_COUNT);
    }

    static void verifyTrustedIpSubjectAlternativeNames(Collection<List<?>> names, String host) {
        verifyIpSubjectAlternativeNames(names, host, MAX_TRUSTED_IP_SAN_COUNT);
    }

    private static void verifyIpSubjectAlternativeNames(Collection<List<?>> names, String host, int maxSanCount) {
        if (names == null || names.isEmpty() || names.size() > maxSanCount || !privateIPv4(host)) throw invalid();
        Set<String> unique = new HashSet<String>();
        boolean includesHost = false;
        for (List<?> name : names) {
            if (name == null || name.size() != 2 || !(name.get(0) instanceof Integer) ||
                    ((Integer) name.get(0)).intValue() != 7 || !(name.get(1) instanceof String)) throw invalid();
            String address = (String) name.get(1);
            if (!privateIPv4(address) || !unique.add(address)) throw invalid();
            includesHost |= host.equals(address);
        }
        if (!includesHost) throw invalid();
    }

    private static IllegalArgumentException invalid() {
        // Never include file contents; the export has a trust anchor.
        return new IllegalArgumentException("Enrollment file is invalid or does not match this sender");
    }

    /** Flat JSON subset with duplicate-key rejection; no dependency/framework needed. */
    private static final class FlatJsonObject {
        private final String input; private int offset;
        FlatJsonObject(String input) { this.input = input; }
        Map<String, Object> parse() {
            Map<String, Object> result = new HashMap<String, Object>(); space(); expect('{'); space();
            if (peek('}')) offset++;
            else while (true) {
                space(); String key = quoted(); if (result.containsKey(key)) throw invalid();
                space(); expect(':'); space(); Object value = peek('"') ? quoted() : integer(); result.put(key, value);
                space(); if (peek('}')) { offset++; break; } expect(',');
            }
            space(); if (offset != input.length()) throw invalid(); return result;
        }
        private String quoted() {
            expect('"'); StringBuilder out = new StringBuilder();
            while (offset < input.length()) {
                char c = input.charAt(offset++); if (c == '"') return out.toString();
                if (c < 0x20) throw invalid();
                if (c != '\\') { out.append(c); continue; }
                if (offset >= input.length()) throw invalid(); char escape = input.charAt(offset++);
                switch (escape) {
                    case '"': case '\\': case '/': out.append(escape); break;
                    case 'b': out.append('\b'); break; case 'f': out.append('\f'); break;
                    case 'n': out.append('\n'); break; case 'r': out.append('\r'); break; case 't': out.append('\t'); break;
                    case 'u':
                        if (offset + 4 > input.length()) throw invalid(); int code = 0;
                        for (int i = 0; i < 4; i++) { int digit = Character.digit(input.charAt(offset++), 16); if (digit < 0) throw invalid(); code = (code << 4) | digit; }
                        out.append((char) code); break;
                    default: throw invalid();
                }
            }
            throw invalid();
        }
        private Long integer() {
            int start = offset; while (offset < input.length() && input.charAt(offset) >= '0' && input.charAt(offset) <= '9') offset++;
            if (start == offset || input.charAt(start) == '0' && offset - start > 1) throw invalid();
            try { return Long.valueOf(input.substring(start, offset)); } catch (NumberFormatException e) { throw invalid(); }
        }
        private void space() { while (offset < input.length() && (input.charAt(offset) == ' ' || input.charAt(offset) == '\n' || input.charAt(offset) == '\r' || input.charAt(offset) == '\t')) offset++; }
        private boolean peek(char c) { return offset < input.length() && input.charAt(offset) == c; }
        private void expect(char c) { if (!peek(c)) throw invalid(); offset++; }
    }
}
