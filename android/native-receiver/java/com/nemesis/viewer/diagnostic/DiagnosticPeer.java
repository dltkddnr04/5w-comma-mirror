package com.nemesis.viewer.diagnostic;

import com.nemesis.viewer.LanOfferClient;
import com.nemesis.viewer.ViewerSession;
import java.io.IOException;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.NetworkInterface;
import java.net.URL;
import java.security.KeyStore;
import java.util.concurrent.atomic.AtomicBoolean;
import org.json.JSONObject;

public final class DiagnosticPeer implements ViewerSession.Peer {
    public interface Decoder extends AutoCloseable {
        // Receives a complete Annex B access unit on the attempt thread.
        // Return a presentation marker only after decoder output is available.
        byte[] decode(byte[] accessUnit) throws IOException;
        @Override void close();
    }

    public interface Attempt { boolean isActive(); }
    public interface DecoderFactory { Decoder open(Attempt attempt) throws IOException; }

    private final AtomicBoolean stopped = new AtomicBoolean();
    private final String localAddress;
    private final String senderAddress;
    private final int senderPort;
    private final String feed;
    private final String profile;
    private final LanOfferClient transport;
    private final DecoderFactory decoders;
    private Thread worker;

    public DiagnosticPeer(String localAddress, String endpoint, String bearer,
                          KeyStore enrolledTrust, String feed, DecoderFactory decoders) throws Exception {
        this(localAddress, endpoint, bearer, enrolledTrust, feed, "primary", decoders, false);
    }

    static DiagnosticPeer routed(String endpoint, String bearer, KeyStore enrolledTrust,
                                 String feed, DecoderFactory decoders) throws Exception {
        return routed(endpoint, bearer, enrolledTrust, feed, "primary", decoders);
    }

    static DiagnosticPeer routed(String endpoint, String bearer, KeyStore enrolledTrust,
                                 String feed, String profile, DecoderFactory decoders) throws Exception {
        return new DiagnosticPeer(null, endpoint, bearer, enrolledTrust, feed, profile, decoders, true);
    }

    private DiagnosticPeer(String localAddress, String endpoint, String bearer,
                          KeyStore enrolledTrust, String feed, String profile,
                          DecoderFactory decoders, boolean routed) throws Exception {
        URL target = new URL(endpoint);
        senderAddress = target.getHost();
        senderPort = target.getPort() == -1 ? target.getDefaultPort() : target.getPort();
        if ((!routed && !privateAddress(localAddress)) || !privateAddress(senderAddress)) {
            throw new IllegalArgumentException("Explicit private IPv4 addresses required");
        }
        if (!"ui".equals(feed) && !"wide".equals(feed) && !"narrow".equals(feed)) {
            throw new IllegalArgumentException("Feed unavailable");
        }
        if (!"primary".equals(profile) && !"secondary".equals(profile)) {
            throw new IllegalArgumentException("Profile unavailable");
        }
        this.localAddress = localAddress;
        this.feed = feed;
        this.profile = profile;
        this.transport = new LanOfferClient(endpoint, bearer, enrolledTrust);
        this.decoders = decoders;
    }

    @Override public synchronized void start(ViewerSession.Callback callback) {
        if (worker != null || stopped.get()) throw new IllegalStateException("Attempt already used");
        worker = new Thread(() -> receive(callback), "comma-receiver-attempt");
        worker.setDaemon(true);
        worker.start();
    }

    @Override public synchronized void close() {
        stopped.set(true);
        if (worker != null && worker != Thread.currentThread()) worker.interrupt();
    }

    private void receive(ViewerSession.Callback callback) {
        try (NativeReceiver peer = new NativeReceiver(localAddress == null ? routedAddress() : localAddress)) {
            String offer = peer.localOffer();
            if (stopped.get()) return;
            byte[] response = transport.postOffer(offer, feed, profile);
            if (stopped.get()) return;
            JSONObject answer = new JSONObject(new String(response, "UTF-8")).getJSONObject("answer");
            if (!"answer".equals(answer.getString("type"))) throw new IOException("Expected an SDP answer");
            String sdp = answer.getString("sdp");
            requireLocalCandidates(sdp, senderAddress);
            peer.remoteAnswer(sdp);
            try (Decoder decoder = decoders.open(() -> !stopped.get())) {
                while (!stopped.get()) {
                    byte[] accessUnit = peer.nextAccessUnit();
                    if (accessUnit == null || stopped.get()) continue;
                    byte[] frame = decoder.decode(accessUnit);
                    if (frame != null && !stopped.get()) callback.onFrame(frame);
                }
            }
        } catch (Exception | LinkageError error) {
            if (!stopped.get()) callback.onClosed(error);
        }
    }

    private String routedAddress() throws IOException {
        String[] pieces = senderAddress.split("\\.");
        byte[] address = new byte[4];
        for (int index = 0; index < address.length; index++) address[index] = (byte) Integer.parseInt(pieces[index]);
        try (DatagramSocket route = new DatagramSocket()) {
            route.connect(InetAddress.getByAddress(address), senderPort);
            InetAddress local = route.getLocalAddress();
            NetworkInterface adapter = NetworkInterface.getByInetAddress(local);
            if (!privateAddress(local.getHostAddress()) || adapter == null || !adapter.isUp() || adapter.isLoopback()) {
                throw new IOException("No active private LAN route");
            }
            return local.getHostAddress();
        }
    }

    static void requireLocalCandidates(String sdp, String remote) throws IOException {
        boolean candidate = false;
        for (String line : sdp.split("\\r\\n|\\n|\\r")) {
            if (line.startsWith("a=candidate:")) {
                String[] fields = line.split("[ \\t]+");
                if (fields.length < 8 || !"udp".equalsIgnoreCase(fields[2]) ||
                        !remote.equals(fields[4]) || !"typ".equals(fields[6]) || !"host".equals(fields[7])) {
                    throw new IOException("ICE candidate outside the enrolled sender");
                }
                candidate = true;
            } else if (line.startsWith("c=") && !line.equals("c=IN IP4 " + remote)
                    && !line.equals("c=IN IP4 0.0.0.0")) {
                throw new IOException("Unexpected SDP connection address");
            }
        }
        if (!candidate) throw new IOException("Missing sender host candidate");
    }

    static boolean privateAddress(String address) {
        if (address == null || !address.matches("(0|[1-9][0-9]{0,2})(\\.(0|[1-9][0-9]{0,2})){3}")) return false;
        String[] octets = address.split("\\.");
        for (String octet : octets) if (Integer.parseInt(octet) > 255) return false;
        int first = Integer.parseInt(octets[0]);
        int second = Integer.parseInt(octets[1]);
        return first == 10 || (first == 172 && second >= 16 && second <= 31) ||
                (first == 192 && second == 168);
    }
}
