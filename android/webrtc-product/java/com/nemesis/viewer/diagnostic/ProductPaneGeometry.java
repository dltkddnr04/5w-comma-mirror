package com.nemesis.viewer.diagnostic;

/** Pure integer layout policy for the Gen5W three-pane product view. */
public final class ProductPaneGeometry {
    private static final int REFERENCE_WIDTH = 1920;
    private static final int REFERENCE_HEIGHT = 720;
    private static final int REFERENCE_RAIL_WIDTH = 80;
    private static final int REFERENCE_GAP = 4;
    private static final int REFERENCE_SECONDARY_WIDTH = 424;

    private ProductPaneGeometry() { }

    /**
     * Computes panes in content pixels. The minimums are supplied by the caller
     * so it can account for display density and the product's touch targets.
     * If all panes cannot meet those minimums, the result requests a primary-
     * only layout and assigns the entire content rectangle to the primary.
     */
    public static Layout calculate(int width, int height, int minRailWidth,
                                   int minPrimaryWidth, int minSecondaryWidth,
                                   int minCardHeight) {
        if (width <= 0 || height <= 0) {
            throw new IllegalArgumentException("content dimensions must be positive");
        }
        if (minRailWidth <= 0 || minPrimaryWidth <= 0 || minSecondaryWidth <= 0
                || minCardHeight <= 0) {
            throw new IllegalArgumentException("pane minimums must be positive");
        }

        int railWidth = Math.max(minRailWidth,
                scaled(width, REFERENCE_RAIL_WIDTH, REFERENCE_WIDTH));
        int secondaryWidth = Math.max(minSecondaryWidth,
                scaled(width, REFERENCE_SECONDARY_WIDTH, REFERENCE_WIDTH));
        int horizontalGap = Math.max(1, scaled(width, REFERENCE_GAP, REFERENCE_WIDTH));
        int verticalGap = Math.max(1, scaled(height, REFERENCE_GAP, REFERENCE_HEIGHT));

        long primaryWidthLong = (long) width - railWidth - secondaryWidth
                - 2L * horizontalGap;
        long minimumTotalHeight = 3L * minCardHeight + 2L * verticalGap;
        if (primaryWidthLong < minPrimaryWidth || minimumTotalHeight > height) {
            return primaryOnly(width, height);
        }

        int primaryWidth = (int) primaryWidthLong;
        int primaryX = railWidth + horizontalGap;
        int secondaryX = primaryX + primaryWidth + horizontalGap;
        int cardSpace = height - 2 * verticalGap;
        int baseCardHeight = cardSpace / 3;
        int remainder = cardSpace % 3;
        // Put odd spare pixels in the middle, then split the rest symmetrically.
        int outerExtra = remainder / 2;
        int middleExtra = remainder % 2;
        int topHeight = baseCardHeight + outerExtra;
        int middleHeight = baseCardHeight + middleExtra;
        int bottomHeight = baseCardHeight + outerExtra;

        int middleY = topHeight + verticalGap;
        int bottomY = middleY + middleHeight + verticalGap;
        if (bottomY + bottomHeight != height || secondaryX + secondaryWidth != width) {
            throw new IllegalStateException("pane partition did not consume the exact content bounds");
        }

        return new Layout(true,
                new Bounds(0, 0, railWidth, height),
                new Bounds(primaryX, 0, primaryWidth, height),
                new Bounds(secondaryX, 0, secondaryWidth, topHeight),
                new Bounds(secondaryX, middleY, secondaryWidth, middleHeight),
                new Bounds(secondaryX, bottomY, secondaryWidth, bottomHeight));
    }

    private static int scaled(int value, int numerator, int denominator) {
        return (int) (((long) value * numerator + denominator / 2L) / denominator);
    }

    private static Layout primaryOnly(int width, int height) {
        Bounds empty = new Bounds(0, 0, 0, 0);
        return new Layout(false, empty, new Bounds(0, 0, width, height), empty, empty, empty);
    }

    public static final class Bounds {
        public final int x;
        public final int y;
        public final int width;
        public final int height;

        private Bounds(int x, int y, int width, int height) {
            this.x = x;
            this.y = y;
            this.width = width;
            this.height = height;
        }

        public int right() { return x + width; }
        public int bottom() { return y + height; }
    }

    public static final class Layout {
        public final boolean multiviewSupported;
        public final Bounds rail;
        public final Bounds primary;
        public final Bounds secondaryTop;
        public final Bounds secondaryMiddle;
        public final Bounds secondaryBottom;

        private Layout(boolean multiviewSupported, Bounds rail, Bounds primary,
                       Bounds secondaryTop, Bounds secondaryMiddle, Bounds secondaryBottom) {
            this.multiviewSupported = multiviewSupported;
            this.rail = rail;
            this.primary = primary;
            this.secondaryTop = secondaryTop;
            this.secondaryMiddle = secondaryMiddle;
            this.secondaryBottom = secondaryBottom;
        }
    }
}
