package com.nemesis.viewer.diagnostic;

import java.nio.charset.Charset;
import java.io.ByteArrayOutputStream;
import java.io.FileInputStream;
import java.io.IOException;

/** Host-side contract tests for an explicitly selected viewer enrollment export. */
public final class ViewerEnrollmentFileTest {
    private static final Charset UTF8 = Charset.forName("UTF-8");
    private static final String HOST = "192.168.25.43";
    private static final String PORT = "8769";
    private static final String ENDPOINT = "https://192.168.25.43:8769/v1/offer";
    // Canonical unpadded base64url of 32 bytes; static so this test compiles
    // against the API 19 android.jar (java.util.Base64 is newer on Android).
    private static final String TOKEN = "MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE";

    public static void main(String[] args) throws Exception {
        String certificate = new String(readFile(args[0]), UTF8);
        String wrongSan = new String(readFile(args[1]), UTF8);

        ViewerEnrollmentFile.Imported imported = parse(document(HOST, PORT, ENDPOINT, TOKEN, certificate));
        check(HOST.equals(imported.host), "host");
        check(imported.port == 8769, "port");
        check(TOKEN.equals(imported.credential), "credential");
        check(certificate.trim().equals(imported.certificatePem), "certificate");

        reject(document("8.8.8.8", PORT, "https://8.8.8.8:8769/v1/offer", TOKEN, certificate));
        reject(document(HOST, PORT, "https://192.168.25.44:8769/v1/offer", TOKEN, certificate));
        reject(document(HOST, "0", "https://192.168.25.43:0/v1/offer", TOKEN, certificate));
        reject(document(HOST, PORT, ENDPOINT, repeat('A', 42) + "!", certificate));
        reject(document(HOST, PORT, ENDPOINT, TOKEN, wrongSan));
        reject("{" + fields(HOST, PORT, ENDPOINT, TOKEN, certificate) +
                ",\"schema\":1}"); // duplicate member
        reject("{" + fields(HOST, PORT, ENDPOINT, TOKEN, certificate) +
                ",\"unexpected\":true}");
        reject("{" + fields(HOST, PORT, ENDPOINT, TOKEN, certificate).replace("\"schema\":1", "\"schema\":2") + "}");
        reject("{" + fields(HOST, PORT, ENDPOINT, TOKEN, "not a certificate") + "}");
        reject(repeat(' ', 65536));

        // The bad secret is input only. Rejections are generic and must not
        // echo bearer, certificate, or source JSON into exception messages.
        String secretMarker = "do-not-log-this-secret-marker";
        try {
            ViewerEnrollmentFile.parse(document(HOST, PORT, ENDPOINT, secretMarker, certificate));
            throw new AssertionError("Malformed secret was accepted");
        } catch (Exception expected) {
            check(expected.getMessage() == null || !expected.getMessage().contains(secretMarker),
                    "secret redaction");
        }
        System.out.println("ViewerEnrollmentFileTest: PASS");
    }

    private static String fields(String host, String port, String endpoint, String credential,
                                 String certificate) {
        return "\"schema\":1,\"host\":" + quote(host) + ",\"port\":" + port +
                ",\"endpoint\":" + quote(endpoint) + ",\"credential\":" +
                quote(credential) + ",\"certificate_pem\":" + quote(certificate);
    }

    private static byte[] document(String host, String port, String endpoint, String credential,
                                   String certificate) {
        return ("{" + fields(host, port, endpoint, credential, certificate) + "}").getBytes(UTF8);
    }

    private static String quote(String value) {
        StringBuilder result = new StringBuilder("\"");
        for (int index = 0; index < value.length(); index++) {
            char ch = value.charAt(index);
            if (ch == '"' || ch == '\\') result.append('\\').append(ch);
            else if (ch == '\n') result.append("\\n");
            else if (ch == '\r') result.append("\\r");
            else if (ch == '\t') result.append("\\t");
            else if (ch < 0x20) result.append(String.format("\\u%04x", (int) ch));
            else result.append(ch);
        }
        return result.append('"').toString();
    }

    private static ViewerEnrollmentFile.Imported parse(String json) {
        return parse(json.getBytes(UTF8));
    }

    private static ViewerEnrollmentFile.Imported parse(byte[] json) {
        try {
            return ViewerEnrollmentFile.parse(json);
        } catch (Exception error) {
            throw new IllegalArgumentException("Enrollment rejected", error);
        }
    }

    private static void reject(String json) {
        reject(json.getBytes(UTF8));
    }

    private static void reject(byte[] json) {
        try {
            ViewerEnrollmentFile.parse(json);
        } catch (IllegalArgumentException expected) {
            return;
        } catch (Exception expected) {
            return;
        }
        throw new AssertionError("Invalid enrollment was accepted");
    }

    private static String repeat(char value, int count) {
        StringBuilder result = new StringBuilder(count);
        for (int i = 0; i < count; i++) result.append(value);
        return result.toString();
    }

    private static byte[] readFile(String path) throws IOException {
        FileInputStream input = new FileInputStream(path);
        try {
            ByteArrayOutputStream output = new ByteArrayOutputStream();
            byte[] buffer = new byte[4096];
            int count;
            while ((count = input.read(buffer)) != -1) output.write(buffer, 0, count);
            return output.toByteArray();
        } finally {
            input.close();
        }
    }

    private static void check(boolean passed, String detail) {
        if (!passed) throw new AssertionError("Enrollment contract failed: " + detail);
    }
}
