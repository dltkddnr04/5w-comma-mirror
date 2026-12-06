package com.nemesis.viewer.diagnostic;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.KeyPairGeneratorSpec;
import android.util.Base64;
import com.nemesis.viewer.LanOfferClient;
import java.math.BigInteger;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.KeyStore;
import java.security.SecureRandom;
import java.util.Calendar;
import javax.crypto.Cipher;
import javax.security.auth.x500.X500Principal;

/** Stores only a keystore-wrapped device credential; Android backup is disabled in the product manifest. */
final class ViewerCredentialVault {
    private static final String ALIAS = "comma-mirror-viewer-v1";
    private static final String PREFS = "viewer_enrollment_v1";
    private static final String CREDENTIAL = "credential_ciphertext";
    private final Context context;
    private final SharedPreferences preferences;

    ViewerCredentialVault(Context context) {
        this.context = context.getApplicationContext();
        this.preferences = this.context.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    synchronized void save(String host, String port, String certificatePem, String deviceId,
                           String credential, String routeInterface) throws Exception {
        ProductConnection.endpoint(host, port);
        ProductConnection.trustStore(certificatePem, host);
        if (routeInterface == null || routeInterface.isEmpty() ||
                !routeInterface.matches("[A-Za-z0-9_.:-]{1,64}")) {
            throw new IllegalArgumentException("Pairing route is invalid");
        }
        if (deviceId == null || !deviceId.matches("[A-Za-z0-9_-]{21}[AQgw]") ||
                !LanOfferClient.isCanonicalBearer(credential)) {
            throw new IllegalArgumentException("Pairing result is invalid");
        }
        byte[] clear = credential.getBytes("US-ASCII");
        Cipher cipher = Cipher.getInstance("RSA/ECB/PKCS1Padding");
        cipher.init(Cipher.ENCRYPT_MODE, keyPair().getPublic());
        String encrypted = Base64.encodeToString(cipher.doFinal(clear), Base64.NO_WRAP);
        if (!preferences.edit().putString("host", host).putString("port", port)
                .putString("certificate_pem", certificatePem).putString("device_id", deviceId)
                .putString("route_interface", routeInterface)
                .putString(CREDENTIAL, encrypted).commit()) {
            throw new IllegalStateException("Pairing could not be saved securely");
        }
    }

    synchronized Record load() throws Exception {
        String encrypted = preferences.getString(CREDENTIAL, null);
        if (encrypted == null) return null;
        if (encrypted.length() > 1024) throw new IllegalStateException("Saved pairing is invalid");
        byte[] ciphertext = Base64.decode(encrypted, Base64.NO_WRAP);
        Cipher cipher = Cipher.getInstance("RSA/ECB/PKCS1Padding");
        cipher.init(Cipher.DECRYPT_MODE, keyPair().getPrivate());
        String credential = new String(cipher.doFinal(ciphertext), "US-ASCII");
        String host = preferences.getString("host", "");
        String port = preferences.getString("port", "");
        String certificate = preferences.getString("certificate_pem", "");
        String deviceId = preferences.getString("device_id", "");
        String routeInterface = preferences.getString("route_interface", "");
        ProductConnection.endpoint(host, port);
        ProductConnection.trustStore(certificate, host);
        if (!LanOfferClient.isCanonicalBearer(credential) ||
                !deviceId.matches("[A-Za-z0-9_-]{21}[AQgw]")) {
            throw new IllegalStateException("Saved pairing is invalid");
        }
        return new Record(host, port, certificate, deviceId, credential, routeInterface);
    }

    synchronized void forget() {
        preferences.edit().clear().commit();
    }

    private KeyPair keyPair() throws Exception {
        KeyStore store = KeyStore.getInstance("AndroidKeyStore");
        store.load(null);
        if (!store.containsAlias(ALIAS)) {
            Calendar start = Calendar.getInstance();
            Calendar end = Calendar.getInstance();
            end.add(Calendar.YEAR, 20);
            KeyPairGenerator generator = KeyPairGenerator.getInstance("RSA", "AndroidKeyStore");
            generator.initialize(new KeyPairGeneratorSpec.Builder(context)
                    .setAlias(ALIAS).setSubject(new X500Principal("CN=Comma Mirror Viewer"))
                    .setSerialNumber(BigInteger.ONE).setStartDate(start.getTime()).setEndDate(end.getTime())
                    .setKeySize(2048).build());
            generator.generateKeyPair();
            store.load(null);
        }
        if (!store.containsAlias(ALIAS)) throw new IllegalStateException("Secure storage is unavailable");
        KeyStore.PrivateKeyEntry entry = (KeyStore.PrivateKeyEntry) store.getEntry(ALIAS, null);
        return new KeyPair(entry.getCertificate().getPublicKey(), entry.getPrivateKey());
    }

    static final class Record {
        final String host, port, certificatePem, deviceId, credential, routeInterface;
        Record(String host, String port, String certificatePem, String deviceId, String credential,
               String routeInterface) {
            this.host = host; this.port = port; this.certificatePem = certificatePem;
            this.deviceId = deviceId; this.credential = credential; this.routeInterface = routeInterface;
        }
    }
}
