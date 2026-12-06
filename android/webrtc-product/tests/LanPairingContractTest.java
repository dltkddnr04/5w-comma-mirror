package com.nemesis.viewer;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;

public final class LanPairingContractTest {
    public static void main(String[] args) throws Exception {
        String request = new String(LanPairingClient.pairingRequest("4827-9163"), StandardCharsets.UTF_8);
        check("{\"schema\":1,\"pin\":\"48279163\",\"client_type\":\"gen5w\"}".equals(request),
                "Gen5W request must explicitly identify its enrollment class");
        rejectRequest("1234567");

        String credential = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";
        String good = "{\"schema\":1,\"device_id\":\"AAAAAAAAAAAAAAAAAAAAAA\",\"credential\":\"" +
                credential + "\",\"client_type\":\"gen5w\"}";
        LanPairingClient.Result result = LanPairingClient.parsePairingResponse(
                good.getBytes(StandardCharsets.US_ASCII));
        check("gen5w".equals(result.clientType), "Gen5W response class must be verified");
        rejectResponse(good.replace("gen5w", "browser"));
        rejectResponse(good.replace(",\"client_type\":\"gen5w\"", ""));
        rejectResponse(good.substring(0, good.length() - 1) + ",\"extra\":true}");
        char[] padding = new char[1025];
        Arrays.fill(padding, ' ');
        rejectResponse(good + new String(padding));
        System.out.println("LanPairingContractTest: PASS");
    }

    private static void rejectRequest(String pin) throws Exception {
        try {
            LanPairingClient.pairingRequest(pin);
        } catch (IOException expected) {
            return;
        }
        throw new AssertionError("invalid PIN was accepted");
    }

    private static void rejectResponse(String response) throws Exception {
        try {
            LanPairingClient.parsePairingResponse(response.getBytes(StandardCharsets.US_ASCII));
        } catch (IOException expected) {
            return;
        }
        throw new AssertionError("non-Gen5W pairing response was accepted");
    }

    private static void check(boolean ok, String message) {
        if (!ok) throw new AssertionError(message);
    }
}
