package com.nemesis.viewer.diagnostic;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;

/** Source-level guard for app-owned top-area painting without system-bar changes. */
public final class ProductWindowContractTest {
    public static void main(String[] args) throws Exception {
        if (args.length != 2) throw new AssertionError("manifest and Activity source required");
        String manifest = new String(Files.readAllBytes(Paths.get(args[0])), StandardCharsets.UTF_8);
        String activity = new String(Files.readAllBytes(Paths.get(args[1])), StandardCharsets.UTF_8);

        require(manifest.contains("@android:style/Theme.Holo.NoActionBar"),
                "product theme must not add an ActionBar above content");
        require(activity.contains("getWindow().setBackgroundDrawable(new ColorDrawable(Color.BLACK))"),
                "Activity-owned window background must cover its exposed area in black");
        require(activity.contains("screen.setFitsSystemWindows(false)")
                        && activity.contains("screen.setPadding(0, 0, 0, 0)"),
                "app root must not insert top inset padding into the product layout");
        reject(activity, "FLAG_FULLSCREEN", "app must not hide the system status bar");
        reject(activity, "SYSTEM_UI_FLAG_IMMERSIVE", "app must not force immersive mode");
        reject(activity, "SYSTEM_UI_FLAG_FULLSCREEN", "app must not hide OEM/system UI");
        reject(activity, "FLAG_LAYOUT_FULLSCREEN", "app must not draw over the system status bar");
        reject(activity, "FLAG_LAYOUT_NO_LIMITS", "app must not escape the system-owned content bounds");
        System.out.println("PRODUCT_WINDOW_CONTRACT_PASS");
    }

    private static void require(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }

    private static void reject(String source, String forbidden, String message) {
        if (source.contains(forbidden)) throw new AssertionError(message);
    }
}
