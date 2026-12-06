package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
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
	if _, err := net.InterfaceByName("smoke0"); err == nil {
		t.Fatal("client unexpectedly shares the sender interface")
	}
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
	post := func(path string, body []byte, credential string) (*http.Response, error) {
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, origin+path, bytes.NewReader(body))
		if err != nil {
			return nil, err
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Origin", origin)
		if credential != "" {
			req.Header.Set("Authorization", "Bearer "+credential)
		}
		return client.Do(req)
	}
	for {
		response, err := post("/v1/offer", []byte("{}"), strings.Repeat("A", 43))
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
	miciPath := os.Getenv("COMMA_MICI_SOCKET")
	if miciPath == "" {
		t.Fatal("isolated smoke requires the sender-local Mici socket")
	}
	enabled := miciExchange(t, miciPath, `{"schema":1,"action":"set_enabled","enabled":true}`)
	if !enabled.OK || !enabled.Enabled {
		t.Fatal("synthetic fixture could not enable the isolated media gate")
	}
	issued := miciExchange(t, miciPath, `{"schema":1,"action":"issue_pairing","target":"browser"}`)
	if !issued.OK || !validSmokePIN(issued.PairCode) || issued.PairExpiresSeconds <= 0 {
		t.Fatal("Mici did not issue a bounded synthetic pairing PIN")
	}
	wrongPIN := "0" + issued.PairCode[1:]
	if wrongPIN == issued.PairCode {
		wrongPIN = "1" + issued.PairCode[1:]
	}
	wrongBody, _ := json.Marshal(map[string]any{"schema": 1, "pin": wrongPIN, "client_type": "browser"})
	response, err := post("/v1/pair", wrongBody, "")
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != http.StatusUnauthorized {
		t.Fatalf("wrong PIN returned %s", response.Status)
	}
	validBody, _ := json.Marshal(map[string]any{"schema": 1, "pin": issued.PairCode, "client_type": "browser"})
	response, err = post("/v1/pair", validBody, "")
	if err != nil {
		t.Fatal(err)
	}
	if response.StatusCode != http.StatusOK {
		response.Body.Close()
		t.Fatalf("valid PIN returned %s", response.Status)
	}
	var paired struct {
		Schema     int    `json:"schema"`
		ID         string `json:"device_id"`
		Token      string `json:"credential"`
		ClientType string `json:"client_type"`
	}
	if err := json.NewDecoder(response.Body).Decode(&paired); err != nil {
		response.Body.Close()
		t.Fatal(err)
	}
	response.Body.Close()
	if paired.Schema != 1 || paired.ID == "" || !validSmokeBearer(paired.Token) || paired.ClientType != "browser" {
		t.Fatal("pair endpoint returned an invalid device credential")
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
	response, err = post("/v1/offer", body, paired.Token)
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
	if err := fixtureMark(dir, "publish.request"); err != nil {
		t.Fatal(err)
	}
	select {
	case track := <-received:
		if track != webrtc.MimeTypeH264+"/ui" {
			t.Fatalf("unexpected track %s", track)
		}
	case <-ctx.Done():
		t.Fatal("no synthetic H.264 IDR received")
	}
	if err := fixtureMark(dir, "publish.complete"); err != nil {
		t.Fatal(err)
	}
	fmt.Println("LAN_AUTHENTICATED_H264_PASS")
}

func validSmokePIN(value string) bool {
	if len(value) != 8 {
		return false
	}
	for _, r := range value {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

func validSmokeBearer(value string) bool {
	return len(value) == 43 && strings.IndexFunc(value, func(r rune) bool {
		return !((r >= 'A' && r <= 'Z') || (r >= 'a' && r <= 'z') ||
			(r >= '0' && r <= '9') || r == '_' || r == '-')
	}) < 0
}

func fixtureMark(dir, name string) error {
	file, err := os.OpenFile(filepath.Join(dir, name), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	return file.Close()
}

func fixtureMarked(dir, name string) (bool, error) {
	_, err := os.Stat(filepath.Join(dir, name))
	if os.IsNotExist(err) {
		return false, nil
	}
	return err == nil, err
}

// Run only in the sender namespace. There is no LAN-facing publisher fixture.
func TestLANCommandPublisher(t *testing.T) {
	dir := os.Getenv("COMMA_LAN_SMOKE_DIR")
	if dir == "" || os.Getenv("COMMA_LAN_PUBLISHER_SMOKE") != "1" {
		t.Skip("publisher role is started by the isolated LAN smoke harness")
	}
	if _, err := net.InterfaceByName("smoke0"); err != nil {
		t.Fatalf("publisher is outside the sender namespace: %v", err)
	}
	if _, err := net.InterfaceByName("smoke1"); err == nil {
		t.Fatal("publisher unexpectedly shares the client interface")
	}
	deadline := time.Now().Add(25 * time.Second)
	for {
		ready, err := fixtureMarked(dir, "publish.request")
		if err != nil {
			t.Fatal(err)
		}
		if ready {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("client did not request the synthetic fixture")
		}
		time.Sleep(20 * time.Millisecond)
	}
	publisher, err := net.DialTimeout("tcp4", "127.0.0.1:8768", time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer publisher.Close()
	origin := time.Now()
	for sequence := uint64(1); time.Now().Before(deadline); sequence++ {
		done, err := fixtureMarked(dir, "publish.complete")
		if err != nil {
			t.Fatal(err)
		}
		if done {
			fmt.Println("LAN_LOOPBACK_PUBLISHER_PASS")
			return
		}
		record := cmipRecord(0, 1, 0, 0, "lan-smoke")
		binary.BigEndian.PutUint64(record[12:20], sequence)
		binary.BigEndian.PutUint64(record[20:28], uint64(time.Second+time.Since(origin)))
		_ = publisher.SetWriteDeadline(time.Now().Add(time.Second))
		if _, err := publisher.Write(record); err != nil {
			t.Fatal(err)
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatal("client did not acknowledge the synthetic H.264 fixture")
}

// Reuse the real --lan-config sender and the scoped veth from lan-smoke.sh.
// The socket is bound to the client address, and the isolated routing
// table directs the broadcast out the client veth.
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
	if err := udp.SetControlMessage(ipv4.FlagInterface|ipv4.FlagDst, true); err != nil {
		t.Fatal(err)
	}
	destination := &net.UDPAddr{IP: net.IPv4(192, 168, 240, 255), Port: 8770}
	request := make([]byte, 21)
	copy(request, []byte{'C', '5', 'W', 'D', 1})
	if _, err := rand.Read(request[5:]); err != nil {
		t.Fatal(err)
	}
	// A legacy packet on the HTTPS discovery port must not get a reply.
	if _, err := udp.WriteTo(request, nil, destination); err != nil {
		t.Fatal(err)
	}
	buffer := make([]byte, 24)
	_ = packet.SetReadDeadline(time.Now().Add(150 * time.Millisecond))
	if _, _, err := packet.ReadFrom(buffer); err == nil {
		t.Fatal("legacy version was answered by HTTPS discovery")
	} else if timeout, ok := err.(net.Error); !ok || !timeout.Timeout() {
		t.Fatalf("unexpected negative discovery result: %v", err)
	}
	fmt.Println("LAN_DISCOVERY_V1_REJECTED")
	request[4] = 2
	var failure error
	for attempt := 0; attempt < 3; attempt++ {
		if _, err := rand.Read(request[5:]); err != nil {
			t.Fatal(err)
		}
		if _, err := udp.WriteTo(request, nil, destination); err != nil {
			t.Fatal(err)
		}
		_ = packet.SetReadDeadline(time.Now().Add(800 * time.Millisecond))
		n, info, source, err := udp.ReadFrom(buffer)
		if err != nil {
			failure = err
			continue
		}
		addr, ok := source.(*net.UDPAddr)
		if n != 23 || !ok || addr.Port != 8770 || !addr.IP.Equal(net.IPv4(192, 168, 240, 2)) ||
			!bytes.Equal(request, buffer[:21]) || binary.BigEndian.Uint16(buffer[21:23]) != 8769 ||
			info == nil || info.IfIndex != iface.Index || !info.Dst.Equal(clientIP) {
			t.Fatalf("unexpected HTTPS discovery response from %v with interface metadata %v", source, info)
		}
		fmt.Printf("LAN_DIRECTED_DISCOVERY_PASS from=%s on=%s to=%s\n", source, iface.Name, info.Dst)
		return
	}
	t.Fatalf("HTTPS discovery did not respond on scoped veth: %v", failure)
}
