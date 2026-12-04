package com.nemesis.viewer.diagnostic;

import java.util.Arrays;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/** Three public product feed selectors; only the focused feed is live. */
final class FeedSelectorModel {
    static final List<String> FEEDS = Collections.unmodifiableList(
            Arrays.asList("ui", "wide", "narrow"));

    static boolean supports(String feed) {
        return FEEDS.contains(feed);
    }

    /** Public secondary selectors retain canonical order; Driver is a separate passive card. */
    static List<String> secondaryCards(String primary) {
        if (!supports(primary)) throw new IllegalArgumentException("Feed unavailable");
        List<String> result = new ArrayList<>();
        for (String feed : FEEDS) if (!feed.equals(primary)) result.add(feed);
        result.add("driver");
        return Collections.unmodifiableList(result);
    }

    static String title(String feed) {
        switch (feed) {
            case "ui": return "Comma UI";
            case "wide": return "Wide Road";
            case "narrow": return "Narrow Road";
            default: throw new IllegalArgumentException("Feed unavailable");
        }
    }

    static String previewStatus(String feed, String primary) {
        if (!supports(feed) || !supports(primary)) throw new IllegalArgumentException("Feed unavailable");
        return feed.equals(primary) ? "Displayed in main view" : "No live preview · tap to view";
    }

    private FeedSelectorModel() { }
}
