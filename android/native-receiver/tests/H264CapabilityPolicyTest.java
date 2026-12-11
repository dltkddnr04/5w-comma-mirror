package com.nemesis.viewer.diagnostic;

import java.util.Arrays;
import java.util.Collections;

public final class H264CapabilityPolicyTest {
    private static final int BASELINE = 1;
    private static final int HIGH = 8;
    private static final int LEVEL_31 = 512;
    private static final int LEVEL_32 = 1024;

    public static void main(String[] args) {
        NativeReceiver.H264CapabilityPolicy.Codec[] supported = {
                codec("encoder", true, true, BASELINE, LEVEL_32),
                codec("not-avc", false, false, BASELINE, LEVEL_32),
                codec("high-only", false, true, HIGH, LEVEL_51),
                codec("baseline-31", false, true, BASELINE, LEVEL_31),
                codec("baseline-32", false, true, BASELINE, LEVEL_32)
        };
        java.util.List<NativeReceiver.H264CapabilityPolicy.Codec> codecs = Arrays.asList(supported);
        require("baseline-32".equals(NativeReceiver.H264CapabilityPolicy.select("wide", "primary", codecs,
                BASELINE, LEVEL_32)), "did not select reported Baseline Level 3.2 decoder");
        require("baseline-32".equals(NativeReceiver.H264CapabilityPolicy.select("narrow", "primary", codecs,
                BASELINE, LEVEL_32)), "Narrow primary did not select compatible decoder");
        require(NativeReceiver.H264CapabilityPolicy.select("ui", "primary", codecs,
                BASELINE, LEVEL_32) == null, "UI must retain Level 3.1 behavior");
        require(NativeReceiver.H264CapabilityPolicy.select("wide", "secondary", codecs,
                BASELINE, LEVEL_32) == null, "secondary must retain Level 3.1 behavior");
        require(NativeReceiver.H264CapabilityPolicy.select("driver", "primary", codecs,
                BASELINE, LEVEL_32) == null, "Driver must not select Level 3.2");
        require(NativeReceiver.H264CapabilityPolicy.select("wide", "primary", Collections.singletonList(
                codec("baseline-31", false, true, BASELINE, LEVEL_31)), BASELINE, LEVEL_32) == null,
                "Level 3.1 decoder must not be advertised as Level 3.2");
        require(NativeReceiver.H264CapabilityPolicy.allowedProfileLevelId("42e01f"), "Level 3.1 rejected");
        require(NativeReceiver.H264CapabilityPolicy.allowedProfileLevelId("42e020"), "Level 3.2 rejected");
        require(NativeReceiver.H264CapabilityPolicy.payloadTypeForProfileLevelId("42e01f") == 102,
                "Level 3.1 must use its negotiated payload type");
        require(NativeReceiver.H264CapabilityPolicy.payloadTypeForProfileLevelId("42e020") == 103,
                "Level 3.2 must use its negotiated payload type");
        require("42e01f".equals(NativeReceiver.H264CapabilityPolicy.profileLevelIdFor(null)),
                "missing decoder capability must retain Level 3.1");
        require("42e020".equals(NativeReceiver.H264CapabilityPolicy.profileLevelIdFor("baseline-32")),
                "selected Level 3.2 decoder must enable only its matching offer");
        require(!NativeReceiver.H264CapabilityPolicy.allowedProfileLevelId("42e029"), "unsupported level accepted");
        require(!NativeReceiver.H264CapabilityPolicy.allowedProfileLevelId("640020"), "High profile accepted");
        try {
            NativeReceiver.H264CapabilityPolicy.payloadTypeForProfileLevelId("42e029");
            throw new AssertionError("unsupported level got an RTP payload type");
        } catch (IllegalArgumentException expected) { }
        System.out.println("H264CapabilityPolicyTest: PASS");
    }

    private static NativeReceiver.H264CapabilityPolicy.Codec codec(String name, boolean encoder, boolean avc,
                                                                     int profile, int level) {
        return new NativeReceiver.H264CapabilityPolicy.Codec(name, encoder, avc,
                new NativeReceiver.H264CapabilityPolicy.ProfileLevel(profile, level));
    }

    private static final int LEVEL_51 = 32768;

    private static void require(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
