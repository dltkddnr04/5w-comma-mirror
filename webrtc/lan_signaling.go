package webrtcmirror

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"net"
	"net/http"
	"net/netip"
	"time"
)

type lanICEPolicy struct {
	bind          netip.Addr
	scope         netip.Prefix
	interfaceName string
}

// LANSignalingConfig deliberately has no defaults. Enrollment and certificate
// distribution are caller decisions; this server never disables client trust
// checks or exposes the local publisher.
type LANSignalingConfig struct {
	Bind          netip.AddrPort
	Scope         netip.Prefix
	Interface     string
	Certificate   tls.Certificate
	Devices       *DeviceRegistry
	Pairing       *PairingManager
	BrowserViewer bool
}

type LANSignaling struct {
	cfg  LANSignalingConfig
	gate *LANOfferGate
}

func scopeAssignedToInterface(cfg LANSignalingConfig) error {
	iface, err := net.InterfaceByName(cfg.Interface)
	if err != nil || iface.Flags&net.FlagUp == 0 || iface.Flags&net.FlagLoopback != 0 {
		return errors.New("LAN signaling interface is unavailable")
	}
	addresses, err := iface.Addrs()
	if err != nil {
		return err
	}
	for _, raw := range addresses {
		p, err := netip.ParsePrefix(raw.String())
		if err == nil && p.Addr() == cfg.Bind.Addr() && cfg.Scope.Bits() >= p.Bits() &&
			p.Masked().Contains(cfg.Scope.Addr()) {
			return nil
		}
	}
	return errors.New("LAN bind or scope is not assigned to the selected interface")
}

func NewLANSignaling(broker *Broker, cfg LANSignalingConfig) (*LANSignaling, error) {
	if broker == nil {
		return nil, errors.New("LAN signaling requires the capture broker")
	}
	server := NewServer(broker)
	return NewLANSignalingWithServer(broker, server, cfg)
}

// NewLANSignalingWithServer attaches the authenticated LAN handler to an
// existing server so local media-admission controls apply to both LAN and
// loopback sessions. The supplied server remains owned by its caller.
func NewLANSignalingWithServer(broker *Broker, server *Server, cfg LANSignalingConfig) (*LANSignaling, error) {
	if broker == nil || server == nil || server.broker != broker {
		return nil, errors.New("LAN signaling requires the shared capture server")
	}
	server.lan = &lanICEPolicy{bind: cfg.Bind.Addr(), scope: cfg.Scope, interfaceName: cfg.Interface}
	server.SetDeviceRegistry(cfg.Devices)
	gate, err := NewLANOfferGate(cfg.Bind, cfg.Scope, cfg.Devices, cfg.Pairing,
		http.HandlerFunc(server.handleOffer), server.CloseLANPeers)
	if err != nil {
		return nil, err
	}
	if len(cfg.Certificate.Certificate) == 0 || cfg.Certificate.PrivateKey == nil {
		return nil, errors.New("LAN signaling requires a certificate and private key")
	}
	cert, err := x509.ParseCertificate(cfg.Certificate.Certificate[0])
	if err != nil || cert.VerifyHostname(cfg.Bind.Addr().String()) != nil ||
		time.Now().Before(cert.NotBefore) || !time.Now().Before(cert.NotAfter) {
		return nil, errors.New("LAN signaling certificate does not cover the bound address or is not current")
	}
	if err := scopeAssignedToInterface(cfg); err != nil {
		return nil, err
	}
	gate.viewer = cfg.BrowserViewer
	return &LANSignaling{cfg: cfg, gate: gate}, nil
}

func (s *LANSignaling) Revoke() { s.gate.Revoke() }

func (s *LANSignaling) ListenAndServe(ctx context.Context) error {
	return s.ListenAndServeReady(ctx, nil)
}

// ListenAndServeReady is identical to ListenAndServe and invokes ready only
// after the selected interface is valid and the configured socket is bound.
func (s *LANSignaling) ListenAndServeReady(ctx context.Context, ready func()) error {
	defer s.Revoke()
	if err := scopeAssignedToInterface(s.cfg); err != nil {
		return err
	}
	ln, err := net.Listen("tcp4", s.cfg.Bind.String())
	if err != nil {
		return err
	}
	defer ln.Close()
	if ready != nil {
		ready()
	}
	srv := &http.Server{
		Handler:           s.gate,
		TLSConfig:         &tls.Config{MinVersion: tls.VersionTLS12, Certificates: []tls.Certificate{s.cfg.Certificate}},
		ReadHeaderTimeout: 3 * time.Second,
		ReadTimeout:       6 * time.Second,
		WriteTimeout:      10 * time.Second,
		IdleTimeout:       15 * time.Second,
		MaxHeaderBytes:    8 * 1024,
	}
	done := make(chan struct{})
	defer close(done)
	go func() {
		select {
		case <-ctx.Done():
			s.Revoke()
			bounded, cancel := context.WithTimeout(context.Background(), 4*time.Second)
			defer cancel()
			if srv.Shutdown(bounded) != nil {
				_ = srv.Close()
			}
		case <-done:
		}
	}()
	err = srv.ServeTLS(ln, "", "")
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}
