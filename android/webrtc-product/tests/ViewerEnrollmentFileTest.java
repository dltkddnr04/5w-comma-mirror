package com.nemesis.viewer.diagnostic;

import java.nio.file.Files;
import java.nio.file.Paths;

public final class ViewerEnrollmentFileTest {
    public static void main(String[] args) throws Exception {
        String pem = new String(Files.readAllBytes(Paths.get(args[0])), "US-ASCII").trim();
        String wrongHostPem = new String(Files.readAllBytes(Paths.get(args[1])), "US-ASCII").trim();
        String escapedPem = pem.replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n").replace("\"", "\\\"");
        String escapedWrongHostPem = wrongHostPem.replace("\\", "\\\\").replace("\r", "\\r")
                .replace("\n", "\\n").replace("\"", "\\\"");
        String valid = "{\"schema\":1,\"host\":\"192.168.25.43\",\"port\":8769," +
                "\"endpoint\":\"https://192.168.25.43:8769/v1/pair\",\"certificate_pem\":\"" + escapedPem + "\"}";
        ViewerEnrollmentFile.Imported result = ViewerEnrollmentFile.parse(valid.getBytes("UTF-8"));
        check("192.168.25.43".equals(result.host) && result.port == 8769 && result.certificatePem.contains("BEGIN CERTIFICATE"));
        reject(valid.replace("/v1/pair", "/v1/offer"));
        reject(valid.replace("192.168.25.43", "8.8.8.8"));
        reject(valid.replace("8769", "65536"));
        reject(valid.replace(escapedPem, escapedWrongHostPem));
        reject(valid.substring(0, valid.length() - 1) + ",\"credential\":\"not-allowed\"}");
        reject(valid.substring(0, valid.length() - 1) + ",\"host\":\"192.168.25.43\"}");
        reject(valid.replace("192.168.25.43:8769/v1/pair", "192.168.25.44:8769/v1/pair"));
        reject("{\"schema\":1,\"host\":\"192.168.25.43\",\"port\":8769,\"endpoint\":\"https://192.168.25.43:8769/v1/pair\",\"certificate_pem\":\"x\"}".getBytes("UTF-8"));
        byte[] oversized = new byte[ViewerEnrollmentFile.MAX_BYTES + 1];
        reject(oversized);
        if (valid.contains("credential") || valid.contains("token")) throw new AssertionError("export included a bearer field");
        System.out.println("ViewerEnrollmentFileTest: PASS");
    }

    private static void reject(String text) {
        try { ViewerEnrollmentFile.parse(text.getBytes(java.nio.charset.Charset.forName("UTF-8"))); }
        catch (IllegalArgumentException expected) { return; }
        throw new AssertionError("Unsafe viewer enrollment was accepted");
    }

    private static void reject(byte[] bytes) {
        try { ViewerEnrollmentFile.parse(bytes); }
        catch (IllegalArgumentException expected) { return; }
        throw new AssertionError("Unsafe viewer enrollment was accepted");
    }

    private static void check(boolean condition) {
        if (!condition) throw new AssertionError("Viewer enrollment did not match the safe export contract");
    }
}
