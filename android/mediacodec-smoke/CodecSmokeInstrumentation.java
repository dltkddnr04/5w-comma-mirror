package com.nemesis.viewer.diagnostic;

import android.app.Activity;
import android.app.Instrumentation;
import android.os.Bundle;

public final class CodecSmokeInstrumentation extends Instrumentation {
    @Override public void onCreate(Bundle args) {
        super.onCreate(args);
        start();
    }

    @Override public void onStart() {
        Bundle result = new Bundle();
        try {
            MediaCodecSmoke.main(new String[0]);
            result.putString("stream", "\nANDROID_MEDIACODEC_INSTRUMENTATION_PASS 64x48\n");
            finish(Activity.RESULT_OK, result);
        } catch (Exception | AssertionError e) {
            result.putString("stream", "\n" + e.toString() + "\n");
            finish(Activity.RESULT_CANCELED, result);
        }
    }
}
