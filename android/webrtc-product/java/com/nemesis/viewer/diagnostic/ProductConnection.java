package com.nemesis.viewer.diagnostic;

import com.nemesis.viewer.LanOfferClient;
import java.io.ByteArrayInputStream;
import java.security.KeyStore;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;

final class ProductConnection {
    final String endpoint;
    final String bearer;
    final KeyStore trust;

    ProductConnection(String host, String port, String bearer, String certificatePem) throws Exception {
        this.endpoint = endpoint(host, port);
        if (!LanOfferClient.isCanonicalBearer(bearer)) {
            throw new IllegalArgumentException("Enter the LAN sender credential");
        }
        if (certificatePem == null || certificatePem.length() > 16384 ||
                !certificatePem.matches("-----BEGIN CERTIFICATE-----[\\sA-Za-z0-9+/=]+-----END CERTIFICATE-----")) {
            throw new IllegalArgumentException("Enter the sender's PEM certificate");
        }
        X509Certificate certificate = (X509Certificate) CertificateFactory.getInstance("X.509")
                .generateCertificate(new ByteArrayInputStream(certificatePem.getBytes("US-ASCII")));
        certificate.checkValidity();
        trust = KeyStore.getInstance(KeyStore.getDefaultType());
        trust.load(null);
        trust.setCertificateEntry("enrolled-sender", certificate);
        this.bearer = bearer;
    }

    static String endpoint(String host, String port) {
        if (!DiagnosticPeer.privateAddress(host)) throw new IllegalArgumentException("Enter a private IPv4 address");
        if (port == null || !port.matches("[1-9][0-9]{0,4}") || Integer.parseInt(port) > 65535) {
            throw new IllegalArgumentException("Enter a port from 1 to 65535");
        }
        return "https://" + host + ("443".equals(port) ? "" : ":" + port) + "/v1/offer";
    }

    static int[] fit(int width, int height, int sourceWidth, int sourceHeight) {
        if (width <= 0 || height <= 0 || sourceWidth <= 0 || sourceHeight <= 0) return new int[]{0, 0};
        if ((long) width * sourceHeight <= (long) height * sourceWidth) {
            return new int[]{width, (int) ((long) width * sourceHeight / sourceWidth)};
        }
        return new int[]{(int) ((long) height * sourceWidth / sourceHeight), height};
    }
}
