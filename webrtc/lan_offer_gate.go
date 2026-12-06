package webrtcmirror

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net/http"
	"net/netip"
	"strings"
	"sync"
)

// LANOfferGate is the request boundary for a separately configured HTTPS
// signaling listener. It does not bind sockets, enable a LAN ICE interface,
// enroll devices, or make the loopback development server remotely available.
// The listener must bind separately to the configured address and close its
// associated peers (including negotiations) on revocation.
type LANOfferGate struct {
	scope      netip.Prefix
	authority  string
	devices    *DeviceRegistry
	pairing    *PairingManager
	handler    http.Handler
	viewer     bool
	closePeers func()
	mu         sync.Mutex
	serveMu    sync.RWMutex
	revoked    bool
	closeOnce  sync.Once
}

type lanDeviceContextKey struct{}

func LANDeviceID(ctx context.Context) string {
	value, _ := ctx.Value(lanDeviceContextKey{}).(string)
	return value
}

var privateIPv4Blocks = [...]netip.Prefix{
	netip.MustParsePrefix("10.0.0.0/8"),
	netip.MustParsePrefix("172.16.0.0/12"),
	netip.MustParsePrefix("192.168.0.0/16"),
}

func NewLANOfferGate(bind netip.AddrPort, scope netip.Prefix, devices *DeviceRegistry,
	pairing *PairingManager, handler http.Handler, closePeers func()) (*LANOfferGate, error) {
	private := false
	if scope.IsValid() && scope.Addr().Is4() && scope == scope.Masked() {
		for _, block := range privateIPv4Blocks {
			private = private || (scope.Bits() >= block.Bits() && block.Contains(scope.Addr()))
		}
	}
	if !private || !bind.IsValid() || !bind.Addr().Is4() || bind.Port() == 0 || !scope.Contains(bind.Addr()) {
		return nil, errors.New("LAN signaling requires an explicit private IPv4 bind and subnet")
	}
	if devices == nil || pairing == nil || handler == nil || closePeers == nil {
		return nil, errors.New("LAN signaling requires device registry, pairing, offer handler and peer closure")
	}
	authority := bind.String()
	if bind.Port() == 443 {
		authority = bind.Addr().String()
	}
	return &LANOfferGate{scope: scope, authority: authority, devices: devices, pairing: pairing,
		handler: handler, closePeers: closePeers}, nil
}

// Revoke prevents new offers and makes the owner close all current LAN peers.
// It does not affect loopback peers when the listener uses its own server.
func (g *LANOfferGate) Revoke() {
	// The write lock drains any already-authorized signaling transaction before
	// peer cleanup. A request cannot create a new peer after Revoke returns.
	g.serveMu.Lock()
	g.mu.Lock()
	g.revoked = true
	g.mu.Unlock()
	g.serveMu.Unlock()
	g.closeOnce.Do(g.closePeers)
}

func (g *LANOfferGate) authenticate(value string) (string, bool) {
	g.mu.Lock()
	if g.revoked || !strings.HasPrefix(value, "Bearer ") {
		g.mu.Unlock()
		return "", false
	}
	g.mu.Unlock()
	return g.devices.Authenticate(value[len("Bearer "):])
}

type pairRequest struct {
	Schema     int    `json:"schema"`
	PIN        string `json:"pin"`
	ClientType string `json:"client_type"`
}

type pairResponse struct {
	Schema     int    `json:"schema"`
	DeviceID   string `json:"device_id"`
	Credential string `json:"credential"`
	ClientType string `json:"client_type"`
}

func (g *LANOfferGate) handlePair(w http.ResponseWriter, r *http.Request) {
	g.serveMu.RLock()
	defer g.serveMu.RUnlock()
	if g.isRevoked() {
		http.Error(w, "pairing unavailable", http.StatusServiceUnavailable)
		return
	}
	if r.Method != http.MethodPost {
		w.Header().Set("Allow", http.MethodPost)
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	if !g.privateHTTPS(r) || !g.sameOrigin(r) {
		http.Error(w, "private enrolled HTTPS origin required", http.StatusForbidden)
		return
	}
	mediaType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if err != nil || mediaType != "application/json" || r.Header.Get("Content-Encoding") != "" {
		http.Error(w, "JSON pairing request required", http.StatusUnsupportedMediaType)
		return
	}
	if r.ContentLength > 256 {
		http.Error(w, "pair request too large", http.StatusRequestEntityTooLarge)
		return
	}
	defer r.Body.Close()
	data, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 256))
	if err != nil {
		http.Error(w, "invalid pair request", http.StatusBadRequest)
		return
	}
	var request pairRequest
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if decoder.Decode(&request) != nil || decoder.Decode(new(any)) != io.EOF || request.Schema != 1 ||
		!validPIN(request.PIN) || !validPairingTarget(request.ClientType) {
		http.Error(w, "pairing rejected", http.StatusUnauthorized)
		return
	}
	peer, err := netip.ParseAddrPort(r.RemoteAddr)
	if err != nil {
		http.Error(w, "pairing rejected", http.StatusForbidden)
		return
	}
	device, credential, err := g.pairing.Pair(request.PIN, peer.Addr(), g.devices, request.ClientType)
	if err != nil {
		http.Error(w, "pairing rejected", http.StatusUnauthorized)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(pairResponse{Schema: 1, DeviceID: device.ID, Credential: credential, ClientType: device.ClientType})
}

func (g *LANOfferGate) isRevoked() bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.revoked
}

func (g *LANOfferGate) sameOrigin(r *http.Request) bool {
	origins := r.Header.Values("Origin")
	return len(origins) == 1 && origins[0] == "https://"+g.authority
}

func (g *LANOfferGate) privateHTTPS(r *http.Request) bool {
	peer, err := netip.ParseAddrPort(r.RemoteAddr)
	return err == nil && g.scope.Contains(peer.Addr()) && r.TLS != nil &&
		r.TLS.HandshakeComplete && r.TLS.Version >= tls.VersionTLS12 && r.Host == g.authority
}

func (g *LANOfferGate) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	if r.URL.RawPath != "" || r.URL.RawQuery != "" || r.URL.ForceQuery {
		http.NotFound(w, r)
		return
	}
	if r.URL.Path == "/v1/pair" {
		g.handlePair(w, r)
		return
	}
	if r.URL.Path != "/v1/offer" {
		if !g.viewer || !serveLANViewer(g, w, r) {
			http.NotFound(w, r)
		}
		return
	}
	g.serveMu.RLock()
	defer g.serveMu.RUnlock()
	if g.isRevoked() {
		http.Error(w, "signaling unavailable", http.StatusServiceUnavailable)
		return
	}
	if r.Method != http.MethodPost {
		w.Header().Set("Allow", http.MethodPost)
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	if !g.privateHTTPS(r) {
		http.Error(w, "private HTTPS signaling only", http.StatusForbidden)
		return
	}
	if !g.sameOrigin(r) {
		http.Error(w, "same-origin request required", http.StatusForbidden)
		return
	}
	deviceID := ""
	if values := r.Header.Values("Authorization"); len(values) != 1 {
		http.Error(w, "offer authorization required", http.StatusUnauthorized)
		return
	} else if id, ok := g.authenticate(values[0]); !ok {
		http.Error(w, "offer authorization required", http.StatusUnauthorized)
		return
	} else {
		deviceID = id
	}
	mediaType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if err != nil || mediaType != "application/json" || r.Header.Get("Content-Encoding") != "" {
		http.Error(w, "uncompressed JSON offer required", http.StatusUnsupportedMediaType)
		return
	}
	if r.ContentLength > MaxSignalingBody {
		http.Error(w, "offer too large", http.StatusRequestEntityTooLarge)
		return
	}
	defer r.Body.Close()
	bounded := http.MaxBytesReader(w, r.Body, MaxSignalingBody)
	data, err := io.ReadAll(bounded)
	if err != nil {
		var size *http.MaxBytesError
		if errors.As(err, &size) {
			http.Error(w, "offer too large", http.StatusRequestEntityTooLarge)
		} else {
			http.Error(w, "invalid offer", http.StatusBadRequest)
		}
		return
	}
	var offer offerRequest
	d := json.NewDecoder(bytes.NewReader(data))
	d.DisallowUnknownFields()
	if d.Decode(&offer) != nil || d.Decode(new(any)) != io.EOF {
		http.Error(w, "invalid offer", http.StatusBadRequest)
		return
	}
	feeds, err := validateFeeds(offer.Feeds)
	if err != nil {
		http.Error(w, "invalid feed selection", http.StatusBadRequest)
		return
	}
	if offer.DriverGrant != nil || containsFeed(feeds, "driver") {
		http.Error(w, "driver feed is disabled on this listener", http.StatusForbidden)
		return
	}
	requested := make([]string, 0, len(feeds))
	for _, feed := range feeds {
		requested = append(requested, feed.ID)
	}
	if !g.devices.AllowsFeeds(deviceID, requested) {
		http.Error(w, "registered viewer feed permission denied", http.StatusForbidden)
		return
	}
	offer.Feeds = feeds
	data, err = json.Marshal(offer)
	if err != nil {
		http.Error(w, "invalid offer", http.StatusBadRequest)
		return
	}
	// Forward precisely the interpreted request, not bearer credentials.
	clean := r.Clone(context.WithValue(r.Context(), lanDeviceContextKey{}, deviceID))
	clean.Header.Del("Authorization")
	clean.Body = io.NopCloser(bytes.NewReader(data))
	clean.ContentLength = int64(len(data))
	g.handler.ServeHTTP(w, clean)
}
