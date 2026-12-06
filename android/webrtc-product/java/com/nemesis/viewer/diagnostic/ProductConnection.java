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
    final String certificatePem;
    final String host;
    final String port;
    final String deviceId;
    final String routeInterface;

    ProductConnection(String host, String port, String bearer, String certificatePem) throws Exception {
        this(host, port, bearer, certificatePem, "", "");
    }

    ProductConnection(String host, String port, String bearer, String certificatePem,
                      String deviceId, String routeInterface) throws Exception {
        this.endpoint = endpoint(host, port);
        if (!LanOfferClient.isCanonicalBearer(bearer)) {
            throw new IllegalArgumentException("Enter the LAN sender credential");
        }
        trust = trustStore(certificatePem, host);
        this.certificatePem = certificatePem;
        this.bearer = bearer;
        this.host = host;
        this.port = port;
        this.deviceId = deviceId == null ? "" : deviceId;
        if (routeInterface != null && !routeInterface.isEmpty() &&
                !routeInterface.matches("[A-Za-z0-9_.:-]{1,64}")) {
            throw new IllegalArgumentException("Invalid enrolled network interface");
        }
        this.routeInterface = routeInterface == null ? "" : routeInterface;
    }

    ProductConnection atEndpoint(String nextHost, String nextPort, String selectedInterface) throws Exception {
        return new ProductConnection(nextHost, nextPort, bearer, certificatePem, deviceId, selectedInterface);
    }

    static KeyStore trustStore(String certificatePem, String expectedHost) throws Exception {
        return trustStore(certificatePem, expectedHost, false);
    }

    static KeyStore trustStoreForEnrollment(String certificatePem, String expectedHost) throws Exception {
        return trustStore(certificatePem, expectedHost, true);
    }

    private static KeyStore trustStore(String certificatePem, String expectedHost, boolean newEnrollment)
            throws Exception {
        int pemLimit = newEnrollment ? ViewerEnrollmentFile.MAX_PEM_CHARS :
                ViewerEnrollmentFile.MAX_TRUSTED_PEM_CHARS;
        if (certificatePem == null || certificatePem.length() > pemLimit ||
                !certificatePem.matches("-----BEGIN CERTIFICATE-----[\\sA-Za-z0-9+/=]+-----END CERTIFICATE-----")) {
            throw new IllegalArgumentException("Enter the sender's PEM certificate");
        }
        if (newEnrollment) ViewerEnrollmentFile.verifyCertificate(certificatePem, expectedHost);
        else ViewerEnrollmentFile.verifyTrustedCertificate(certificatePem, expectedHost);
        X509Certificate certificate = (X509Certificate) CertificateFactory.getInstance("X.509")
                .generateCertificate(new ByteArrayInputStream(certificatePem.getBytes("US-ASCII")));
        certificate.checkValidity();
        KeyStore enrolled = KeyStore.getInstance(KeyStore.getDefaultType());
        enrolled.load(null);
        enrolled.setCertificateEntry("enrolled-sender", certificate);
        return enrolled;
    }

    static String endpoint(String host, String port) {
        if (!DiagnosticPeer.privateAddress(host)) throw new IllegalArgumentException("Enter a private IPv4 address");
        if (port == null || !port.matches("[1-9][0-9]{0,4}") || Integer.parseInt(port) > 65535) {
            throw new IllegalArgumentException("Enter a port from 1 to 65535");
        }
        return "https://" + host + ("443".equals(port) ? "" : ":" + port) + "/v1/offer";
    }

    static String pairingEndpoint(String host, String port) {
        return endpoint(host, port).replace("/v1/offer", "/v1/pair");
    }

    static int[] fit(int width, int height, int sourceWidth, int sourceHeight) {
        if (width <= 0 || height <= 0 || sourceWidth <= 0 || sourceHeight <= 0) return new int[]{0, 0};
        if ((long) width * sourceHeight <= (long) height * sourceWidth) {
            return new int[]{width, (int) ((long) width * sourceHeight / sourceWidth)};
        }
        return new int[]{(int) ((long) height * sourceWidth / sourceHeight), height};
    }
}
