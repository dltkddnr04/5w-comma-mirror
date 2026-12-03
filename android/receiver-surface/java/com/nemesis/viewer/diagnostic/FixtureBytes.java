package com.nemesis.viewer.diagnostic;

final class FixtureBytes {
    private FixtureBytes() { }

    static byte[] hex(String text) {
        byte[] bytes = new byte[text.length() / 2];
        for (int offset = 0; offset < bytes.length; offset++) {
            bytes[offset] = (byte) Integer.parseInt(text.substring(offset * 2, offset * 2 + 2), 16);
        }
        return bytes;
    }
}
