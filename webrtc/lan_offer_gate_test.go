package webrtcmirror

import (
	"crypto/sha256"
	"crypto/tls"
	"encoding/base64"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"strings"
	"testing"
)

func TestLANOfferGateBoundaries(t *testing.T) {
	bind := netip.MustParseAddrPort("192.0.2.3:8767")
	scope := netip.MustParsePrefix("192.0.2.0/24")
	token := []byte(strings.Repeat("a", 32))
	digest := sha256.Sum256(token)
	h := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "" {
			t.Fatal("credentials forwarded into signaling handler")
		}
		w.WriteHeader(http.StatusNoContent)
	})
	if _, err := NewLANOfferGate(bind, scope, digest, h, func() {}); err == nil {
		t.Fatal("non-private bind was accepted")
	}
	bind = netip.MustParseAddrPort("192.168.200.3:8767")
	scope = netip.MustParsePrefix("192.168.200.0/24")
	closeCount := 0
	gate, err := NewLANOfferGate(bind, scope, digest, h, func() { closeCount++ })
	if err != nil {
		t.Fatal(err)
	}
	offer := `{"offer":{"type":"offer","sdp":"fixture"},"feeds":[{"id":"ui","profile":"primary"}]}`
	makeReq := func(body string) *http.Request {
		r := httptest.NewRequest(http.MethodPost, "https://"+bind.String()+"/v1/offer", strings.NewReader(body))
		r.RemoteAddr = "192.168.200.5:37640"
		r.Header.Set("Authorization", "Bearer "+base64.RawURLEncoding.EncodeToString(token))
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
	run(makeReq(offer), http.StatusUnauthorized)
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
		Bind:        netip.MustParseAddrPort("192.168.200.3:8767"),
		Scope:       netip.MustParsePrefix("192.168.200.0/24"),
		Interface:   "fixture",
		TokenDigest: sha256.Sum256([]byte("test only")),
	}
	if _, err := NewLANSignaling(broker, cfg); err == nil || !strings.Contains(err.Error(), "certificate") {
		t.Fatalf("missing TLS certificate was not rejected: %v", err)
	}
}

func TestOptInLANViewerExposesOnlyHardenedStaticAssets(t *testing.T) {
	bind := netip.MustParseAddrPort("192.168.200.3:8769")
	scope := netip.MustParsePrefix("192.168.200.0/24")
	gate, err := NewLANOfferGate(bind, scope, sha256.Sum256([]byte("fixture only")),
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
