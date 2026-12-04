package com.nemesis.viewer.diagnostic;

import java.util.Arrays;
import java.util.List;

public final class FeedSelectorModelTest {
    public static void main(String[] args) {
        String[] order = {"ui", "wide", "narrow"};
        if (FeedSelectorModel.FEEDS.size() != order.length) throw new AssertionError("three feeds only");
        for (int primary = 0; primary < order.length; primary++) {
            for (int index = 0; index < order.length; index++) {
                String feed = order[index];
                if (!feed.equals(FeedSelectorModel.FEEDS.get(index))) throw new AssertionError("feed order");
                String state = FeedSelectorModel.previewStatus(feed, order[primary]);
                if (primary == index && !"Displayed in main view".equals(state)) {
                    throw new AssertionError("selected feed status");
                }
                if (primary != index && !"No live preview · tap to view".equals(state)) {
                    throw new AssertionError("thumbnail must not claim to be live");
                }
            }
            List<String> cards = FeedSelectorModel.secondaryCards(order[primary]);
            List<String> expected = primary == 0 ? Arrays.asList("wide", "narrow", "driver")
                    : primary == 1 ? Arrays.asList("ui", "narrow", "driver")
                    : Arrays.asList("ui", "wide", "driver");
            if (!expected.equals(cards)) throw new AssertionError("canonical secondary card order for " + order[primary]);
        }
        if (FeedSelectorModel.supports("driver")) throw new AssertionError("driver must remain unavailable");
        try {
            FeedSelectorModel.previewStatus("driver", "ui");
            throw new AssertionError("private feed preview accepted");
        } catch (IllegalArgumentException expected) {
            // Default-deny is intentional.
        }
        System.out.println("FeedSelectorModelTest: PASS");
    }
}
