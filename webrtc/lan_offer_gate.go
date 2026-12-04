package webrtcmirror

import (
	"bytes"
	"crypto/sha256"
	"crypto/subtle"
	"crypto/tls"
	"encoding/base64"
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
	scope       netip.Prefix
	authority   string
	tokenDigest [sha256.Size]byte
	handler     http.Handler
	viewer      bool
	closePeers  func()
	mu          sync.Mutex
	revoked     bool
	closeOnce   sync.Once
}

var privateIPv4Blocks = [...]netip.Prefix{
	netip.MustParsePrefix("10.0.0.0/8"),
	netip.MustParsePrefix("172.16.0.0/12"),
	netip.MustParsePrefix("192.168.0.0/16"),
}

func NewLANOfferGate(bind netip.AddrPort, scope netip.Prefix, digest [sha256.Size]byte, handler http.Handler, closePeers func()) (*LANOfferGate, error) {
	private := false
	if scope.IsValid() && scope.Addr().Is4() && scope == scope.Masked() {
		for _, block := range privateIPv4Blocks {
			private = private || (scope.Bits() >= block.Bits() && block.Contains(scope.Addr()))
		}
	}
	if !private || !bind.IsValid() || !bind.Addr().Is4() || bind.Port() == 0 || !scope.Contains(bind.Addr()) {
		return nil, errors.New("LAN signaling requires an explicit private IPv4 bind and subnet")
	}
	if digest == ([sha256.Size]byte{}) || handler == nil || closePeers == nil {
		return nil, errors.New("LAN signaling requires a token digest, offer handler and peer closure")
	}
	authority := bind.String()
	if bind.Port() == 443 {
		authority = bind.Addr().String()
	}
	return &LANOfferGate{scope: scope, authority: authority, tokenDigest: digest, handler: handler, closePeers: closePeers}, nil
}

// Revoke prevents new offers and makes the owner close all current LAN peers.
// It does not affect loopback peers when the listener uses its own server.
func (g *LANOfferGate) Revoke() {
	g.mu.Lock()
	g.revoked = true
	g.mu.Unlock()
	g.closeOnce.Do(g.closePeers)
}

func (g *LANOfferGate) authenticate(value string) bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.revoked || !strings.HasPrefix(value, "Bearer ") {
		return false
	}
	encoded := value[len("Bearer "):]
	if len(encoded) != base64.RawURLEncoding.EncodedLen(sha256.Size) {
		return false
	}
	token, err := base64.RawURLEncoding.Strict().DecodeString(encoded)
	if err != nil || len(token) != sha256.Size {
		return false
	}
	digest := sha256.Sum256(token)
	return subtle.ConstantTimeCompare(digest[:], g.tokenDigest[:]) == 1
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
	if r.URL.Path != "/v1/offer" {
		if !g.viewer || !serveLANViewer(g, w, r) {
			http.NotFound(w, r)
		}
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
	if origins := r.Header.Values("Origin"); len(origins) != 1 || origins[0] != "https://"+g.authority {
		http.Error(w, "same-origin request required", http.StatusForbidden)
		return
	}
	if values := r.Header.Values("Authorization"); len(values) != 1 || !g.authenticate(values[0]) {
		http.Error(w, "offer authorization required", http.StatusUnauthorized)
		return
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
	offer.Feeds = feeds
	data, err = json.Marshal(offer)
	if err != nil {
		http.Error(w, "invalid offer", http.StatusBadRequest)
		return
	}
	// Forward precisely the interpreted request, not bearer credentials.
	clean := r.Clone(r.Context())
	clean.Header.Del("Authorization")
	clean.Body = io.NopCloser(bytes.NewReader(data))
	clean.ContentLength = int64(len(data))
	g.handler.ServeHTTP(w, clean)
}
