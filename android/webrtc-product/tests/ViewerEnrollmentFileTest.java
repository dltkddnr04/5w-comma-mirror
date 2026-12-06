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
        String movedHost = valid.replace("192.168.25.43", "192.168.25.44");
        check("192.168.25.44".equals(ViewerEnrollmentFile.parse(movedHost.getBytes("UTF-8")).host));
        reject(valid.replace("/v1/pair", "/v1/offer"));
        reject(valid.replace("192.168.25.43", "8.8.8.8"));
        reject(valid.replace("8769", "65536"));
        reject(valid.replace(escapedPem, escapedWrongHostPem));
        reject(valid.substring(0, valid.length() - 1) + ",\"credential\":\"not-allowed\"}");
        reject(valid.substring(0, valid.length() - 1) + ",\"host\":\"192.168.25.43\"}");
        reject(valid.replace("192.168.25.43:8769/v1/pair", "192.168.25.44:8769/v1/pair"));
        rejectSan(java.util.Arrays.<Object>asList(Integer.valueOf(7), "192.168.25.44"), "192.168.25.43");
        rejectSan(java.util.Arrays.<Object>asList(Integer.valueOf(7), "192.168.25.43", "192.168.25.44"), "192.168.25.43");
        rejectSan(java.util.Arrays.<Object>asList(Integer.valueOf(2), "sender.local"), "192.168.25.43");
        rejectSan(java.util.Arrays.<Object>asList(Integer.valueOf(7), "fd00::1"), "192.168.25.43");
        rejectSan(java.util.Arrays.<Object>asList(Integer.valueOf(7), "8.8.8.8"), "8.8.8.8");
        java.util.List<java.util.List<?>> bounded = sanRange(ViewerEnrollmentFile.MAX_IP_SAN_COUNT);
        ViewerEnrollmentFile.verifyIpSubjectAlternativeNames(bounded, "10.0.0.1");
        java.util.List<java.util.List<?>> tooMany = sanRange(ViewerEnrollmentFile.MAX_IP_SAN_COUNT + 1);
        rejectSans(tooMany, "10.0.0.1");
        java.util.List<java.util.List<?>> oldTrusted = sanRange(ViewerEnrollmentFile.MAX_TRUSTED_IP_SAN_COUNT);
        ViewerEnrollmentFile.verifyTrustedIpSubjectAlternativeNames(oldTrusted, "10.0.0.1");
        java.util.List<java.util.List<?>> oldOversized = sanRange(ViewerEnrollmentFile.MAX_TRUSTED_IP_SAN_COUNT + 1);
        rejectTrustedSans(oldOversized, "10.0.0.1");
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

    private static void rejectSan(java.util.List<?> san, String host) {
        rejectSans(java.util.Collections.<java.util.List<?>>singletonList(san), host);
    }

    private static java.util.List<java.util.List<?>> sanRange(int count) {
        java.util.List<java.util.List<?>> values = new java.util.ArrayList<java.util.List<?>>();
        for (int i = 1; i <= count; i++) {
            int host = i - 1;
            int third = host / 254;
            int fourth = host % 254 + 1;
            values.add(java.util.Arrays.<Object>asList(Integer.valueOf(7), "10.0." + third + "." + fourth));
        }
        return values;
    }

    private static void rejectTrustedSans(java.util.Collection<java.util.List<?>> sans, String host) {
        try { ViewerEnrollmentFile.verifyTrustedIpSubjectAlternativeNames(sans, host); }
        catch (IllegalArgumentException expected) { return; }
        throw new AssertionError("Oversized existing certificate SAN list was accepted");
    }

    private static void rejectSans(java.util.Collection<java.util.List<?>> sans, String host) {
        try { ViewerEnrollmentFile.verifyIpSubjectAlternativeNames(sans, host); }
        catch (IllegalArgumentException expected) { return; }
        throw new AssertionError("Unsafe certificate SAN list was accepted");
    }

    private static void check(boolean condition) {
        if (!condition) throw new AssertionError("Viewer enrollment did not match the safe export contract");
    }
}
