package com.nemesis.viewer.diagnostic;

import java.io.IOException;
import java.util.Arrays;

final class AnnexBInput {
    private static final int MAX_UNIT = 2 * 1024 * 1024;
    private static final int MAX_CONFIG = 4096;
    private byte[] sps;
    private byte[] pps;
    private int spsId;
    private int ppsId = -1;
    private int width;
    private int height;
    private int levelIdc;
    private boolean started;
    private long previousPts = -1;

    static final class Frame {
        final byte[] accessUnit;
        final byte[] sps;
        final byte[] pps;
        final int width;
        final int height;
        final int levelIdc;
        final long ptsUs;

        Frame(byte[] accessUnit, byte[] sps, byte[] pps, int width, int height, int levelIdc, long ptsUs) {
            this.accessUnit = accessUnit;
            this.sps = sps;
            this.pps = pps;
            this.width = width;
            this.height = height;
            this.levelIdc = levelIdc;
            this.ptsUs = ptsUs;
        }
    }

    Frame accept(byte[] unit, long clockUs) throws IOException {
        if (unit == null || unit.length < 4 || unit.length > MAX_UNIT || prefix(unit, 0) == 0) {
            throw new IOException("Invalid Annex B access unit size or prefix");
        }
        boolean key = false;
        boolean picture = false;
        for (int start = 0; start < unit.length;) {
            int payload = start + prefix(unit, start);
            int end = payload;
            while (end < unit.length && prefix(unit, end) == 0) end++;
            if (end == payload || (unit[payload] & 0x80) != 0) throw new IOException("Invalid H.264 NAL");
            int type = unit[payload] & 31;
            if (type == 7 || type == 8) {
                if (end - start > MAX_CONFIG) throw new IOException("H.264 parameter set exceeds limit");
                byte[] config = new byte[4 + end - payload];
                config[3] = 1;
                System.arraycopy(unit, payload, config, 4, end - payload);
                if (type == 7 && !Arrays.equals(sps, config)) {
                    if (started) throw new IOException("SPS changed during decode attempt");
                    readSps(new Bits(unit, payload + 1, end));
                    sps = config;
                    pps = null;
                    ppsId = -1;
                } else if (type == 8 && !Arrays.equals(pps, config)) {
                    if (started) throw new IOException("PPS changed during decode attempt");
                    Bits bits = new Bits(unit, payload + 1, end);
                    int id = bits.ue(255);
                    if (sps != null && bits.ue(31) == spsId) {
                        pps = config;
                        ppsId = id;
                    }
                }
            } else if (type == 1 || type == 5) {
                Bits slice = new Bits(unit, payload + 1, end);
                slice.ue(65535);
                slice.ue(9);
                if (slice.ue(255) != ppsId) {
                    if (!started) return null;
                    throw new IOException("Unknown picture parameter set");
                }
                picture = true;
                key |= type == 5;
            }
            start = end;
        }
        if (!picture || (!started && (!key || sps == null || pps == null))) return null;
        long pts = Math.max(Math.max(0, clockUs), previousPts + 1);
        previousPts = pts;
        started = true;
        return new Frame(unit, sps, pps, width, height, levelIdc, pts);
    }

    static void requireDecoderLevel(Frame frame, int maximumLevelIdc) throws IOException {
        if (maximumLevelIdc != 31 && maximumLevelIdc != 32) {
            throw new IOException("Unsupported advertised AVC decoder level");
        }
        boolean roadLevel32Mode = frame.width == 1344 && frame.height == 760;
        if (roadLevel32Mode && maximumLevelIdc < 32) {
            throw new IOException("1344x760 requires a reported AVC Level 3.2 decoder");
        }
        if (roadLevel32Mode && frame.levelIdc != 32) {
            throw new IOException("1344x760 stream must signal AVC Level 3.2");
        }
        if (frame.levelIdc > maximumLevelIdc) {
            throw new IOException("AVC SPS level exceeds the receiver's advertised decoder capability");
        }
        long macroblocks = ((frame.width + 15L) / 16L) * ((frame.height + 15L) / 16L);
        long maxMacroblocksPerFrame = maximumLevelIdc == 31 ? 3600L : 5120L;
        if (macroblocks > maxMacroblocksPerFrame) {
            throw new IOException("AVC frame dimensions exceed the receiver's advertised level");
        }
    }

    private void readSps(Bits bits) throws IOException {
        if (bits.read(8) != 66) throw new IOException("Only Baseline AVC is supported by this probe");
        bits.read(8); // profile_iop / constraint flags
        levelIdc = bits.read(8);
        spsId = bits.ue(31);
        bits.ue(12);
        int order = bits.ue(2);
        if (order == 0) {
            bits.ue(12);
        } else if (order == 1) {
            bits.read(1);
            bits.ue(65535);
            bits.ue(65535);
            int cycle = bits.ue(255);
            for (int index = 0; index < cycle; index++) bits.ue(65535);
        }
        bits.ue(16);
        bits.read(1);
        width = 16 * (bits.ue(255) + 1);
        height = 16 * (bits.ue(135) + 1);
        if (bits.read(1) != 1) throw new IOException("Interlaced AVC is unavailable");
        bits.read(1);
        if (bits.read(1) != 0) {
            width -= 2 * (bits.ue(2048) + bits.ue(2048));
            height -= 2 * (bits.ue(1088) + bits.ue(1088));
        }
        if (width < 16 || height < 16 || height > 2160) throw new IOException("Invalid AVC crop");
    }

    private static int prefix(byte[] data, int offset) {
        if (offset + 2 >= data.length || data[offset] != 0 || data[offset + 1] != 0) return 0;
        if (data[offset + 2] == 1) return 3;
        return offset + 3 < data.length && data[offset + 2] == 0 && data[offset + 3] == 1 ? 4 : 0;
    }

    private static final class Bits {
        private final byte[] data;
        private final int end;
        private int offset;
        private int zeros;
        private int current;
        private int remaining;

        Bits(byte[] data, int offset, int end) {
            this.data = data;
            this.offset = offset;
            this.end = end;
        }

        int read(int count) throws IOException {
            int value = 0;
            for (int bit = 0; bit < count; bit++) {
                if (remaining == 0) {
                    if (zeros == 2 && offset < end && data[offset] == 3) {
                        offset++;
                        zeros = 0;
                    }
                    if (offset == end) throw new IOException("Truncated AVC bitstream");
                    current = data[offset++] & 255;
                    zeros = current == 0 ? Math.min(2, zeros + 1) : 0;
                    remaining = 8;
                }
                value = (value << 1) | ((current >>> --remaining) & 1);
            }
            return value;
        }

        int ue(int max) throws IOException {
            int leading = 0;
            while (read(1) == 0) {
                if (++leading > 16) throw new IOException("AVC syntax value exceeds limit");
            }
            int value = (1 << leading) - 1 + read(leading);
            if (value > max) throw new IOException("AVC syntax value exceeds limit");
            return value;
        }
    }
}
