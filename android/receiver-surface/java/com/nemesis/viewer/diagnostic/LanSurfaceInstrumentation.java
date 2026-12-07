package com.nemesis.viewer.diagnostic;

import android.app.Activity;
import android.app.Instrumentation;
import android.content.Context;
import android.content.Intent;
import android.os.Bundle;
import android.os.SystemClock;
import android.util.Base64;
import com.nemesis.viewer.Discovery;
import com.nemesis.viewer.LanOfferClient;
import com.nemesis.viewer.LanPairingClient;
import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.security.KeyStore;
import java.security.cert.CertificateFactory;
import org.json.JSONObject;

public final class LanSurfaceInstrumentation extends Instrumentation {
    private interface Check { boolean satisfied(); }

    @Override public void onCreate(Bundle arguments) {
        super.onCreate(arguments);
        start();
    }

    @Override public void onStart() {
        Bundle result = new Bundle();
        ReceiverSurfaceActivity activity = null;
        int status = Activity.RESULT_CANCELED;
        String phase = "provisioning";
        try {
            Context context = getTargetContext();
            JSONObject config = readFixture(context);
            context.deleteFile("lan-fixture.json");
            String local = config.getString("local");
            String endpoint = config.getString("endpoint");
            String pairingEndpoint = config.getString("pairing_endpoint");
            String pairingPin = config.getString("pairing_pin");
            String wrongPin = config.getString("wrong_pairing_pin");
            Discovery.NetworkRoute pairingRoute = Discovery.routeForHost(
                    new java.net.URL(pairingEndpoint).getHost());
            KeyStore trust = trust(config.getString("cert"));
            KeyStore unrelated = trust(config.getString("unrelated_cert"));
            Intent intent = new Intent(context, ReceiverSurfaceActivity.class);
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            intent.putExtra("lan-fixture", true);
            activity = (ReceiverSurfaceActivity) startActivitySync(intent);
            ReceiverSurfaceActivity screen = activity;

            phase = "untrusted certificate rejection";
            rejectedPair(pairingEndpoint, unrelated, pairingRoute, pairingPin, 0);
            noFrames(screen);

            phase = "wrong one-time PIN rejection";
            rejectedPair(pairingEndpoint, trust, pairingRoute, wrongPin, 401);

            phase = "successful one-time pairing";
            LanPairingClient.Result paired = new LanPairingClient(pairingEndpoint, trust, pairingRoute).pair(pairingPin);

            phase = "wrong enrolled credential rejection";
            String wrongCredential = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";
            if (!LanOfferClient.isCanonicalBearer(wrongCredential)) throw new AssertionError("Invalid negative fixture");
            runOnMainSync(() -> screen.useAuthenticatedPeer(local, endpoint, wrongCredential, trust, "ui"));
            await(() -> "authentication_failed".equals(screen.visibleState()), 10000);
            noFrames(screen);

            phase = "authenticated Surface frame";
            runOnMainSync(() -> screen.useAuthenticatedPeer(local, endpoint, paired.credential, trust, "ui"));
            await(() -> screen.renderedFrames() >= 2, 12000);

            phase = "stale video covered";
            long staleBefore = screen.staleClears();
            try (java.io.OutputStream signal = context.openFileOutput("lan-pause", Context.MODE_PRIVATE)) {
                signal.write(1);
            }
            await(() -> screen.staleClears() > staleBefore, 7000);
            long framesBefore = screen.renderedFrames();

            phase = "authenticated reconnect frame";
            try (java.io.OutputStream signal = context.openFileOutput("lan-resume", Context.MODE_PRIVATE)) {
                signal.write(1);
            }
            await(() -> screen.renderedFrames() > framesBefore, 14000);

            phase = "final Surface release";
            long generation = screen.renderedGeneration();
            runOnMainSync(screen::finish);
            await(() -> screen.releasedGeneration() >= generation, 5000);
            activity = null;
            result.putString("stream", "\nANDROID_LAN_SURFACE_PASS TLS_REJECT PIN_REJECT AUTH_REJECT RENDER STALE RECONNECT\n");
            status = Activity.RESULT_OK;
        } catch (Exception | AssertionError failure) {
            result.putString("stream", "\nLAN Surface failed at " + phase + " (" +
                    failure.getClass().getSimpleName() + ")\n");
        } finally {
            if (activity != null) runOnMainSync(activity::finish);
            finish(status, result);
        }
    }

    private static JSONObject readFixture(Context context) throws Exception {
        try (InputStream input = context.openFileInput("lan-fixture.json");
             ByteArrayOutputStream bytes = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[1024];
            int count;
            while ((count = input.read(buffer)) != -1) {
                if (bytes.size() + count > 16384) throw new IllegalArgumentException("Fixture exceeds limit");
                bytes.write(buffer, 0, count);
            }
            return new JSONObject(bytes.toString("UTF-8"));
        }
    }

    private static KeyStore trust(String encodedCertificate) throws Exception {
        KeyStore trust = KeyStore.getInstance(KeyStore.getDefaultType());
        trust.load(null);
        byte[] certificate = Base64.decode(encodedCertificate, Base64.NO_WRAP);
        trust.setCertificateEntry("fixture", CertificateFactory.getInstance("X.509")
                .generateCertificate(new ByteArrayInputStream(certificate)));
        return trust;
    }

    private static void rejectedPair(String endpoint, KeyStore trust, Discovery.NetworkRoute route,
                                     String pin, int expectedStatus) throws Exception {
        try {
            new LanPairingClient(endpoint, trust, route).pair(pin);
        } catch (LanPairingClient.PairingRejectedException rejected) {
            if (rejected.status == expectedStatus) return;
            throw new AssertionError("Pairing returned an unexpected HTTP status");
        } catch (javax.net.ssl.SSLHandshakeException rejected) {
            if (expectedStatus == 0) return;
            throw rejected;
        } catch (java.io.IOException rejected) {
            if (expectedStatus == 0) {
                for (Throwable cause = rejected; cause != null; cause = cause.getCause())
                    if (cause instanceof javax.net.ssl.SSLHandshakeException) return;
                throw new AssertionError("Untrusted certificate did not fail during the TLS handshake");
            }
            throw new AssertionError("Pairing did not return the expected HTTP rejection");
        }
        throw new AssertionError("Pairing request unexpectedly succeeded");
    }

    private static void noFrames(ReceiverSurfaceActivity screen) {
        SystemClock.sleep(300);
        if (screen.renderedFrames() != 0) throw new AssertionError("Unauthorized frame");
    }

    private static void await(Check check, long millis) {
        long deadline = SystemClock.elapsedRealtime() + millis;
        while (SystemClock.elapsedRealtime() < deadline) {
            if (check.satisfied()) return;
            SystemClock.sleep(25);
        }
        throw new AssertionError("Timed out");
    }
}
