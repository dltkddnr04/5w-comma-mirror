// Command mirror-integration is the loopback integration boundary for a
// supervised local CMIP producer and the read-only WebRTC viewer.
package main

import (
	"context"
	"crypto/sha256"
	"crypto/tls"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"os"
	"os/signal"
	"strings"
	"sync"
	"syscall"
	"time"

	webrtcmirror "github.com/dltkddnr04/5w-comma-mirror/webrtc"
)

type readinessState struct {
	mu                 sync.Mutex
	ready              bool
	httpAddress        string
	publisherAddress   string
	publisherConnected bool
	framesPublished    uint64
	lastFrameAt        time.Time
	lastError          string
}

type readinessResponse struct {
	Ready              bool   `json:"ready"`
	HTTPAddress        string `json:"http_address"`
	PublisherAddress   string `json:"publisher_address"`
	PublisherConnected bool   `json:"publisher_connected"`
	FramesPublished    uint64 `json:"frames_published"`
	LastFrameAgeMS     *int64 `json:"last_frame_age_ms,omitempty"`
	LastError          string `json:"last_error,omitempty"`
}

func (s *readinessState) snapshot() readinessResponse {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := readinessResponse{
		Ready: s.ready, HTTPAddress: s.httpAddress,
		PublisherAddress: s.publisherAddress, PublisherConnected: s.publisherConnected,
		FramesPublished: s.framesPublished, LastError: s.lastError,
	}
	if !s.lastFrameAt.IsZero() {
		age := time.Since(s.lastFrameAt).Milliseconds()
		if age < 0 {
			age = 0
		}
		out.LastFrameAgeMS = &age
	}
	return out
}

func (s *readinessState) setConnected(connected bool) {
	s.mu.Lock()
	s.publisherConnected = connected
	s.mu.Unlock()
}

func (s *readinessState) setReady(ready bool) {
	s.mu.Lock()
	s.ready = ready
	s.mu.Unlock()
}

func (s *readinessState) recordEnvelope(envelope webrtcmirror.SourceEnvelope) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.lastError = ""
	if envelope.Kind == "idr" || envelope.Kind == "p" {
		s.framesPublished++
		s.lastFrameAt = time.Now()
	}
}

func (s *readinessState) recordError(err error) {
	if err == nil {
		return
	}
	message := strings.TrimSpace(err.Error())
	if len(message) > 256 {
		message = message[:256]
	}
	s.mu.Lock()
	s.lastError = message
	s.mu.Unlock()
}

type cmipPublisher struct {
	broker      *webrtcmirror.Broker
	state       *readinessState
	performance *localPerformance
	mu          sync.Mutex
	active      net.Conn
}

func (p *cmipPublisher) serve(ctx context.Context, listener net.Listener) error {
	go func() {
		<-ctx.Done()
		_ = listener.Close()
		p.mu.Lock()
		active := p.active
		p.mu.Unlock()
		if active != nil {
			_ = active.Close()
		}
	}()
	for {
		conn, err := listener.Accept()
		if err != nil {
			if ctx.Err() != nil || errors.Is(err, net.ErrClosed) {
				return nil
			}
			return err
		}
		p.mu.Lock()
		if p.active != nil {
			p.mu.Unlock()
			_ = conn.Close()
			continue
		}
		p.active = conn
		p.mu.Unlock()
		go func(conn net.Conn) {
			p.handleConnection(conn)
		}(conn)
	}
}

func (p *cmipPublisher) handleConnection(conn net.Conn) {
	p.state.setConnected(true)
	defer func() {
		p.mu.Lock()
		if p.active == conn {
			p.active = nil
		}
		p.mu.Unlock()
		p.state.setConnected(false)
		_ = conn.Close()
	}()
	p.processConnection(conn)
}

func (p *cmipPublisher) processConnection(conn net.Conn) {
	for {
		envelope, err := webrtcmirror.ReadSourceEnvelope(conn)
		if errors.Is(err, io.EOF) {
			return
		}
		if err != nil {
			p.state.recordError(fmt.Errorf("CMIP publisher connection closed: %w", err))
			return
		}
		if envelope.Feed == "driver" {
			p.state.recordError(errors.New("CMIP Driver feed is disabled in mirror integration"))
			return
		}
		p.performance.observe(envelope)
		if err = p.broker.PublishEnvelope(envelope); err != nil {
			p.state.recordError(fmt.Errorf("CMIP record rejected: %w", err))
			return
		}
		p.state.recordEnvelope(envelope)
	}
}

func numericLoopbackAddress(address string) bool {
	host, _, err := net.SplitHostPort(address)
	if err != nil {
		return false
	}
	ip := net.ParseIP(host)
	return ip != nil && ip.IsLoopback()
}

func localOnly(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		host, _, err := net.SplitHostPort(r.RemoteAddr)
		ip := net.ParseIP(host)
		if err != nil || ip == nil || !ip.IsLoopback() {
			http.Error(w, "local integration API is loopback-only", http.StatusForbidden)
			return
		}
		next.ServeHTTP(w, r)
	})
}

func integrationHandler(server *webrtcmirror.Server, broker *webrtcmirror.Broker, state *readinessState) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /local/v1/readiness", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		_ = json.NewEncoder(w).Encode(state.snapshot())
	})
	mux.HandleFunc("GET /local/v1/demand", func(w http.ResponseWriter, _ *http.Request) {
		all := broker.DemandSnapshot()
		feeds := make([]webrtcmirror.SubscriberDemand, 0, 6)
		for _, demand := range all {
			if demand.Feed != "driver" {
				feeds = append(feeds, demand)
			}
		}
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		_ = json.NewEncoder(w).Encode(struct {
			Feeds            []webrtcmirror.SubscriberDemand `json:"feeds"`
			KeyframeRequests []webrtcmirror.KeyframeRequest  `json:"keyframe_requests"`
		}{Feeds: feeds, KeyframeRequests: server.TakeKeyframeRequests()})
	})
	mux.Handle("/", server.DevelopmentHandler())
	return localOnly(mux)
}

func main() {
	httpAddress := flag.String("http-listen", "127.0.0.1:8767", "numeric loopback HTTP viewer/signaling address")
	publisherAddress := flag.String("publisher-listen", "127.0.0.1:8768", "numeric loopback TCP address for CMIP v3 publisher records")
	lanConfigPath := flag.String("lan-config", "", "explicit JSON config enabling authenticated private-LAN HTTPS offers")
	performancePath := flag.String("local-performance-log", "", "new private metadata log for loopback runs only")
	flag.Parse()
	if *performancePath != "" && *lanConfigPath != "" {
		log.Fatal("performance tracing is unavailable with LAN signaling")
	}
	if !numericLoopbackAddress(*httpAddress) || !numericLoopbackAddress(*publisherAddress) {
		log.Fatal("both listener addresses must be numeric loopback addresses")
	}
	performance, err := openLocalPerformance(*performancePath)
	if err != nil {
		log.Fatal(err)
	}
	defer func() {
		if performance.flush() != nil {
			log.Print("local performance trace could not be written")
		}
	}()
	httpListener, err := net.Listen("tcp", *httpAddress)
	if err != nil {
		log.Fatal(err)
	}
	publisherListener, err := net.Listen("tcp", *publisherAddress)
	if err != nil {
		_ = httpListener.Close()
		log.Fatal(err)
	}
	broker := webrtcmirror.NewBroker()
	server := webrtcmirror.NewServer(broker)
	var lan *webrtcmirror.LANSignaling
	var lanDiscovery *webrtcmirror.LANDiscovery
	if *lanConfigPath != "" {
		configBytes, readErr := os.ReadFile(*lanConfigPath)
		if readErr != nil || len(configBytes) > 16*1024 {
			log.Fatal("LAN config is unreadable or exceeds 16 KiB")
		}
		var config struct {
			Bind          string `json:"bind"`
			Scope         string `json:"scope"`
			Interface     string `json:"interface"`
			Certificate   string `json:"certificate"`
			PrivateKey    string `json:"private_key"`
			Token         string `json:"token"`
			BrowserViewer bool   `json:"browser_viewer"`
		}
		if json.Unmarshal(configBytes, &config) != nil || config.Token == "" {
			log.Fatal("invalid LAN config")
		}
		bind, bindErr := netip.ParseAddrPort(config.Bind)
		scope, scopeErr := netip.ParsePrefix(config.Scope)
		cert, certErr := tls.LoadX509KeyPair(config.Certificate, config.PrivateKey)
		if bindErr != nil || scopeErr != nil || certErr != nil || len(config.Token) != 32 {
			log.Fatal("LAN config requires valid bind, private scope, certificate, and exactly 32-byte token")
		}
		lan, err = webrtcmirror.NewLANSignaling(broker, webrtcmirror.LANSignalingConfig{
			Bind: bind, Scope: scope, Interface: config.Interface, Certificate: cert, TokenDigest: sha256.Sum256([]byte(config.Token)), BrowserViewer: config.BrowserViewer,
		})
		if err != nil {
			log.Fatal(err)
		}
		lanDiscovery, err = webrtcmirror.NewLANDiscovery(webrtcmirror.LANSignalingConfig{
			Bind: bind, Scope: scope, Interface: config.Interface,
		})
		if err != nil {
			log.Printf("LAN discovery unavailable; manual private address entry remains available: %v", err)
			lanDiscovery = nil
		}
	}
	state := &readinessState{ready: true, httpAddress: httpListener.Addr().String(), publisherAddress: publisherListener.Addr().String()}
	publisher := &cmipPublisher{broker: broker, state: state, performance: performance}
	httpServer := &http.Server{
		Handler:           integrationHandler(server, broker, state),
		ReadHeaderTimeout: 3 * time.Second,
		ReadTimeout:       10 * time.Second,
		WriteTimeout:      10 * time.Second,
		IdleTimeout:       20 * time.Second,
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	publisherDone := make(chan error, 1)
	go func() {
		publisherErr := publisher.serve(ctx, publisherListener)
		if publisherErr != nil {
			state.setReady(false)
			state.recordError(fmt.Errorf("CMIP publisher listener stopped: %w", publisherErr))
		}
		publisherDone <- publisherErr
	}()
	if lan != nil {
		go func() {
			if serveErr := lan.ListenAndServe(ctx); serveErr != nil {
				log.Printf("LAN signaling stopped: %v", serveErr)
			}
		}()
	}
	if lanDiscovery != nil {
		go func() {
			if serveErr := lanDiscovery.ListenAndServe(ctx); serveErr != nil {
				log.Printf("LAN discovery stopped; manual private address entry remains available: %v", serveErr)
			}
		}()
	}
	go func() {
		<-ctx.Done()
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		_ = httpServer.Shutdown(shutdownCtx)
		server.Close()
	}()
	readyLine, _ := json.Marshal(struct {
		Event            string `json:"event"`
		Ready            bool   `json:"ready"`
		HTTPAddress      string `json:"http_address"`
		PublisherAddress string `json:"publisher_address"`
	}{"ready", true, state.httpAddress, state.publisherAddress})
	fmt.Println(string(readyLine))
	serveErr := httpServer.Serve(httpListener)
	state.setReady(false)
	stop()
	_ = publisherListener.Close()
	server.Close()
	if serveErr != nil && !errors.Is(serveErr, http.ErrServerClosed) {
		log.Printf("viewer HTTP server stopped: %v", serveErr)
	}
	if err = <-publisherDone; err != nil {
		log.Printf("CMIP publisher listener stopped: %v", err)
	}
}
