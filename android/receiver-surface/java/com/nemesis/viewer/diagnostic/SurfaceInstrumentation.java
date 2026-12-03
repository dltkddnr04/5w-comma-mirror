package com.nemesis.viewer.diagnostic;

import android.app.Activity;
import android.app.Instrumentation;
import android.content.Intent;
import android.os.Bundle;
import android.os.SystemClock;

public final class SurfaceInstrumentation extends Instrumentation {
    @Override public void onCreate(Bundle arguments) {
        super.onCreate(arguments);
        start();
    }

    @Override public void onStart() {
        Bundle result = new Bundle();
        ReceiverSurfaceActivity activity = null;
        int status = Activity.RESULT_CANCELED;
        try {
            Intent intent = new Intent(getTargetContext(), ReceiverSurfaceActivity.class);
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            activity = (ReceiverSurfaceActivity) startActivitySync(intent);
            long first = waitForRender(activity, 0);
            ReceiverSurfaceActivity screen = activity;
            runOnMainSync(screen::reattachView);
            waitForRelease(activity, first);
            long second = waitForRender(activity, first);
            runOnMainSync(screen::finish);
            waitForRelease(activity, second);
            activity = null;
            result.putString("stream", "\nANDROID_SURFACE_REATTACH_PASS\n");
            status = Activity.RESULT_OK;
        } catch (Exception | AssertionError failure) {
            result.putString("stream", "\nSurface smoke failed: " + failure + "\n");
        } finally {
            if (activity != null) runOnMainSync(activity::finish);
            finish(status, result);
        }
    }

    private static long waitForRender(ReceiverSurfaceActivity activity, long after) {
        long deadline = SystemClock.elapsedRealtime() + 12000;
        while (SystemClock.elapsedRealtime() < deadline) {
            long rendered = activity.renderedGeneration();
            if (rendered > after) return rendered;
            SystemClock.sleep(25);
        }
        throw new AssertionError("TextureView did not update in generation after " + after);
    }

    private static void waitForRelease(ReceiverSurfaceActivity activity, long retired) {
        long deadline = SystemClock.elapsedRealtime() + 5000;
        while (SystemClock.elapsedRealtime() < deadline) {
            if (activity.releasedGeneration() >= retired) return;
            SystemClock.sleep(25);
        }
        throw new AssertionError("Surface did not release in generation " + retired);
    }
}
