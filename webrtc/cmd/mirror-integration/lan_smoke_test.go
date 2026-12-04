package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/pion/webrtc/v4"
	"golang.org/x/net/ipv4"
)

func TestLANCommandSmoke(t *testing.T) {
	dir := os.Getenv("COMMA_LAN_SMOKE_DIR")
	if dir == "" {
		t.Skip("run webrtc/lan-smoke.sh in an isolated Linux network namespace")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, dir+"/sender", "--lan-config", dir+"/lan.json")
	var logs bytes.Buffer
	cmd.Stdout, cmd.Stderr = &logs, &logs
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		cancel()
		_ = cmd.Wait()
		if t.Failed() {
			t.Log(logs.String())
		}
	})
	cert, err := os.ReadFile(dir + "/cert.pem")
	if err != nil {
		t.Fatal(err)
	}
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(cert) {
		t.Fatal("invalid test certificate")
	}
	clientIP := net.IPv4(192, 168, 240, 3)
	dialer := &net.Dialer{LocalAddr: &net.TCPAddr{IP: clientIP}}
	client := &http.Client{Timeout: 4 * time.Second, Transport: &http.Transport{
		DialContext: dialer.DialContext, TLSClientConfig: &tls.Config{RootCAs: roots},
	}}
	defer client.CloseIdleConnections()
	const origin = "https://192.168.240.2:8769"
	post := func(body []byte, token string) (*http.Response, error) {
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, origin+"/v1/offer", bytes.NewReader(body))
		if err != nil {
			return nil, err
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Origin", origin)
		req.Header.Set("Authorization", "Bearer "+base64.RawURLEncoding.EncodeToString([]byte(token)))
		return client.Do(req)
	}
	for {
		response, err := post([]byte("{}"), strings.Repeat("b", 32))
		if err == nil {
			response.Body.Close()
			if response.StatusCode != http.StatusUnauthorized {
				t.Fatalf("bad bearer returned %s", response.Status)
			}
			break
		}
		select {
		case <-ctx.Done():
			t.Fatalf("HTTPS listener unavailable: %v", err)
		case <-time.After(50 * time.Millisecond):
		}
	}
	if os.Getenv("COMMA_LAN_DISCOVERY_SMOKE") == "1" {
		checkHTTPSDiscovery(t, ctx, clientIP)
	}
	engine := webrtc.SettingEngine{}
	engine.SetNetworkTypes([]webrtc.NetworkType{webrtc.NetworkTypeUDP4})
	engine.SetIPFilter(func(ip net.IP) bool { return ip.Equal(clientIP) })
	peer, err := webrtc.NewAPI(webrtc.WithSettingEngine(engine)).NewPeerConnection(webrtc.Configuration{})
	if err != nil {
		t.Fatal(err)
	}
	defer peer.Close()
	received := make(chan string, 1)
	peer.OnTrack(func(track *webrtc.TrackRemote, _ *webrtc.RTPReceiver) {
		for {
			packet, _, err := track.ReadRTP()
			if err != nil {
				return
			}
			if bytes.Equal(packet.Payload, []byte{0x65, 0x01}) {
				received <- track.Codec().MimeType + "/" + track.ID()
				return
			}
		}
	})
	if _, err := peer.AddTransceiverFromKind(webrtc.RTPCodecTypeVideo, webrtc.RTPTransceiverInit{
		Direction: webrtc.RTPTransceiverDirectionRecvonly,
	}); err != nil {
		t.Fatal(err)
	}
	offer, err := peer.CreateOffer(nil)
	if err != nil {
		t.Fatal(err)
	}
	gathered := webrtc.GatheringCompletePromise(peer)
	if err := peer.SetLocalDescription(offer); err != nil {
		t.Fatal(err)
	}
	select {
	case <-gathered:
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	body, err := json.Marshal(map[string]any{
		"offer": peer.LocalDescription(), "feeds": []map[string]string{{"id": "ui", "profile": "primary"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	response, err := post(body, strings.Repeat("a", 32))
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		t.Fatalf("valid offer returned %s", response.Status)
	}
	var answer struct{ Answer webrtc.SessionDescription }
	if err := json.NewDecoder(response.Body).Decode(&answer); err != nil {
		t.Fatal(err)
	}
	if err := peer.SetRemoteDescription(answer.Answer); err != nil {
		t.Fatal(err)
	}
	publisher, err := dialLoopback(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer publisher.Close()
	for sequence := uint64(1); ; sequence++ {
		record := cmipRecord(0, 1, 0, 0, "lan-smoke")
		binary.BigEndian.PutUint64(record[12:20], sequence)
		binary.BigEndian.PutUint64(record[20:28], uint64(time.Second)+sequence*uint64(50*time.Millisecond))
		_ = publisher.SetWriteDeadline(time.Now().Add(time.Second))
		if _, err := publisher.Write(record); err != nil {
			t.Fatal(err)
		}
		select {
		case track := <-received:
			if track != webrtc.MimeTypeH264+"/ui" {
				t.Fatalf("unexpected track %s", track)
			}
			return
		case <-time.After(50 * time.Millisecond):
		case <-ctx.Done():
			t.Fatal("no synthetic H.264 IDR received")
		}
	}
}

// Reuse the real --lan-config sender and the scoped veth from lan-smoke.sh.
// The packet's interface and source address are both explicit.
func checkHTTPSDiscovery(t *testing.T, ctx context.Context, clientIP net.IP) {
	t.Helper()
	iface, err := net.InterfaceByName("smoke1")
	if err != nil {
		t.Fatal(err)
	}
	config := net.ListenConfig{Control: func(_, _ string, raw syscall.RawConn) error {
		var optionErr error
		if err := raw.Control(func(fd uintptr) {
			optionErr = syscall.SetsockoptInt(int(fd), syscall.SOL_SOCKET, syscall.SO_BROADCAST, 1)
		}); err != nil {
			return err
		}
		return optionErr
	}}
	packet, err := config.ListenPacket(ctx, "udp4", net.JoinHostPort(clientIP.String(), "0"))
	if err != nil {
		t.Fatal(err)
	}
	defer packet.Close()
	udp := ipv4.NewPacketConn(packet)
	control := &ipv4.ControlMessage{IfIndex: iface.Index, Src: clientIP}
	destination := &net.UDPAddr{IP: net.IPv4(192, 168, 240, 255), Port: 8770}
	request := make([]byte, 21)
	copy(request, []byte{'C', '5', 'W', 'D', 1})
	// A legacy packet on the HTTPS discovery port must not get a reply.
	if _, err := udp.WriteTo(request, control, destination); err != nil {
		t.Fatal(err)
	}
	buffer := make([]byte, 24)
	_ = packet.SetReadDeadline(time.Now().Add(150 * time.Millisecond))
	if _, _, err := packet.ReadFrom(buffer); err == nil {
		t.Fatal("legacy version was answered by HTTPS discovery")
	} else if timeout, ok := err.(net.Error); !ok || !timeout.Timeout() {
		t.Fatalf("unexpected negative discovery result: %v", err)
	}
	request[4] = 2
	var failure error
	for attempt := 0; attempt < 3; attempt++ {
		binary.BigEndian.PutUint64(request[13:], uint64(attempt+1))
		if _, err := udp.WriteTo(request, control, destination); err != nil {
			t.Fatal(err)
		}
		_ = packet.SetReadDeadline(time.Now().Add(800 * time.Millisecond))
		n, source, err := packet.ReadFrom(buffer)
		if err != nil {
			failure = err
			continue
		}
		addr, ok := source.(*net.UDPAddr)
		if n != 23 || !ok || addr.Port != 8770 || !addr.IP.Equal(net.IPv4(192, 168, 240, 2)) ||
			!bytes.Equal(request, buffer[:21]) || binary.BigEndian.Uint16(buffer[21:23]) != 8769 {
			t.Fatalf("unexpected HTTPS discovery response from %v", source)
		}
		fmt.Println("LAN_DIRECTED_DISCOVERY_PASS")
		return
	}
	t.Fatalf("HTTPS discovery did not respond on scoped veth: %v", failure)
}

func dialLoopback(ctx context.Context) (net.Conn, error) {
	return (&net.Dialer{}).DialContext(ctx, "tcp4", "127.0.0.1:8768")
}
