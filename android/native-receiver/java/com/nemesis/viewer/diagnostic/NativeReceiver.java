package com.nemesis.viewer.diagnostic;

import java.io.IOException;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.List;

final class NativeReceiver implements AutoCloseable {
    static { System.loadLibrary("comma_receiver"); }

    // The attempt worker exclusively owns the handle, including destruction.
    private long handle;

    NativeReceiver(String localAddress, String profileLevelId) throws IOException {
        if (!H264CapabilityPolicy.allowedProfileLevelId(profileLevelId)) {
            throw new IllegalArgumentException("Unsupported H.264 profile-level-id");
        }
        handle = open(localAddress, profileLevelId,
                H264CapabilityPolicy.payloadTypeForProfileLevelId(profileLevelId));
    }
    String localOffer() throws IOException { return offer(active()); }
    void remoteAnswer(String sdp) throws IOException { answer(active(), sdp); }
    byte[] nextAccessUnit() throws IOException { return poll(active()); }

    private long active() {
        if (handle == 0) throw new IllegalStateException("Receiver closed");
        return handle;
    }

    @Override public void close() {
        long owned = handle;
        handle = 0;
        if (owned != 0) destroy(owned);
    }

    private static native long open(String localAddress, String profileLevelId, int payloadType) throws IOException;
    private static native String offer(long handle) throws IOException;
    private static native void answer(long handle, String sdp) throws IOException;
    private static native byte[] poll(long handle) throws IOException;
    private static native void destroy(long handle);

    /** Select only a decoder whose API 19 capabilities explicitly include Baseline Level 3.2. */
    static String level32DecoderFor(String feed, String profile) {
        if (!("wide".equals(feed) || "narrow".equals(feed)) || !"primary".equals(profile)) return null;
        try {
            Class<?> listClass = Class.forName("android.media.MediaCodecList");
            Class<?> profileClass = Class.forName("android.media.MediaCodecInfo$CodecProfileLevel");
            int baseline = profileClass.getField("AVCProfileBaseline").getInt(null);
            int level32 = profileClass.getField("AVCLevel32").getInt(null);
            int count = ((Integer) listClass.getMethod("getCodecCount").invoke(null)).intValue();
            List<H264CapabilityPolicy.Codec> codecs = new ArrayList<H264CapabilityPolicy.Codec>();
            for (int i = 0; i < count; i++) {
                Object info = listClass.getMethod("getCodecInfoAt", Integer.TYPE).invoke(null, i);
                boolean encoder = ((Boolean) info.getClass().getMethod("isEncoder").invoke(info)).booleanValue();
                String[] types = (String[]) info.getClass().getMethod("getSupportedTypes").invoke(info);
                boolean avc = false;
                for (String type : types) if ("video/avc".equalsIgnoreCase(type)) avc = true;
                List<H264CapabilityPolicy.ProfileLevel> levels = new ArrayList<H264CapabilityPolicy.ProfileLevel>();
                if (avc && !encoder) {
                    Method method = info.getClass().getMethod("getCapabilitiesForType", String.class);
                    Object capabilities = method.invoke(info, "video/avc");
                    Object[] reported = (Object[]) capabilities.getClass().getField("profileLevels").get(capabilities);
                    for (Object item : reported) {
                        levels.add(new H264CapabilityPolicy.ProfileLevel(
                                item.getClass().getField("profile").getInt(item),
                                item.getClass().getField("level").getInt(item)));
                    }
                }
                String name = (String) info.getClass().getMethod("getName").invoke(info);
                codecs.add(new H264CapabilityPolicy.Codec(name, encoder, avc,
                        levels.toArray(new H264CapabilityPolicy.ProfileLevel[levels.size()])));
            }
            return H264CapabilityPolicy.select(feed, profile, codecs, baseline, level32);
        } catch (Exception | LinkageError unavailable) {
            // Capability uncertainty retains the conservative Level 3.1 offer.
            return null;
        }
    }

    static final class H264CapabilityPolicy {
        static final String LEVEL_31 = "42e01f";
        static final String LEVEL_32 = "42e020";

        static boolean allowedProfileLevelId(String value) {
            return LEVEL_31.equals(value) || LEVEL_32.equals(value);
        }

        static int payloadTypeForProfileLevelId(String value) {
            if (LEVEL_31.equals(value)) return 102;
            if (LEVEL_32.equals(value)) return 103;
            throw new IllegalArgumentException("Unsupported H.264 profile-level-id");
        }

        static String profileLevelIdFor(String decoderName) {
            return decoderName == null ? LEVEL_31 : LEVEL_32;
        }

        static String select(String feed, String profile, List<Codec> codecs, int baseline, int level32) {
            if (!("wide".equals(feed) || "narrow".equals(feed)) || !"primary".equals(profile)) return null;
            for (Codec codec : codecs) {
                if (codec.encoder || !codec.avc) continue;
                for (ProfileLevel level : codec.levels) {
                    if (level.profile == baseline && level.level >= level32 && codec.name != null &&
                            !codec.name.isEmpty() && codec.name.length() <= 256) return codec.name;
                }
            }
            return null;
        }

        static final class Codec {
            final String name;
            final boolean encoder;
            final boolean avc;
            final ProfileLevel[] levels;
            Codec(String name, boolean encoder, boolean avc, ProfileLevel... levels) {
                this.name = name; this.encoder = encoder; this.avc = avc; this.levels = levels;
            }
        }
        static final class ProfileLevel {
            final int profile;
            final int level;
            ProfileLevel(int profile, int level) { this.profile = profile; this.level = level; }
        }
    }
}
