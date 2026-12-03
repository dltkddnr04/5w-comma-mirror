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
        if (first == null || first.width != 64 || first.height != 48 || first.ptsUs != 10) {
            throw new AssertionError("Unexpected first picture");
        }
        if (parser.accept(predicted, 9).ptsUs != 11) throw new AssertionError("PTS regressed");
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
}
