package webrtcmirror

import (
	"crypto/tls"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func testLANDevices(t *testing.T) (*DeviceRegistry, *PairingManager, string) {
	t.Helper()
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	registry, err := OpenDeviceRegistry(filepath.Join(dir, "devices.json"))
	if err != nil {
		t.Fatal(err)
	}
	_, credential, err := registry.Pair(PairingBrowser)
	if err != nil {
		t.Fatal(err)
	}
	return registry, NewPairingManager(), credential
}

func TestLANOfferGateBoundaries(t *testing.T) {
	bind := netip.MustParseAddrPort("192.0.2.3:8767")
	scope := netip.MustParsePrefix("192.0.2.0/24")
	registry, pairing, credential := testLANDevices(t)
	h := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "" {
			t.Fatal("credentials forwarded into signaling handler")
		}
		w.WriteHeader(http.StatusNoContent)
	})
	if _, err := NewLANOfferGate(bind, scope, registry, pairing, h, func() {}); err == nil {
		t.Fatal("non-private bind was accepted")
	}
	bind = netip.MustParseAddrPort("192.168.200.3:8767")
	scope = netip.MustParsePrefix("192.168.200.0/24")
	closeCount := 0
	gate, err := NewLANOfferGate(bind, scope, registry, pairing, h, func() { closeCount++ })
	if err != nil {
		t.Fatal(err)
	}
	offer := `{"offer":{"type":"offer","sdp":"fixture"},"feeds":[{"id":"ui","profile":"primary"}]}`
	makeReq := func(body string) *http.Request {
		r := httptest.NewRequest(http.MethodPost, "https://"+bind.String()+"/v1/offer", strings.NewReader(body))
		r.RemoteAddr = "192.168.200.5:37640"
		r.Header.Set("Authorization", "Bearer "+credential)
		r.Header.Set("Origin", "https://"+bind.String())
		r.Header.Set("Content-Type", "application/json")
		r.TLS = &tls.ConnectionState{Version: tls.VersionTLS12, HandshakeComplete: true}
		return r
	}
	run := func(r *http.Request, want int) {
		t.Helper()
		w := httptest.NewRecorder()
		gate.ServeHTTP(w, r)
		if w.Code != want {
			t.Fatalf("got HTTP %d, wanted %d: %s", w.Code, want, w.Body.String())
		}
		if w.Header().Get("Cache-Control") != "no-store" {
			t.Fatal("missing no-store")
		}
	}
	run(makeReq(offer), http.StatusNoContent)
	r := makeReq(offer)
	r.TLS = nil
	run(r, http.StatusForbidden)
	r = makeReq(offer)
	r.RemoteAddr = "192.168.201.5:37640"
	r.Header.Set("X-Forwarded-For", "192.168.200.5")
	run(r, http.StatusForbidden)
	r = makeReq(offer)
	r.Header.Set("Origin", "https://example.invalid")
	run(r, http.StatusForbidden)
	r = makeReq(offer)
	r.Header.Set("Authorization", "Bearer invalid")
	run(r, http.StatusUnauthorized)
	r = makeReq(offer)
	r.Header.Add("Authorization", "Bearer another")
	run(r, http.StatusUnauthorized)
	r = makeReq(offer)
	r.URL.Path = "/dev/ingest/ui"
	run(r, http.StatusNotFound)
	r = makeReq(offer)
	r.URL.RawQuery = "token=not-in-a-url"
	run(r, http.StatusNotFound)
	run(makeReq(strings.Replace(offer, `"ui"`, `"driver"`, 1)), http.StatusForbidden)
	run(makeReq(offer+"{}"), http.StatusBadRequest)
	r = makeReq(strings.Repeat(" ", MaxSignalingBody+1))
	r.ContentLength = -1
	run(r, http.StatusRequestEntityTooLarge)
	gate.Revoke()
	gate.Revoke()
	if closeCount != 1 {
		t.Fatalf("closed peers %d times", closeCount)
	}
	run(makeReq(offer), http.StatusServiceUnavailable)
}

func TestLANGateShutdownDrainsAuthorizedSignalingAndRejectsNewPairing(t *testing.T) {
	registry := newTestDeviceRegistry(t)
	device, credential, err := registry.Pair(PairingBrowser)
	if err != nil {
		t.Fatal(err)
	}
	entered, release := make(chan struct{}), make(chan struct{})
	handler := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		close(entered)
		<-release
		w.WriteHeader(http.StatusNoContent)
	})
	bind := netip.MustParseAddrPort("192.168.200.3:8769")
	gate, err := NewLANOfferGate(bind, netip.MustParsePrefix("192.168.200.0/24"), registry,
		NewPairingManager(), handler, func() {})
	if err != nil {
		t.Fatal(err)
	}
	makeRequest := func(path, body string) *http.Request {
		r := httptest.NewRequest(http.MethodPost, "https://"+bind.String()+path, strings.NewReader(body))
		r.RemoteAddr = "192.168.200.5:44000"
		r.Header.Set("Origin", "https://"+bind.String())
		r.Header.Set("Content-Type", "application/json")
		r.TLS = &tls.ConnectionState{Version: tls.VersionTLS12, HandshakeComplete: true}
		if path == "/v1/offer" {
			r.Header.Set("Authorization", "Bearer "+credential)
		}
		return r
	}
	response := httptest.NewRecorder()
	serveDone := make(chan struct{})
	go func() {
		gate.ServeHTTP(response, makeRequest("/v1/offer",
			`{"offer":{"type":"offer","sdp":"fixture"},"feeds":[{"id":"ui","profile":"primary"}]}`))
		close(serveDone)
	}()
	<-entered
	revokeDone := make(chan struct{})
	go func() { gate.Revoke(); close(revokeDone) }()
	select {
	case <-revokeDone:
		t.Fatal("listener revoke returned while an authorized offer was still establishing")
	case <-time.After(25 * time.Millisecond):
	}
	close(release)
	<-serveDone
	<-revokeDone
	if response.Code != http.StatusNoContent {
		t.Fatalf("in-flight offer status %d", response.Code)
	}
	pair := makeRequest("/v1/pair", `{"schema":1,"pin":"12345678"}`)
	denied := httptest.NewRecorder()
	gate.ServeHTTP(denied, pair)
	if denied.Code != http.StatusServiceUnavailable {
		t.Fatalf("pairing after listener revoke returned %d", denied.Code)
	}
	if !validDeviceID(device.ID) {
		t.Fatal("fixture device id invalid")
	}
}

func TestLANPairingThenPerDeviceOfferAndRevocation(t *testing.T) {
	registry := newTestDeviceRegistry(t)
	pairing := NewPairingManager()
	code, _, err := pairing.Issue(PairingBrowser)
	if err != nil {
		t.Fatal(err)
	}
	bind := netip.MustParseAddrPort("192.168.200.3:8769")
	scope := netip.MustParsePrefix("192.168.200.0/24")
	offerHits := 0
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		offerHits++
		if r.Header.Get("Authorization") != "" {
			t.Fatal("credential leaked to peer handler")
		}
		if id := LANDeviceID(r.Context()); !validDeviceID(id) {
			t.Fatalf("missing authenticated device context: %q", id)
		}
		w.WriteHeader(http.StatusNoContent)
	})
	gate, err := NewLANOfferGate(bind, scope, registry, pairing, handler, func() {})
	if err != nil {
		t.Fatal(err)
	}
	request := func(path, method, body string) *httptest.ResponseRecorder {
		r := httptest.NewRequest(method, "https://"+bind.String()+path, strings.NewReader(body))
		r.RemoteAddr = "192.168.200.5:43000"
		r.Header.Set("Origin", "https://"+bind.String())
		r.Header.Set("Content-Type", "application/json")
		r.TLS = &tls.ConnectionState{Version: tls.VersionTLS12, HandshakeComplete: true}
		w := httptest.NewRecorder()
		gate.ServeHTTP(w, r)
		return w
	}
	wrong := request("/v1/pair", http.MethodPost, `{"schema":1,"pin":"00000000","client_type":"browser"}`)
	if wrong.Code != http.StatusUnauthorized {
		t.Fatalf("wrong PIN status %d", wrong.Code)
	}
	wrongTarget := request("/v1/pair", http.MethodPost, `{"schema":1,"pin":"`+code+`","client_type":"gen5w"}`)
	if wrongTarget.Code != http.StatusUnauthorized || !pairing.Active() || pairing.ActiveTarget() != PairingBrowser {
		t.Fatalf("wrong client type did not remain denied with PIN purpose unchanged: status=%d target=%q", wrongTarget.Code, pairing.ActiveTarget())
	}
	paired := request("/v1/pair", http.MethodPost, `{"schema":1,"pin":"`+code+`","client_type":"browser"}`)
	if paired.Code != http.StatusOK || paired.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("pair response %d: %s", paired.Code, paired.Body.String())
	}
	var result pairResponse
	if err := json.Unmarshal(paired.Body.Bytes(), &result); err != nil || !validDeviceID(result.DeviceID) || !validBearer(result.Credential) || result.ClientType != PairingBrowser {
		t.Fatalf("invalid pairing result: %#v %v", result, err)
	}
	offer := `{"offer":{"type":"offer","sdp":"fixture"},"feeds":[{"id":"ui","profile":"primary"}]}`
	r := httptest.NewRequest(http.MethodPost, "https://"+bind.String()+"/v1/offer", strings.NewReader(offer))
	r.RemoteAddr = "192.168.200.5:43000"
	r.Header.Set("Origin", "https://"+bind.String())
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer "+result.Credential)
	r.TLS = &tls.ConnectionState{Version: tls.VersionTLS12, HandshakeComplete: true}
	w := httptest.NewRecorder()
	gate.ServeHTTP(w, r)
	if w.Code != http.StatusNoContent {
		t.Fatalf("paired offer status %d: %s", w.Code, w.Body.String())
	}
	wideOffer := `{"offer":{"type":"offer","sdp":"fixture"},"feeds":[{"id":"wide","profile":"primary"}]}`
	r = httptest.NewRequest(http.MethodPost, "https://"+bind.String()+"/v1/offer", strings.NewReader(wideOffer))
	r.RemoteAddr = "192.168.200.5:43000"
	r.Header.Set("Origin", "https://"+bind.String())
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer "+result.Credential)
	r.TLS = &tls.ConnectionState{Version: tls.VersionTLS12, HandshakeComplete: true}
	w = httptest.NewRecorder()
	gate.ServeHTTP(w, r)
	if w.Code != http.StatusForbidden {
		t.Fatalf("default UI-only device got road access: %d", w.Code)
	}
	if offerHits != 1 {
		t.Fatalf("forbidden road offer reached handler; hits=%d", offerHits)
	}
	// A denied thumbnail offer must not affect the existing UI offer path.
	r = httptest.NewRequest(http.MethodPost, "https://"+bind.String()+"/v1/offer", strings.NewReader(offer))
	r.RemoteAddr = "192.168.200.5:43000"
	r.Header.Set("Origin", "https://"+bind.String())
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer "+result.Credential)
	r.TLS = &tls.ConnectionState{Version: tls.VersionTLS12, HandshakeComplete: true}
	w = httptest.NewRecorder()
	gate.ServeHTTP(w, r)
	if w.Code != http.StatusNoContent || offerHits != 2 {
		t.Fatalf("UI offer was not preserved after road denial: status=%d hits=%d", w.Code, offerHits)
	}
	if err := registry.CompareAndSetScope(result.DeviceID, "ui", 0, "road"); err != nil {
		t.Fatal(err)
	}
	r = httptest.NewRequest(http.MethodPost, "https://"+bind.String()+"/v1/offer", strings.NewReader(wideOffer))
	r.RemoteAddr = "192.168.200.5:43000"
	r.Header.Set("Origin", "https://"+bind.String())
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer "+result.Credential)
	r.TLS = &tls.ConnectionState{Version: tls.VersionTLS12, HandshakeComplete: true}
	w = httptest.NewRecorder()
	gate.ServeHTTP(w, r)
	if w.Code != http.StatusNoContent {
		t.Fatalf("owner-granted road offer status %d", w.Code)
	}
	clientEscalation := `{"offer":{"type":"offer","sdp":"fixture"},"feeds":[{"id":"wide","profile":"primary"}],"scope":"road"}`
	r = httptest.NewRequest(http.MethodPost, "https://"+bind.String()+"/v1/offer", strings.NewReader(clientEscalation))
	r.RemoteAddr = "192.168.200.5:43000"
	r.Header.Set("Origin", "https://"+bind.String())
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer "+result.Credential)
	r.TLS = &tls.ConnectionState{Version: tls.VersionTLS12, HandshakeComplete: true}
	w = httptest.NewRecorder()
	gate.ServeHTTP(w, r)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("client-supplied scope was not rejected: %d", w.Code)
	}
	if _, err := registry.Revoke(result.DeviceID); err != nil {
		t.Fatal(err)
	}
	r = httptest.NewRequest(http.MethodPost, "https://"+bind.String()+"/v1/offer", strings.NewReader(offer))
	r.RemoteAddr = "192.168.200.5:43000"
	r.Header.Set("Origin", "https://"+bind.String())
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer "+result.Credential)
	r.TLS = &tls.ConnectionState{Version: tls.VersionTLS12, HandshakeComplete: true}
	w = httptest.NewRecorder()
	gate.ServeHTTP(w, r)
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("revoked offer status %d", w.Code)
	}
}

func validBearer(value string) bool {
	raw, err := base64.RawURLEncoding.Strict().DecodeString(value)
	return err == nil && len(raw) == 32 && base64.RawURLEncoding.EncodeToString(raw) == value
}

func TestLANPeerClosePreservesSharedCaptureBroker(t *testing.T) {
	broker := NewBroker()
	defer broker.Close()
	server := NewServer(broker)
	server.lan = &lanICEPolicy{
		bind:          netip.MustParseAddr("192.168.200.3"),
		scope:         netip.MustParsePrefix("192.168.200.0/24"),
		interfaceName: "fixture",
	}
	if _, err := server.newPeerConnectionFor(netip.MustParseAddr("192.168.201.5")); err == nil {
		t.Fatal("remote ICE peer outside the authenticated subnet was accepted")
	}
	server.Close()
	subs, err := broker.Subscribe("ui", Primary)
	if err != nil {
		t.Fatal("closing LAN peers stopped the capture broker:", err)
	}
	subs.Close()
}

func TestLANSignalingRejectsMissingCertificate(t *testing.T) {
	broker := NewBroker()
	defer broker.Close()
	cfg := LANSignalingConfig{
		Bind:      netip.MustParseAddrPort("192.168.200.3:8767"),
		Scope:     netip.MustParsePrefix("192.168.200.0/24"),
		Interface: "fixture",
		Devices:   func() *DeviceRegistry { registry, _, _ := testLANDevices(t); return registry }(),
		Pairing:   NewPairingManager(),
	}
	if _, err := NewLANSignaling(broker, cfg); err == nil || !strings.Contains(err.Error(), "certificate") {
		t.Fatalf("missing TLS certificate was not rejected: %v", err)
	}
}

func TestOptInLANViewerExposesOnlyHardenedStaticAssets(t *testing.T) {
	bind := netip.MustParseAddrPort("192.168.200.3:8769")
	scope := netip.MustParsePrefix("192.168.200.0/24")
	registry, pairing, _ := testLANDevices(t)
	gate, err := NewLANOfferGate(bind, scope, registry, pairing,
		http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
			t.Fatal("static request reached signaling handler")
		}), func() {})
	if err != nil {
		t.Fatal(err)
	}
	check := func(method, path, host, peer string, secure bool, code int) *httptest.ResponseRecorder {
		t.Helper()
		r := httptest.NewRequest(method, "https://"+host+path, nil)
		r.RemoteAddr = peer
		r.TLS = nil
		if secure {
			r.TLS = &tls.ConnectionState{Version: tls.VersionTLS12, HandshakeComplete: true}
		}
		w := httptest.NewRecorder()
		gate.ServeHTTP(w, r)
		if w.Code != code {
			t.Fatalf("%s %s returned %d, want %d", method, path, w.Code, code)
		}
		return w
	}
	peer := "192.168.200.5:54321"
	check("GET", "/", bind.String(), peer, true, 404)
	gate.viewer = true
	for _, path := range []string{"/", "/viewer.css", "/lan-viewer.js"} {
		w := check("GET", path, bind.String(), peer, true, 200)
		if w.Header().Get("Referrer-Policy") != "no-referrer" ||
			w.Header().Get("Cache-Control") != "no-store" ||
			w.Header().Get("Access-Control-Allow-Origin") != "" ||
			!strings.Contains(w.Header().Get("Content-Security-Policy"), "frame-ancestors 'none'") ||
			w.Body.Len() == 0 {
			t.Fatalf("missing restrictions or asset for %s", path)
		}
	}
	for _, path := range []string{"/?anything=x", "/?", "/viewer.js", "/%76iewer.css", "/dev/ingest/ui",
		"/local/v1/readiness", "/local/v1/demand", "/v1/status", "/healthz", "//viewer.css"} {
		check("GET", path, bind.String(), peer, true, 404)
	}
	check("POST", "/", bind.String(), peer, true, 405)
	check("GET", "/", bind.String(), peer, false, 403)
	check("GET", "/", "other.invalid", peer, true, 403)
	check("GET", "/", bind.String(), "192.168.201.5:54321", true, 403)
	check("POST", "/v1/offer", bind.String(), peer, true, 403) // exact Origin still required
	gate.Revoke()
	check("GET", "/", bind.String(), peer, true, 404)
}
