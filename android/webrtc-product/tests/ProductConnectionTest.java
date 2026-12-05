package com.nemesis.viewer.diagnostic;

import java.util.Arrays;

public final class ProductConnectionTest {
    public static void main(String[] args) throws Exception {
        check(ProductConnection.endpoint("192.168.25.43", "8769").equals("https://192.168.25.43:8769/v1/offer"));
        check(ProductConnection.endpoint("10.1.0.2", "443").equals("https://10.1.0.2/v1/offer"));
        check(ProductConnection.pairingEndpoint("192.168.25.43", "8769")
                .equals("https://192.168.25.43:8769/v1/pair"));
        check("48279163".equals(com.nemesis.viewer.LanPairingClient.normalizePin("4827-9163")));
        for (String invalid : new String[]{"127.0.0.1", "8.8.8.8", "sender.local", "192.168.001.1",
                "172.32.0.1", "10.1.0.2/path", "10.1.0.2@host", "10.1.0.256"}) {
            rejected(() -> ProductConnection.endpoint(invalid, "8769"));
        }
        for (String invalid : new String[]{"", "0", "099", "65536", "443?x"}) {
            rejected(() -> ProductConnection.endpoint("10.1.0.2", invalid));
        }
        for (String invalid : new String[]{"", "1234567", "123456789", "12ab-5678", "1234--5678"}) {
            rejected(() -> com.nemesis.viewer.LanPairingClient.normalizePin(invalid));
        }
        rejected(() -> new ProductConnection("10.1.0.2", "8769", "", ""));
        rejected(() -> new ProductConnection("10.1.0.2", "8769",
                "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", ""));
        // 1920x720 Gen5W reference canvas: the portrait-independent aspect
        // policy must not stretch the source to the available full width.
        check(Arrays.equals(new int[]{1608, 720}, ProductConnection.fit(1920, 720, 536, 240)));
        check(Arrays.equals(new int[]{1280, 720}, ProductConnection.fit(1920, 720, 1920, 1080)));
        check(Arrays.equals(new int[]{1408, 630}, ProductConnection.fit(1408, 720, 536, 240)));
        check(Arrays.equals(new int[]{1273, 720}, ProductConnection.fit(1408, 720, 1344, 760)));
        check(Arrays.equals(new int[]{400, 225}, ProductConnection.fit(400, 600, 1920, 1080)));
        check(Arrays.equals(new int[]{0, 0}, ProductConnection.fit(0, 600, 536, 240)));
        System.out.println("ProductConnectionTest: PASS");
    }

    private interface Attempt { void run() throws Exception; }

    private static void rejected(Attempt attempt) throws Exception {
        try {
            attempt.run();
        } catch (IllegalArgumentException expected) {
            return;
        }
        throw new AssertionError("Unsafe input accepted");
    }

    private static void check(boolean passed) {
        if (!passed) throw new AssertionError("Product connection or aspect policy failed");
    }
}
