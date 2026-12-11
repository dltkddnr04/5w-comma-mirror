package com.nemesis.viewer.diagnostic;

import java.io.IOException;
import java.util.Arrays;

public final class AnnexBInputTest {
    public static void main(String[] args) throws Exception {
        byte[] idr = FixtureBytes.hex("00000165888404bc98a00038a327e1fff87a28000afa793aebaebaebaebc");
        AnnexBInput parser = new AnnexBInput();
        if (parser.accept(idr, 1) != null) throw new AssertionError("IDR without SPS/PPS accepted");
        byte[] config = FixtureBytes.hex("000000016742c00adc47b011000003000100000300280f1227800000000168ce0f2c80");
        if (parser.accept(config, 2) != null) throw new AssertionError("Configuration treated as picture");
        byte[] predicted = idr.clone();
        predicted[3] = 0x41;
        if (parser.accept(predicted, 3) != null) throw new AssertionError("Non-IDR started decoder");
        AnnexBInput.Frame first = parser.accept(idr, 10);
        if (first == null || first.width != 64 || first.height != 48 || first.levelIdc != 10 || first.ptsUs != 10) {
            throw new AssertionError("Unexpected first picture");
        }
        AnnexBInput.requireDecoderLevel(first, 31);
        if (parser.accept(predicted, 9).ptsUs != 11) throw new AssertionError("PTS regressed");

        byte[] level32Config = config.clone();
        level32Config[7] = 32;
        AnnexBInput level32Parser = new AnnexBInput();
        level32Parser.accept(level32Config, 1);
        AnnexBInput.Frame level32 = level32Parser.accept(idr, 2);
        if (level32 == null || level32.levelIdc != 32) throw new AssertionError("SPS Level 3.2 not retained");
        AnnexBInput.requireDecoderLevel(level32, 32);
        rejectDecoderLevel(level32, 31, "receiver's advertised decoder capability");
        AnnexBInput.Frame roadMode = new AnnexBInput.Frame(idr, level32.sps, level32.pps,
                1344, 760, 32, 3);
        rejectDecoderLevel(roadMode, 31, "1344x760 requires");
        AnnexBInput.requireDecoderLevel(roadMode, 32);
        AnnexBInput.Frame badRoadLevel = new AnnexBInput.Frame(idr, level32.sps, level32.pps,
                1344, 760, 31, 3);
        rejectDecoderLevel(badRoadLevel, 32, "1344x760 stream must signal");
        AnnexBInput.Frame oversized31 = new AnnexBInput.Frame(idr, first.sps, first.pps,
                1920, 1080, 31, 3);
        rejectDecoderLevel(oversized31, 31, "frame dimensions exceed");
        AnnexBInput.Frame oversized32 = new AnnexBInput.Frame(idr, level32.sps, level32.pps,
                1920, 1080, 32, 3);
        rejectDecoderLevel(oversized32, 32, "frame dimensions exceed");
        reject(parser, new byte[2 * 1024 * 1024 + 1]);
        reject(parser, new byte[] {0, 0, 1, 0x65});
        byte[] changed = Arrays.copyOf(config, config.length);
        changed[7] ^= 1;
        reject(parser, changed);
        System.out.println("AnnexBInputTest: PASS");
    }

    private static void reject(AnnexBInput parser, byte[] data) throws Exception {
        try {
            parser.accept(data, 20);
        } catch (IOException expected) {
            return;
        }
        throw new AssertionError("Malformed or incompatible access unit accepted");
    }

    private static void rejectDecoderLevel(AnnexBInput.Frame frame, int level, String expectedText) throws Exception {
        try {
            AnnexBInput.requireDecoderLevel(frame, level);
        } catch (IOException expected) {
            if (!expected.getMessage().contains(expectedText)) throw expected;
            return;
        }
        throw new AssertionError("Unsupported H.264 mode accepted at decoder level " + level);
    }
}
