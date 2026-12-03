package com.nemesis.viewer.diagnostic;

import android.media.MediaFormat;
import java.nio.ByteBuffer;

public final class MediaCodecSmoke {
    private static final int WIDTH = 64;
    private static final int HEIGHT = 48;
    private static final String SPS = "000000016742c00adc47b011000003000100000300280f122780";
    private static final String PPS = "0000000168ce0f2c80";
    private static final String IDR = "00000165888404bc98a00038a327e1fff87a28000afa793aebaebaebaebc";

    public static void main(String[] args) throws Exception {
        MediaFormat format = MediaFormat.createVideoFormat("video/avc", WIDTH, HEIGHT);
        format.setByteBuffer("csd-0", ByteBuffer.wrap(hex(SPS)));
        format.setByteBuffer("csd-1", ByteBuffer.wrap(hex(PPS)));
        final int[] frames = {0};
        AvcBufferDecoder.decode(format, new AvcBufferDecoder.Input() {
            private boolean sent;

            @Override public byte[] nextAccessUnit() {
                if (sent) return null;
                sent = true;
                return hex(IDR);
            }
        }, (decodedFormat, data) -> {
            checkPixels(decodedFormat, data);
            frames[0]++;
        });
        if (frames[0] != 1) throw new AssertionError("Expected one decoded frame, got " + frames[0]);
        System.out.println("ANDROID_MEDIACODEC_SMOKE_PASS 64x48");
    }

    private static void checkPixels(MediaFormat format, ByteBuffer data) {
        int width = format.getInteger(MediaFormat.KEY_WIDTH);
        int height = format.getInteger(MediaFormat.KEY_HEIGHT);
        int left = value(format, "crop-left", 0);
        int top = value(format, "crop-top", 0);
        int right = value(format, "crop-right", width - 1);
        int bottom = value(format, "crop-bottom", height - 1);
        int stride = value(format, "stride", width);
        int color = format.getInteger(MediaFormat.KEY_COLOR_FORMAT);
        if (right - left + 1 != WIDTH || bottom - top + 1 != HEIGHT ||
                left < 0 || top < 0 || stride <= right || (color != 19 && color != 21)) {
            throw new AssertionError("Unexpected MediaCodec output format: " + format);
        }
        long row = (long) (top + HEIGHT / 2) * stride + left;
        if (row < 0 || row + WIDTH > data.remaining()) throw new AssertionError("Missing luma samples");
        int dark = data.get((int) row + WIDTH / 4) & 255;
        int bright = data.get((int) row + 3 * WIDTH / 4) & 255;
        if (dark > 40 || bright < 200) {
            throw new AssertionError("Unexpected luma samples: " + dark + ", " + bright);
        }
        System.out.println("Decoded luma samples: " + dark + ", " + bright);
    }

    private static int value(MediaFormat format, String key, int fallback) {
        return format.containsKey(key) ? format.getInteger(key) : fallback;
    }

    private static byte[] hex(String text) {
        byte[] bytes = new byte[text.length() / 2];
        for (int offset = 0; offset < bytes.length; offset++) {
            bytes[offset] = (byte) Integer.parseInt(text.substring(offset * 2, offset * 2 + 2), 16);
        }
        return bytes;
    }
}
