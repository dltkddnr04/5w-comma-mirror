// Command mirror-integration is the loopback integration boundary for a
// supervised local CMIP producer and the read-only WebRTC viewer.
package main

import (
	"context"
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
	"path/filepath"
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
	interfaceName      string
	bindAddress        string
	publisherConnected bool
	framesPublished    uint64
	lastFrameAt        time.Time
	ingress            [3][2]ingressLaneStats
	lastError          string
}

const (
	miciIngressWindow  = 2 * time.Second
	miciIngressSamples = 256
	miciIngressMaxFPS  = 120 // matches the bounded MICI client contract
)

var miciFeedNames = [3]string{"ui", "wide", "narrow"}

type ingressLaneStats struct {
	lastFrameAt time.Time
	frameTimes  []time.Time
}

func ingressLane(feed string, profile webrtcmirror.Profile) (int, int, bool) {
	feedIndex := -1
	switch feed {
	case "ui":
		feedIndex = 0
	case "wide":
		feedIndex = 1
	case "narrow":
		feedIndex = 2
	default:
		return 0, 0, false
	}
	profileIndex := -1
	switch profile {
	case webrtcmirror.Primary:
		profileIndex = 0
	case webrtcmirror.Secondary:
		profileIndex = 1
	default:
		return 0, 0, false
	}
	return feedIndex, profileIndex, true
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

func (s *readinessState) setLANBinding(interfaceName, bindAddress string) {
	s.mu.Lock()
	s.interfaceName = interfaceName
	s.bindAddress = bindAddress
	s.mu.Unlock()
}

// recordEnvelope is called after the broker accepts the complete AU. Its clock
// is bridge ingress time, not source PTS or receiver/display time.
func (s *readinessState) recordEnvelope(envelope webrtcmirror.SourceEnvelope) {
	s.recordEnvelopeAt(envelope, time.Now())
}

func (s *readinessState) recordEnvelopeAt(envelope webrtcmirror.SourceEnvelope, now time.Time) {
	feedIndex, profileIndex, validLane := ingressLane(envelope.Feed, envelope.Profile)
	if !validLane || (envelope.Kind != "idr" && envelope.Kind != "p") {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.lastError = ""
	s.framesPublished++
	s.lastFrameAt = now
	lane := &s.ingress[feedIndex][profileIndex]
	lane.lastFrameAt = now
	lane.frameTimes = append(lane.frameTimes, now)
	cutoff := now.Add(-miciIngressWindow)
	first := 0
	for first < len(lane.frameTimes) && lane.frameTimes[first].Before(cutoff) {
		first++
	}
	if first > 0 {
		lane.frameTimes = append([]time.Time(nil), lane.frameTimes[first:]...)
	}
	if len(lane.frameTimes) > miciIngressSamples {
		lane.frameTimes = append([]time.Time(nil), lane.frameTimes[len(lane.frameTimes)-miciIngressSamples:]...)
	}
}

func (s *readinessState) recordError(err error) {
	if err == nil {
		return
	}
	message := sanitizedErrorCode(err)
	s.mu.Lock()
	s.lastError = message
	s.mu.Unlock()
}

func sanitizedErrorCode(err error) string {
	if err == nil {
		return ""
	}
	message := strings.ToLower(err.Error())
	switch {
	case strings.Contains(message, "media state"):
		return "media_state_unavailable"
	case strings.Contains(message, "driver feed"):
		return "driver_feed_rejected"
	case strings.Contains(message, "frame") || strings.Contains(message, "record") || strings.Contains(message, "cmip"):
		return "publisher_input_rejected"
	case strings.Contains(message, "listener") || strings.Contains(message, "accept"):
		return "listener_unavailable"
	default:
		return "publisher_unavailable"
	}
}

func (s *readinessState) miciSnapshot() miciObserved {
	return s.miciSnapshotAt(time.Now())
}

func (s *readinessState) miciSnapshotAt(now time.Time) miciObserved {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := miciObserved{
		ready: s.ready, publisherConnected: s.publisherConnected,
		interfaceName: s.interfaceName, bindAddress: s.bindAddress,
		lastError: s.lastError,
	}
	for feedIndex, feed := range miciFeedNames {
		row := miciFeedIngress{Feed: feed}
		if feedIndex < len(s.ingress) {
			row.PrimaryIngressFPS, row.PrimaryFrameAgeMS = ingressLaneSnapshot(s.ingress[feedIndex][0], now)
			row.SecondaryIngressFPS, row.SecondaryFrameAgeMS = ingressLaneSnapshot(s.ingress[feedIndex][1], now)
		}
		out.feedIngress = append(out.feedIngress, row)
	}
	return out
}

func ingressLaneSnapshot(lane ingressLaneStats, now time.Time) (*float64, *int64) {
	if lane.lastFrameAt.IsZero() {
		return nil, nil
	}
	age := now.Sub(lane.lastFrameAt).Milliseconds()
	if age < 0 {
		age = 0
	}
	var observedFPS *float64
	if age <= miciIngressWindow.Milliseconds() {
		cutoff := now.Add(-miciIngressWindow)
		samples := lane.frameTimes
		for len(samples) > 0 && samples[0].Before(cutoff) {
			samples = samples[1:]
		}
		if len(samples) >= 2 {
			elapsed := samples[len(samples)-1].Sub(samples[0]).Seconds()
			if elapsed > 0 {
				fps := float64(len(samples)-1) / elapsed
				// Arrival bursts are not useful readouts and must not invalidate
				// the entire control response at the strict client decoder.
				if fps <= miciIngressMaxFPS {
					observedFPS = &fps
				}
			}
		}
	}
	return observedFPS, &age
}

type cmipPublisher struct {
	broker      *webrtcmirror.Broker
	state       *readinessState
	performance *localPerformance
	admission   *mediaAdmission
	mu          sync.Mutex
	connections map[net.Conn]struct{}
	claims      map[cmipProducerIdentity]net.Conn
	closing     bool
	handlers    sync.WaitGroup
}

// The first complete IDR on a loopback connection claims exactly one public
// feed/profile producer lane. Three public feeds times two profiles is the
// fixed producer bound. One additional bounded connection is reserved for
// the short-lived listener readiness probe used before demand begins.
const maxCMIPProducerLanes = 6
const maxCMIPConnections = maxCMIPProducerLanes + 1

type cmipProducerIdentity struct {
	feed    string
	profile webrtcmirror.Profile
}

func (p *cmipPublisher) serve(ctx context.Context, listener net.Listener) error {
	done := make(chan struct{})
	defer close(done)
	defer p.closeAll()
	go func() {
		select {
		case <-ctx.Done():
			_ = listener.Close()
			p.closeConnections()
		case <-done:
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
		if !p.reserveConnection(conn) {
			_ = conn.Close()
			continue
		}
		go func(conn net.Conn) {
			p.handleReservedConnection(conn)
		}(conn)
	}
}

func (p *cmipPublisher) handleConnection(conn net.Conn) {
	if !p.reserveConnection(conn) {
		_ = conn.Close()
		return
	}
	p.handleReservedConnection(conn)
}

func (p *cmipPublisher) reserveConnection(conn net.Conn) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closing || len(p.connections) >= maxCMIPConnections {
		return false
	}
	if p.connections == nil {
		p.connections = make(map[net.Conn]struct{})
	}
	p.connections[conn] = struct{}{}
	p.handlers.Add(1)
	return true
}

func (p *cmipPublisher) claimConnection(conn net.Conn, identity cmipProducerIdentity) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closing {
		return false
	}
	if _, reserved := p.connections[conn]; !reserved {
		return false
	}
	if p.claims == nil {
		p.claims = make(map[cmipProducerIdentity]net.Conn)
	}
	if _, duplicate := p.claims[identity]; duplicate {
		return false
	}
	p.claims[identity] = conn
	p.updateConnectedLocked()
	return true
}

func (p *cmipPublisher) releaseConnection(conn net.Conn) {
	p.mu.Lock()
	delete(p.connections, conn)
	for identity, current := range p.claims {
		if current == conn {
			delete(p.claims, identity)
		}
	}
	p.updateConnectedLocked()
	p.mu.Unlock()
	p.handlers.Done()
	_ = conn.Close()
}

func (p *cmipPublisher) updateConnectedLocked() {
	if p.state != nil {
		p.state.setConnected(len(p.claims) > 0)
	}
}

func (p *cmipPublisher) closeConnections() {
	p.mu.Lock()
	connections := make([]net.Conn, 0, len(p.connections))
	for conn := range p.connections {
		connections = append(connections, conn)
	}
	p.mu.Unlock()
	for _, conn := range connections {
		_ = conn.Close()
	}
}

func (p *cmipPublisher) closeAll() {
	p.mu.Lock()
	p.closing = true
	connections := make([]net.Conn, 0, len(p.connections))
	for conn := range p.connections {
		connections = append(connections, conn)
	}
	p.mu.Unlock()
	for _, conn := range connections {
		_ = conn.Close()
	}
	p.handlers.Wait()
}

func (p *cmipPublisher) handleReservedConnection(conn net.Conn) {
	defer p.releaseConnection(conn)
	// Bound unclaimed loopback sockets so idle or partial producers cannot
	// occupy one of the six fixed lanes indefinitely.
	_ = conn.SetReadDeadline(time.Now().Add(5 * time.Second))
	first, err := webrtcmirror.ReadSourceEnvelope(conn)
	if err != nil {
		if !errors.Is(err, io.EOF) && p.state != nil {
			p.state.recordError(errors.New("publisher_stream_claim_invalid"))
		}
		return
	}
	if first.Feed == "driver" {
		if p.state != nil {
			p.state.recordError(errors.New("mirror integration rejects Driver feed"))
		}
		return
	}
	if first.Kind != "idr" {
		if p.state != nil {
			p.state.recordError(errors.New("publisher_stream_must_begin_with_idr"))
		}
		return
	}
	identity := cmipProducerIdentity{feed: first.Feed, profile: first.Profile}
	if !p.claimConnection(conn, identity) {
		if p.state != nil {
			p.state.recordError(errors.New("publisher_stream_identity_duplicate_or_unavailable"))
		}
		return
	}
	_ = conn.SetReadDeadline(time.Time{})
	p.processConnection(conn, identity, first)
}

func (p *cmipPublisher) processConnection(conn net.Conn, identity cmipProducerIdentity, first webrtcmirror.SourceEnvelope) {
	envelope := first
	var epoch string
	var sequence uint64
	for {
		if envelope.Feed != identity.feed || envelope.Profile != identity.profile {
			if p.state != nil {
				if envelope.Feed == "driver" {
					p.state.recordError(errors.New("mirror integration rejects Driver feed"))
				} else {
					p.state.recordError(errors.New("publisher_stream_identity_mismatch"))
				}
			}
			return
		}
		if envelope.Kind != "idr" && epoch == "" {
			if p.state != nil {
				p.state.recordError(errors.New("publisher_stream_must_begin_with_idr"))
			}
			return
		}
		if envelope.Epoch != epoch {
			if envelope.Kind != "idr" {
				if p.state != nil {
					p.state.recordError(errors.New("publisher_stream_epoch_requires_idr"))
				}
				return
			}
			epoch, sequence = envelope.Epoch, 0
		}
		if envelope.Sequence <= sequence {
			if p.state != nil {
				p.state.recordError(errors.New("publisher_stream_sequence_invalid"))
			}
			return
		}
		sequence = envelope.Sequence
		if envelope.Feed == "driver" {
			if p.state != nil {
				p.state.recordError(errors.New("mirror integration rejects Driver feed"))
			}
			return
		}
		if p.admission == nil || p.admission.Enabled() {
			if p.performance != nil {
				p.performance.observe(envelope)
			}
			if err := p.broker.PublishEnvelope(envelope); err != nil {
				if p.state != nil {
					p.state.recordError(fmt.Errorf("CMIP record rejected: %w", err))
				}
				return
			}
			if p.state != nil {
				p.state.recordEnvelope(envelope)
			}
		}
		next, err := webrtcmirror.ReadSourceEnvelope(conn)
		if errors.Is(err, io.EOF) {
			return
		}
		if err != nil {
			if p.state != nil {
				p.state.recordError(fmt.Errorf("CMIP publisher connection closed: %w", err))
			}
			return
		}
		envelope = next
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
			ReceiverFeedback []webrtcmirror.ReceiverFeedback `json:"receiver_feedback"`
		}{Feeds: feeds, KeyframeRequests: server.TakeKeyframeRequests(),
			ReceiverFeedback: server.ReceiverFeedbackSnapshot(all)})
	})
	mux.Handle("/", server.DevelopmentHandler())
	return localOnly(mux)
}

func main() {
	httpAddress := flag.String("http-listen", "127.0.0.1:8767", "numeric loopback HTTP viewer/signaling address")
	publisherAddress := flag.String("publisher-listen", "127.0.0.1:8768", "numeric loopback TCP address for CMIP v3 publisher records")
	lanConfigPath := flag.String("lan-config", "", "explicit JSON config enabling authenticated private-LAN HTTPS offers")
	performancePath := flag.String("local-performance-log", "", "new private metadata log for loopback runs only")
	miciSocketPath := flag.String("mici-socket", "", "optional owner-private Mici control socket (normally /data/5w-comma-mirror-webrtc/private/mici.sock)")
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
	pairing := webrtcmirror.NewPairingManager()
	var devices *webrtcmirror.DeviceRegistry
	var lan *webrtcmirror.LANSignaling
	var lanDiscovery *webrtcmirror.LANDiscovery
	var lanInterface, lanBindAddress string
	if *lanConfigPath != "" {
		if *miciSocketPath == "" {
			log.Fatal("LAN pairing requires the owner-local Mici control socket")
		}
		devices, err = webrtcmirror.OpenDeviceRegistry(filepath.Join(filepath.Dir(*miciSocketPath), "mici.devices"))
		if err != nil {
			log.Fatal("device registry unavailable: ", err)
		}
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
			BrowserViewer bool   `json:"browser_viewer"`
		}
		decoder := json.NewDecoder(strings.NewReader(string(configBytes)))
		decoder.DisallowUnknownFields()
		if decoder.Decode(&config) != nil || config.Bind == "" || config.Scope == "" || config.Interface == "" {
			log.Fatal("invalid LAN config")
		}
		bind, bindErr := netip.ParseAddrPort(config.Bind)
		scope, scopeErr := netip.ParsePrefix(config.Scope)
		cert, certErr := tls.LoadX509KeyPair(config.Certificate, config.PrivateKey)
		if bindErr != nil || scopeErr != nil || certErr != nil {
			log.Fatal("LAN config requires a valid private bind, scope, certificate, and key")
		}
		lan, err = webrtcmirror.NewLANSignalingWithServer(broker, server, webrtcmirror.LANSignalingConfig{
			Bind: bind, Scope: scope, Interface: config.Interface, Certificate: cert,
			Devices: devices, Pairing: pairing, BrowserViewer: config.BrowserViewer,
		})
		if err != nil {
			log.Fatal(err)
		}
		lanInterface = config.Interface
		lanBindAddress = bind.String()
		lanDiscovery, err = webrtcmirror.NewLANDiscovery(webrtcmirror.LANSignalingConfig{
			Bind: bind, Scope: scope, Interface: config.Interface,
		})
		if err != nil {
			log.Printf("LAN discovery unavailable; manual private address entry remains available: %v", err)
			lanDiscovery = nil
		}
	}
	state := &readinessState{ready: false, httpAddress: httpListener.Addr().String(), publisherAddress: publisherListener.Addr().String()}
	initialMediaEnabled := *miciSocketPath == ""
	mediaStatePath := ""
	if *miciSocketPath != "" {
		mediaStatePath = filepath.Join(filepath.Dir(*miciSocketPath), "mici.enabled")
		loaded, stateErr := loadMediaEnabledState(mediaStatePath)
		if stateErr != nil {
			state.recordError(errors.New("media state unavailable; media admission starts disabled"))
			initialMediaEnabled = false
		} else {
			initialMediaEnabled = loaded
		}
	}
	admission := newMediaAdmission(server, state, initialMediaEnabled, mediaStatePath)
	admission.devices = devices
	admission.pairing = pairing
	publisher := &cmipPublisher{broker: broker, state: state, performance: performance, admission: admission}
	var mici *miciControlServer
	if *miciSocketPath != "" {
		mici, err = listenMICISocket(*miciSocketPath, admission)
		if err != nil {
			log.Fatal("Mici control socket unavailable: ", err)
		}
	}
	httpServer := &http.Server{
		Handler:           integrationHandler(server, broker, state),
		ReadHeaderTimeout: 3 * time.Second,
		ReadTimeout:       10 * time.Second,
		WriteTimeout:      10 * time.Second,
		IdleTimeout:       20 * time.Second,
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if mici != nil {
		go func() {
			if serveErr := mici.Serve(ctx.Done()); serveErr != nil {
				state.recordError(fmt.Errorf("Mici control listener stopped: %w", serveErr))
			}
		}()
	}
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
			if serveErr := lan.ListenAndServeReady(ctx, func() { state.setLANBinding(lanInterface, lanBindAddress) }); serveErr != nil {
				log.Printf("LAN signaling stopped: %v", serveErr)
			}
			state.setLANBinding("", "")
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
	state.setReady(true)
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
	if mici != nil {
		_ = mici.Close()
	}
	if serveErr != nil && !errors.Is(serveErr, http.ErrServerClosed) {
		log.Printf("viewer HTTP server stopped: %v", serveErr)
	}
	if err = <-publisherDone; err != nil {
		log.Printf("CMIP publisher listener stopped: %v", err)
	}
}
