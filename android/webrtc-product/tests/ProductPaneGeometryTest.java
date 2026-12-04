package com.nemesis.viewer.diagnostic;

public final class ProductPaneGeometryTest {
    private static final int MIN_RAIL = 48;
    private static final int MIN_PRIMARY = 320;
    private static final int MIN_SECONDARY = 160;
    private static final int MIN_CARD = 96;

    public static void main(String[] args) {
        testReferenceCanvas();
        testScaledCanvasesAndExactPartition();
        testPrimaryOnlyFallback();
        testInvalidInputs();
        System.out.println("ProductPaneGeometryTest: PASS");
    }

    private static void testReferenceCanvas() {
        ProductPaneGeometry.Layout layout = calculate(1920, 720);
        check(layout.multiviewSupported, "reference canvas supports multiview");
        rect(layout.rail, 0, 0, 80, 720, "rail");
        rect(layout.primary, 84, 0, 1408, 720, "primary");
        rect(layout.secondaryTop, 1496, 0, 424, 237, "top secondary");
        rect(layout.secondaryMiddle, 1496, 241, 424, 238, "middle secondary");
        rect(layout.secondaryBottom, 1496, 483, 424, 237, "bottom secondary");
        check(layout.primary.right() + 4 == layout.secondaryTop.x, "right horizontal gap is exact");
        check(layout.rail.width + 4 == layout.primary.x, "left horizontal gap is exact");
    }

    private static void testScaledCanvasesAndExactPartition() {
        verifyCanvas(1280, 720);
        verifyCanvas(1365, 768);
        verifyCanvas(2048, 900);

        ProductPaneGeometry.Layout layout = calculate(1280, 720);
        check(layout.rail.width == 53, "rail scales from reference width");
        check(layout.secondaryTop.width == 283, "secondary width scales from reference width");
        check(layout.secondaryTop.x + layout.secondaryTop.width == 1280,
                "scaled right edge ends at exact content width");
        check(layout.secondaryTop.height + layout.secondaryMiddle.height
                        + layout.secondaryBottom.height + 2 * (layout.secondaryMiddle.y - layout.secondaryTop.bottom()) == 720,
                "card heights and gaps consume exact content height");
    }

    private static void verifyCanvas(int width, int height) {
        ProductPaneGeometry.Layout layout = calculate(width, height);
        check(layout.multiviewSupported, "expected multiview support at " + width + "x" + height);
        check(layout.rail.x == 0 && layout.rail.y == 0 && layout.rail.bottom() == height,
                "rail spans content height");
        check(layout.primary.y == 0 && layout.primary.height == height,
                "primary spans content height");
        check(layout.rail.right() < layout.primary.x, "rail and primary do not overlap");
        check(layout.primary.right() < layout.secondaryTop.x, "primary and secondary do not overlap");
        check(layout.secondaryTop.x == layout.secondaryMiddle.x
                        && layout.secondaryTop.x == layout.secondaryBottom.x,
                "secondary cards share one column");
        check(layout.secondaryTop.width == layout.secondaryMiddle.width
                        && layout.secondaryTop.width == layout.secondaryBottom.width,
                "secondary card widths match");
        check(layout.secondaryTop.y == 0 && layout.secondaryBottom.bottom() == height,
                "secondary cards span exact content height");
        check(layout.secondaryTop.bottom() < layout.secondaryMiddle.y
                        && layout.secondaryMiddle.bottom() < layout.secondaryBottom.y,
                "secondary cards have non-overlapping vertical gaps");
    }

    private static void testPrimaryOnlyFallback() {
        ProductPaneGeometry.Layout narrow = calculate(500, 720);
        check(!narrow.multiviewSupported, "too-narrow content requests primary-only mode");
        rect(narrow.primary, 0, 0, 500, 720, "narrow primary fallback");
        check(narrow.rail.width == 0 && narrow.secondaryTop.width == 0,
                "fallback does not retain clipped side panes");

        ProductPaneGeometry.Layout shortCanvas = calculate(1920, 280);
        check(!shortCanvas.multiviewSupported, "too-short content requests primary-only mode");
        rect(shortCanvas.primary, 0, 0, 1920, 280, "short primary fallback");
    }

    private static void testInvalidInputs() {
        rejected(0, 720, MIN_RAIL, MIN_PRIMARY, MIN_SECONDARY, MIN_CARD);
        rejected(1920, -1, MIN_RAIL, MIN_PRIMARY, MIN_SECONDARY, MIN_CARD);
        rejected(1920, 720, 0, MIN_PRIMARY, MIN_SECONDARY, MIN_CARD);
        rejected(1920, 720, MIN_RAIL, MIN_PRIMARY, MIN_SECONDARY, 0);
    }

    private static ProductPaneGeometry.Layout calculate(int width, int height) {
        return ProductPaneGeometry.calculate(width, height, MIN_RAIL, MIN_PRIMARY,
                MIN_SECONDARY, MIN_CARD);
    }

    private static void rect(ProductPaneGeometry.Bounds actual, int x, int y,
                             int width, int height, String label) {
        check(actual.x == x && actual.y == y && actual.width == width && actual.height == height,
                label + " bounds: expected " + x + "," + y + " " + width + "x" + height
                        + ", got " + actual.x + "," + actual.y + " "
                        + actual.width + "x" + actual.height);
    }

    private static void rejected(int width, int height, int rail, int primary,
                                 int secondary, int card) {
        try {
            ProductPaneGeometry.calculate(width, height, rail, primary, secondary, card);
        } catch (IllegalArgumentException expected) {
            return;
        }
        throw new AssertionError("invalid geometry input was accepted");
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
