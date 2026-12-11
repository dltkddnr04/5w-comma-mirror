package webrtcmirror

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/netip"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/pion/rtcp"
	"github.com/pion/webrtc/v4"
	"github.com/pion/webrtc/v4/pkg/media"
)

const (
	MaxSignalingBody           = 256 * 1024
	MaxPeers                   = 8
	MaxFeedsPerPeer            = 4
	QueueCapacity              = 2
	ConnectionEstablishTimeout = 15 * time.Second
	ReceiverReportMaxAge       = 5 * time.Second
	maxReceiverReportEntries   = MaxPeers * 3 // public feeds only, one profile/feed/peer
)

var canonicalFeedIDs = [...]string{"ui", "wide", "narrow", "driver"}

// CanonicalFeedIDs returns the immutable canonical feed order.
func CanonicalFeedIDs() []string { return append([]string(nil), canonicalFeedIDs[:]...) }

type Profile string

const (
	Primary   Profile = "primary"
	Secondary Profile = "secondary"
)

type DriverGrant struct {
	ID    string `json:"id"`
	Epoch uint64 `json:"epoch"`
}

type AccessUnit struct {
	Feed        string
	Profile     Profile
	SourceEpoch string
	ClockDomain string
	Sequence    uint64
	Timestamp   time.Duration
	Config      []byte // SPS/PPS NALs
	Payload     []byte // one H.264 access unit
	Keyframe    bool   // metadata hint; IDR is independently parsed
	DriverGrant DriverGrant
	queuedAt    time.Time
}

type requestFeed struct {
	ID      string  `json:"id"`
	Profile Profile `json:"profile"`
}

type offerRequest struct {
	Offer       webrtc.SessionDescription `json:"offer"`
	Feeds       []requestFeed             `json:"feeds"`
	DriverGrant *DriverGrant              `json:"driverGrant,omitempty"`
}

type answerResponse struct {
	Answer webrtc.SessionDescription `json:"answer"`
}

type Subscription struct {
	feed           string
	profile        Profile
	queue          chan AccessUnit
	done           chan struct{}
	decodable      bool
	sourceEpoch    string
	sourceClock    string
	lastCapturedNS time.Duration
	sourceAnchor   time.Duration
	arrivalAnchor  time.Time
	pendingEpoch   string
	seenEpochs     map[string]struct{}
	closed         bool // protected by broker.mu
	grant          DriverGrant
	onClose        func()
	workers        sync.WaitGroup
	finish         sync.Once
	broker         *Broker
	id             uint64
}

func (s *Subscription) Close() {
	s.broker.mu.Lock()
	s.broker.closeSubscriptionLocked(s)
	s.broker.mu.Unlock()
	s.finishClose()
}

func (s *Subscription) finishClose() {
	s.finish.Do(func() {
		if s.onClose != nil {
			s.onClose()
		}
		s.workers.Wait()
	})
}

func (s *Subscription) Done() <-chan struct{} { return s.done }

func (s *Subscription) startWorkers(count int, onClose func()) error {
	s.broker.mu.Lock()
	defer s.broker.mu.Unlock()
	if s.closed {
		return errors.New("subscription is closed")
	}
	s.onClose = onClose
	s.workers.Add(count)
	return nil
}

func (s *Subscription) workerDone() { s.workers.Done() }

type Broker struct {
	mu     sync.Mutex
	next   uint64
	subs   map[string]map[uint64]*Subscription
	closed bool
}

func NewBroker() *Broker { return &Broker{subs: make(map[string]map[uint64]*Subscription)} }

func (b *Broker) Subscribe(feed string, profile Profile) (*Subscription, error) {
	return b.subscribe(feed, profile, nil)
}

func (b *Broker) SubscribeDriver(profile Profile, grant DriverGrant) (*Subscription, error) {
	if grant.ID == "" || grant.Epoch == 0 {
		return nil, errors.New("valid driver grant required")
	}
	return b.subscribe("driver", profile, &grant)
}

func (b *Broker) subscribe(feed string, profile Profile, grant *DriverGrant) (*Subscription, error) {
	if !validFeed(feed) {
		return nil, fmt.Errorf("unknown feed %q", feed)
	}
	if profile == "" {
		profile = Primary
	}
	if !validProfile(profile) {
		return nil, errors.New("invalid feed profile")
	}
	if feed == "driver" && grant == nil {
		return nil, errors.New("driver feed requires an explicit grant")
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.closed {
		return nil, errors.New("broker closed")
	}
	b.next++
	s := &Subscription{feed: feed, profile: profile, queue: make(chan AccessUnit, QueueCapacity), done: make(chan struct{}), broker: b, id: b.next, seenEpochs: make(map[string]struct{})}
	if grant != nil {
		s.grant = *grant
	}
	if b.subs[feed] == nil {
		b.subs[feed] = make(map[uint64]*Subscription)
	}
	b.subs[feed][s.id] = s
	return s, nil
}

func (b *Broker) closeSubscriptionLocked(s *Subscription) {
	if s.closed {
		return
	}
	s.closed = true
	for {
		select {
		case <-s.queue:
		default:
			goto drained
		}
	}
drained:
	close(s.done)
	if feedSubs := b.subs[s.feed]; feedSubs != nil {
		delete(feedSubs, s.id)
		if len(feedSubs) == 0 {
			delete(b.subs, s.feed)
		}
	}
}

// Publish validates framing before fan-out. A slow subscriber is reset to an
// IDR boundary; arbitrary dependent P frames are never substituted for it.
func (b *Broker) Publish(unit AccessUnit) error {
	if !validFeed(unit.Feed) {
		return errors.New("unknown canonical feed")
	}
	if !validProfile(unit.Profile) {
		return errors.New("invalid feed profile")
	}
	if unit.SourceEpoch != "" && (unit.Timestamp <= 0 ||
		(unit.ClockDomain != string(ClockMonotonic) && unit.ClockDomain != string(ClockBoottime))) {
		return errors.New("invalid capture timestamp or source clock domain")
	}
	if len(unit.Config) == 0 || len(unit.Config) > maxCodecConfigBytes {
		return errors.New("codec config is empty or exceeds 64 KiB")
	}
	if len(unit.Payload) == 0 || len(unit.Payload) > maxPayloadBytes {
		return errors.New("H.264 access unit is empty or exceeds 1 MiB")
	}
	config, err := parseNALs(unit.Config)
	if err != nil || !containsType(config, 7) || !containsType(config, 8) {
		return errors.New("codec config must contain SPS and PPS")
	}
	if !matchesSupportedH264Profile(config) {
		return errors.New("H.264 SPS is outside the supported Constrained Baseline levels")
	}
	frames, err := parseNALs(unit.Payload)
	if err != nil {
		return err
	}
	idr := containsType(frames, 5)
	if unit.Keyframe != idr {
		return errors.New("H.264 keyframe metadata does not match IDR NAL")
	}
	unit.Config = append([]byte(nil), unit.Config...)
	unit.Payload = append([]byte(nil), unit.Payload...)
	unit.queuedAt = time.Now()
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.closed {
		return errors.New("broker closed")
	}
	for _, sub := range b.subs[unit.Feed] {
		if sub.profile != unit.Profile {
			continue
		}
		if sub.feed == "driver" && unit.DriverGrant != sub.grant {
			sub.decodable = false
			for {
				select {
				case <-sub.queue:
				default:
					goto purged
				}
			}
		purged:
			continue
		}
		if sub.pendingEpoch != "" && unit.SourceEpoch != sub.pendingEpoch {
			continue
		}
		if unit.SourceEpoch == "" && sub.sourceEpoch != "" {
			continue
		}
		if unit.SourceEpoch != "" && sub.sourceEpoch != unit.SourceEpoch {
			if _, replay := sub.seenEpochs[unit.SourceEpoch]; replay || len(sub.seenEpochs) >= 8 {
				continue
			}
			sub.sourceEpoch = unit.SourceEpoch
			sub.sourceClock = unit.ClockDomain
			sub.lastCapturedNS = 0
			sub.resetDecoder()
			sub.seenEpochs[unit.SourceEpoch] = struct{}{}
		}
		if unit.SourceEpoch != "" && (sub.sourceClock != unit.ClockDomain ||
			(sub.lastCapturedNS != 0 && (unit.Timestamp <= sub.lastCapturedNS ||
				!captureClockInWindow(unit.Timestamp-sub.sourceAnchor, unit.queuedAt.Sub(sub.arrivalAnchor))))) {
			sub.resetDecoder()
			continue
		}
		if !sub.decodable {
			if !idr {
				continue
			}
			sub.decodable = true
		}
		if unit.SourceEpoch != "" {
			if sub.lastCapturedNS == 0 {
				sub.sourceAnchor, sub.arrivalAnchor = unit.Timestamp, unit.queuedAt
			}
			sub.lastCapturedNS = unit.Timestamp
		}
		sub.pendingEpoch = ""
		copyUnit := unit
		select {
		case sub.queue <- copyUnit:
		default:
			sub.decodable = false
			for {
				select {
				case <-sub.queue:
				default:
					goto drained
				}
			}
		drained:
			// Require the next independently decodable access unit.
			if !idr {
				continue
			}
			sub.decodable = true
			select {
			case sub.queue <- copyUnit:
			default:
			}
		}
	}
	return nil
}

func (b *Broker) Close() {
	b.mu.Lock()
	b.closed = true
	var closing []*Subscription
	for _, feedSubs := range b.subs {
		for _, sub := range feedSubs {
			closing = append(closing, sub)
		}
	}
	b.subs = make(map[string]map[uint64]*Subscription)
	for _, sub := range closing {
		b.closeSubscriptionLocked(sub)
	}
	b.mu.Unlock()
	for _, sub := range closing {
		sub.finishClose()
	}
}

// resetDecoder runs under the broker lock and drops pending media that could
// depend on a picture we rejected.
func (s *Subscription) resetDecoder() {
	s.decodable = false
	for {
		select {
		case <-s.queue:
		default:
			return
		}
	}
}

func (b *Broker) Discontinue(feed string, profile Profile, epoch string) error {
	if !validFeed(feed) || !validProfile(profile) || epoch == "" {
		return errors.New("invalid discontinuity metadata")
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.closed {
		return errors.New("broker closed")
	}
	for _, sub := range b.subs[feed] {
		if sub.profile != profile {
			continue
		}
		if _, replay := sub.seenEpochs[epoch]; replay && epoch != sub.sourceEpoch {
			continue
		}
		sub.pendingEpoch = epoch
		sub.resetDecoder()
	}
	return nil
}

type driverGate struct {
	mu      sync.RWMutex
	current DriverGrant
	active  bool
}

func (g *driverGate) grant(id string) (DriverGrant, error) {
	if id == "" {
		return DriverGrant{}, errors.New("driver grant id required")
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.active {
		return DriverGrant{}, errors.New("driver grant already active")
	}
	g.current = DriverGrant{ID: id, Epoch: g.current.Epoch + 1}
	g.active = true
	return g.current, nil
}
func (g *driverGate) validLocked(token DriverGrant) bool {
	return g.active && token.ID == g.current.ID && token.Epoch == g.current.Epoch
}
func (g *driverGate) valid(token DriverGrant) bool {
	g.mu.RLock()
	defer g.mu.RUnlock()
	return g.validLocked(token)
}
func (g *driverGate) withValid(token DriverGrant, fn func() error) error {
	g.mu.RLock()
	defer g.mu.RUnlock()
	if !g.validLocked(token) {
		return errors.New("driver grant is stale or revoked")
	}
	return fn()
}
func (g *driverGate) revoke(token DriverGrant) bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	if !g.validLocked(token) {
		return false
	}
	g.active = false
	g.current.Epoch++
	return true
}

type Server struct {
	broker           *Broker
	devices          *DeviceRegistry
	lan              *lanICEPolicy
	gate             driverGate
	mu               sync.Mutex
	peers            map[uint64]*peerSession
	pendingPeers     map[uint64]*peerSession
	keyframeRequests map[keyframeKey]struct{}
	receiverReports  map[receiverReportKey]receiverReportSample
	receiverRevision map[keyframeKey]uint64
	pending          int
	next             atomic.Uint64
	closed           bool
	mediaEnabled     bool
}

type receiverReportKey struct {
	feed    string
	profile Profile
	peerID  uint64
}

type receiverReportSample struct {
	fractionLost uint8
	observedAt   time.Time
}

// ReceiverFeedback is an aggregate over fresh reports from active,
// authenticated peers. It deliberately contains no peer identifier, address,
// device label, or credential.
type ReceiverFeedback struct {
	Source       string  `json:"source"`
	Feed         string  `json:"feed"`
	Profile      Profile `json:"profile"`
	HasData      bool    `json:"has_data"`
	WorstLossPPM *uint32 `json:"worst_loss_ppm,omitempty"`
	Reporters    int     `json:"reporters"`
	Subscribers  int     `json:"subscribers"`
	Revision     uint64  `json:"revision"`
	AgeMS        *int64  `json:"age_ms,omitempty"`
}

type keyframeKey struct {
	feed    string
	profile Profile
}

// KeyframeRequest is a coalesced request from an authorized public viewer.
// The local producer consumes it through the existing loopback demand API.
type KeyframeRequest struct {
	Feed    string  `json:"feed"`
	Profile Profile `json:"profile"`
}

func NewServer(broker *Broker) *Server {
	if broker == nil {
		broker = NewBroker()
	}
	return &Server{
		broker: broker, peers: make(map[uint64]*peerSession), pendingPeers: make(map[uint64]*peerSession), mediaEnabled: true,
		keyframeRequests: make(map[keyframeKey]struct{}),
		receiverReports:  make(map[receiverReportKey]receiverReportSample),
		receiverRevision: make(map[keyframeKey]uint64),
	}
}

// ReceiverFeedbackSnapshot returns at most one aggregate row per public
// feed/profile. Only the latest fresh report from each active authenticated
// peer contributes. Subscriber counts come from the current broker snapshot,
// and report identities never leave this process.
func (s *Server) ReceiverFeedbackSnapshot(demands []SubscriberDemand) []ReceiverFeedback {
	now := time.Now()
	s.mu.Lock()
	subscribers := make(map[keyframeKey]int, len(demands))
	for _, demand := range demands {
		if demand.Feed != "driver" && validFeed(demand.Feed) && validProfile(demand.Profile) && demand.Subscribers >= 0 {
			subscribers[keyframeKey{feed: demand.Feed, profile: demand.Profile}] = demand.Subscribers
		}
	}
	peerDevices := make(map[uint64]string, len(s.peers))
	for id, peer := range s.peers {
		peerDevices[id] = peer.deviceID
	}
	samples := make(map[receiverReportKey]receiverReportSample, len(s.receiverReports))
	for key, sample := range s.receiverReports {
		if now.Sub(sample.observedAt) > ReceiverReportMaxAge {
			delete(s.receiverReports, key)
			continue
		}
		if _, activePeer := peerDevices[key.peerID]; !activePeer {
			delete(s.receiverReports, key)
			continue
		}
		samples[key] = sample
	}
	revisions := make(map[keyframeKey]uint64, len(s.receiverRevision))
	for key, revision := range s.receiverRevision {
		revisions[key] = revision
	}
	s.mu.Unlock()
	inactive := make(map[receiverReportKey]receiverReportSample)
	type aggregate struct {
		count int
		loss  uint8
		age   time.Duration
	}
	aggregates := make(map[keyframeKey]aggregate, 6)
	for key, sample := range samples {
		if !s.deviceAllowsFeed(peerDevices[key.peerID], key.feed) {
			inactive[key] = sample
			continue
		}
		stream := keyframeKey{feed: key.feed, profile: key.profile}
		value := aggregates[stream]
		value.count++
		if sample.fractionLost > value.loss {
			value.loss = sample.fractionLost
		}
		if age := now.Sub(sample.observedAt); age > value.age {
			value.age = age
		}
		aggregates[stream] = value
	}
	if len(inactive) > 0 {
		s.mu.Lock()
		for key, sample := range inactive {
			if current, exists := s.receiverReports[key]; exists && current == sample {
				delete(s.receiverReports, key)
			}
		}
		s.mu.Unlock()
	}
	out := make([]ReceiverFeedback, 0, 6)
	for _, feed := range canonicalFeedIDs[:3] {
		for _, profile := range []Profile{Primary, Secondary} {
			stream := keyframeKey{feed: feed, profile: profile}
			row := ReceiverFeedback{Source: "dtls-srtp-rtcp-rr", Feed: feed, Profile: profile,
				Subscribers: subscribers[stream], Revision: revisions[stream]}
			if value := aggregates[stream]; value.count > 0 {
				worst := uint32(value.loss) * 1_000_000 / 256
				age := value.age.Milliseconds()
				row.HasData = true
				row.WorstLossPPM = &worst
				row.Reporters = value.count
				row.AgeMS = &age
			}
			out = append(out, row)
		}
	}
	return out
}

func (s *Server) recordReceiverReport(peer *peerSession, feed *peerFeed, fractionLost uint8) {
	if peer == nil || feed == nil || feed.request.ID == "driver" || peer.deviceID == "" ||
		!validFeed(feed.request.ID) || !validProfile(feed.request.Profile) || !s.deviceAllowsFeed(peer.deviceID, feed.request.ID) {
		return
	}
	s.mu.Lock()
	if !s.closed && s.peers[peer.id] == peer {
		key := receiverReportKey{feed: feed.request.ID, profile: feed.request.Profile, peerID: peer.id}
		if _, exists := s.receiverReports[key]; exists || len(s.receiverReports) < maxReceiverReportEntries {
			s.receiverReports[key] = receiverReportSample{fractionLost: fractionLost, observedAt: time.Now()}
			stream := keyframeKey{feed: feed.request.ID, profile: feed.request.Profile}
			s.receiverRevision[stream]++
		}
	}
	s.mu.Unlock()
}

// SetMediaEnabled controls only WebRTC media admission. Disabling closes all
// current and negotiating viewer sessions; it does not change service, boot,
// hardware-approval, pairing, or encoder state. NewServer defaults enabled to
// preserve the existing service behavior until an operator explicitly toggles.
func (s *Server) SetMediaEnabled(enabled bool) {
	s.mu.Lock()
	if s.closed || s.mediaEnabled == enabled {
		s.mu.Unlock()
		return
	}
	s.mediaEnabled = enabled
	if !enabled {
		clear(s.keyframeRequests)
	}
	sessions := make([]*peerSession, 0, len(s.peers)+len(s.pendingPeers))
	if !enabled {
		for _, session := range s.peers {
			sessions = append(sessions, session)
		}
		for _, session := range s.pendingPeers {
			sessions = append(sessions, session)
		}
	}
	s.mu.Unlock()
	for _, session := range sessions {
		session.Close()
	}
}

// CloseMediaPeers ends established and negotiating viewer sessions without
// stopping the producer broker or listener lifecycle.
func (s *Server) CloseMediaPeers() {
	s.mu.Lock()
	sessions := make([]*peerSession, 0, len(s.peers)+len(s.pendingPeers))
	for _, session := range s.peers {
		sessions = append(sessions, session)
	}
	for _, session := range s.pendingPeers {
		sessions = append(sessions, session)
	}
	s.mu.Unlock()
	for _, session := range sessions {
		session.Close()
	}
}

// CloseLANPeers is used when the authenticated LAN listener is revoked while
// an independent loopback viewer remains available.
func (s *Server) CloseLANPeers() {
	s.mu.Lock()
	sessions := make([]*peerSession, 0, len(s.peers)+len(s.pendingPeers))
	for _, session := range s.peers {
		if session.peerAddr.IsValid() && !session.peerAddr.IsLoopback() {
			sessions = append(sessions, session)
		}
	}
	for _, session := range s.pendingPeers {
		if session.peerAddr.IsValid() && !session.peerAddr.IsLoopback() {
			sessions = append(sessions, session)
		}
	}
	s.mu.Unlock()
	for _, session := range sessions {
		session.Close()
	}
}

// SetDeviceRegistry binds authenticated LAN sessions to the private registry.
// It is set during construction before either listener starts.
func (s *Server) SetDeviceRegistry(registry *DeviceRegistry) { s.devices = registry }

// CloseDevicePeers revokes all established and negotiating sessions belonging
// to one enrolled device. WithActive also fences any concurrent frame write.
func (s *Server) CloseDevicePeers(deviceID string) {
	s.mu.Lock()
	sessions := make([]*peerSession, 0)
	for _, session := range s.peers {
		if session.deviceID == deviceID {
			sessions = append(sessions, session)
		}
	}
	for _, session := range s.pendingPeers {
		if session.deviceID == deviceID {
			sessions = append(sessions, session)
		}
	}
	s.mu.Unlock()
	for _, session := range sessions {
		session.Close()
	}
}

// CloseDeviceFeeds drops only sessions for this registered device that carry
// any newly forbidden feed. Other devices and unaffected sessions continue.
func (s *Server) CloseDeviceFeeds(deviceID string, forbidden []string) {
	blocked := make(map[string]struct{}, len(forbidden))
	for _, id := range forbidden {
		blocked[id] = struct{}{}
	}
	s.mu.Lock()
	candidates := make([]*peerSession, 0, len(s.peers)+len(s.pendingPeers))
	for _, session := range s.peers {
		if session.deviceID == deviceID {
			candidates = append(candidates, session)
		}
	}
	for _, session := range s.pendingPeers {
		if session.deviceID == deviceID {
			candidates = append(candidates, session)
		}
	}
	s.mu.Unlock()
	for _, session := range candidates {
		if sessionHasDeniedFeed(session, deviceID, blocked) {
			session.Close()
		}
	}
}

func sessionHasDeniedFeed(session *peerSession, deviceID string, blocked map[string]struct{}) bool {
	session.mu.Lock()
	defer session.mu.Unlock()
	if session.deviceID != deviceID {
		return false
	}
	for feedID := range session.feeds {
		if _, reject := blocked[feedID]; reject {
			return true
		}
	}
	return false
}

func (s *Server) deviceActive(id string) bool {
	if id == "" || s.devices == nil {
		return id == ""
	}
	return s.devices.Has(id)
}

func (s *Server) deviceAllowsFeed(id, feed string) bool {
	return id != "" && s.devices != nil && s.devices.AllowsFeeds(id, []string{feed})
}

// ActiveViewers reports established WebRTC sessions, not HTTP connections.
func (s *Server) ActiveViewers() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.peers)
}

func (s *Server) MediaEnabled() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return !s.closed && s.mediaEnabled
}

// TakeKeyframeRequests returns and clears the bounded canonical request set.
// Driver feedback is intentionally excluded from the sender control bridge.
func (s *Server) TakeKeyframeRequests() []KeyframeRequest {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]KeyframeRequest, 0, len(s.keyframeRequests))
	for _, feed := range canonicalFeedIDs[:3] {
		for _, profile := range []Profile{Primary, Secondary} {
			key := keyframeKey{feed: feed, profile: profile}
			if _, ok := s.keyframeRequests[key]; ok {
				out = append(out, KeyframeRequest{Feed: feed, Profile: profile})
				delete(s.keyframeRequests, key)
			}
		}
	}
	return out
}

func (s *Server) requestKeyframe(feed string, profile Profile) {
	if feed == "driver" || !validFeed(feed) || !validProfile(profile) {
		return
	}
	s.mu.Lock()
	if !s.closed {
		s.keyframeRequests[keyframeKey{feed: feed, profile: profile}] = struct{}{}
	}
	s.mu.Unlock()
}

func (s *Server) GrantDriver(id string) (DriverGrant, error) { return s.gate.grant(id) }

func (s *Server) RevokeDriver(token DriverGrant) bool {
	if !s.gate.revoke(token) {
		return false
	}
	s.mu.Lock()
	sessions := make([]*peerSession, 0, len(s.peers))
	for _, p := range s.peers {
		sessions = append(sessions, p)
	}
	s.mu.Unlock()
	for _, p := range sessions {
		p.revokeDriver(token)
	}
	return true
}

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/offer", s.handleOffer)
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusNoContent) })
	return loopbackOnly(mux)
}

// ListenAndServe deliberately binds only loopback. No public/LAN listener is
// exposed by default; callers must not replace this with an external bind.
func (s *Server) ListenAndServe(ctx context.Context, addr string) error {
	if addr == "" {
		addr = "127.0.0.1:8767"
	}
	host, _, err := net.SplitHostPort(addr)
	if err != nil {
		return err
	}
	ip := net.ParseIP(host)
	if ip == nil || !ip.IsLoopback() {
		return errors.New("signaling listener must bind to a loopback address")
	}
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return err
	}
	server := &http.Server{Handler: s.DevelopmentHandler(), ReadHeaderTimeout: 3 * time.Second, ReadTimeout: 5 * time.Second, WriteTimeout: 10 * time.Second, IdleTimeout: 20 * time.Second}
	go func() { <-ctx.Done(); _ = server.Shutdown(context.Background()) }()
	err = server.Serve(ln)
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}

func loopbackOnly(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		host, _, err := net.SplitHostPort(r.RemoteAddr)
		if err != nil {
			http.Error(w, "invalid peer", http.StatusForbidden)
			return
		}
		ip := net.ParseIP(host)
		if ip == nil || !ip.IsLoopback() {
			http.Error(w, "loopback signaling only", http.StatusForbidden)
			return
		}
		next.ServeHTTP(w, r)
	})
}

func (s *Server) handleOffer(w http.ResponseWriter, r *http.Request) {
	if r.Method != "POST" {
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	if r.ContentLength > MaxSignalingBody {
		http.Error(w, "offer too large", http.StatusRequestEntityTooLarge)
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, MaxSignalingBody)
	defer r.Body.Close()
	var req offerRequest
	dec := json.NewDecoder(r.Body)
	dec.DisallowUnknownFields()
	if err := dec.Decode(&req); err != nil {
		http.Error(w, "invalid offer", http.StatusBadRequest)
		return
	}
	if req.Offer.Type != webrtc.SDPTypeOffer || len(req.Offer.SDP) > MaxSignalingBody {
		http.Error(w, "offer required", http.StatusBadRequest)
		return
	}
	feeds, err := validateFeeds(req.Feeds)
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}
	if !requestFeedsAreCanonical(req.Feeds, feeds) {
		http.Error(w, "feed list must match canonical video m-line order", http.StatusBadRequest)
		return
	}
	if containsFeed(feeds, "driver") && (req.DriverGrant == nil || !s.gate.valid(*req.DriverGrant)) {
		http.Error(w, "driver feed requires current grant", http.StatusForbidden)
		return
	}
	deviceID := LANDeviceID(r.Context())
	if deviceID != "" && !s.deviceActive(deviceID) {
		http.Error(w, "device authorization revoked", http.StatusUnauthorized)
		return
	}
	s.mu.Lock()
	if s.closed || !s.mediaEnabled || len(s.peers)+s.pending >= MaxPeers {
		s.mu.Unlock()
		http.Error(w, "media unavailable", http.StatusServiceUnavailable)
		return
	}
	s.pending++
	s.mu.Unlock()
	reserved := true
	defer func() {
		if reserved {
			s.mu.Lock()
			s.pending--
			s.mu.Unlock()
		}
	}()
	feedLevels, err := offeredH264ProfileLevels(req.Offer.SDP, feeds)
	if err != nil {
		http.Error(w, "unsupported or ambiguous H.264 receive offer", http.StatusUnsupportedMediaType)
		return
	}
	profileLevels := make(map[string][3]byte, len(feeds))
	for i, feed := range feeds {
		profileLevels[feed.ID] = feedLevels[i]
	}
	peer, peerErr := netip.ParseAddrPort(r.RemoteAddr)
	if peerErr != nil {
		http.Error(w, "invalid peer address", http.StatusForbidden)
		return
	}
	pc, err := s.newPeerConnectionFor(peer.Addr())
	if err != nil {
		http.Error(w, "peer initialization failed", http.StatusInternalServerError)
		return
	}
	id := s.next.Add(1)
	var grant *DriverGrant
	if req.DriverGrant != nil {
		copyGrant := *req.DriverGrant
		grant = &copyGrant
	}
	session := &peerSession{id: id, server: s, pc: pc, peerAddr: peer.Addr(), deviceID: deviceID, feeds: make(map[string]*peerFeed), driverGrant: grant, closed: make(chan struct{})}
	s.mu.Lock()
	if s.closed || !s.mediaEnabled || !s.deviceActive(deviceID) {
		s.mu.Unlock()
		session.Close()
		http.Error(w, "media unavailable", http.StatusServiceUnavailable)
		return
	}
	s.pendingPeers[id] = session
	s.mu.Unlock()
	pc.OnConnectionStateChange(func(state webrtc.PeerConnectionState) { session.connectionStateChanged(state) })
	prepared := make([]*peerFeed, 0, len(feeds))
	cleanupPrepared := func() {
		for _, feed := range prepared {
			feed.sub.Close()
			_ = feed.sender.Stop()
		}
	}
	for _, f := range feeds {
		var sub *Subscription
		var e error
		if f.ID == "driver" {
			sub, e = s.broker.SubscribeDriver(f.Profile, *grant)
		} else {
			sub, e = s.broker.Subscribe(f.ID, f.Profile)
		}
		if e != nil {
			cleanupPrepared()
			session.Close()
			http.Error(w, "source unavailable", http.StatusServiceUnavailable)
			return
		}
		profileLevel := profileLevels[f.ID]
		track, e := newVideoRTPTrack(webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeH264, ClockRate: videoRTPClock, SDPFmtpLine: negotiatedH264SDPFmtpLine(profileLevel)}, f.ID)
		if e != nil {
			sub.Close()
			cleanupPrepared()
			session.Close()
			http.Error(w, "track setup failed", http.StatusInternalServerError)
			return
		}
		transceiver, e := pc.AddTransceiverFromTrack(track, webrtc.RTPTransceiverInit{
			Direction: webrtc.RTPTransceiverDirectionSendonly,
		})
		if e != nil {
			sub.Close()
			cleanupPrepared()
			session.Close()
			http.Error(w, "track setup failed", http.StatusInternalServerError)
			return
		}
		sender := transceiver.Sender()
		if e = transceiver.SetCodecPreferences([]webrtc.RTPCodecParameters{h264CodecParameters(profileLevel)}); e != nil {
			sub.Close()
			cleanupPrepared()
			session.Close()
			http.Error(w, "track codec setup failed", http.StatusInternalServerError)
			return
		}
		pf := &peerFeed{request: f, sub: sub, sender: sender, track: track, profileLevel: profileLevel}
		if f.ID == "driver" {
			pf.grant = *grant
		}
		prepared = append(prepared, pf)
	}
	if err = session.installFeeds(prepared); err != nil {
		cleanupPrepared()
		session.Close()
		http.Error(w, "peer closed during feed setup", http.StatusServiceUnavailable)
		return
	}
	session.startEstablishTimeout(ConnectionEstablishTimeout)
	if err = pc.SetRemoteDescription(req.Offer); err != nil {
		session.Close()
		http.Error(w, "invalid remote offer", http.StatusBadRequest)
		return
	}
	// SetRemoteDescription may create or associate transceivers from the
	// offer's m-lines. Reapply the exact feed codec preference to the now
	// associated sender before Pion constructs the answer.
	for _, feed := range prepared {
		if err = setTrackH264ProfilePreference(pc, feed.sender, feed.profileLevel); err != nil {
			session.Close()
			http.Error(w, "track codec setup failed", http.StatusInternalServerError)
			return
		}
	}
	answer, err := pc.CreateAnswer(nil)
	if err != nil {
		session.Close()
		http.Error(w, "answer creation failed", http.StatusInternalServerError)
		return
	}
	gather := webrtc.GatheringCompletePromise(pc)
	if err = pc.SetLocalDescription(answer); err != nil {
		session.Close()
		http.Error(w, "answer setup failed", http.StatusInternalServerError)
		return
	}
	select {
	case <-gather:
	case <-r.Context().Done():
		session.Close()
		return
	case <-time.After(5 * time.Second):
		session.Close()
		http.Error(w, "ICE gathering timeout", http.StatusGatewayTimeout)
		return
	}
	local := pc.LocalDescription()
	if local == nil || strings.Contains(local.SDP, " typ srflx ") || strings.Contains(local.SDP, " typ relay ") {
		session.Close()
		http.Error(w, "non-host ICE candidate rejected", http.StatusInternalServerError)
		return
	}
	if err = validateH264AnswerForFeeds(local.SDP, feeds, feedLevels); err != nil {
		session.Close()
		http.Error(w, "negotiated H.264 format is incompatible with the requested feed mode", http.StatusUnsupportedMediaType)
		return
	}
	register := func() error {
		s.mu.Lock()
		defer s.mu.Unlock()
		select {
		case <-session.closed:
			return errors.New("peer closed during negotiation")
		default:
		}
		if s.closed || !s.mediaEnabled || len(s.peers) >= MaxPeers || !s.deviceActive(session.deviceID) {
			return errors.New("peer limit reached")
		}
		s.pending--
		reserved = false
		delete(s.pendingPeers, id)
		s.peers[id] = session
		return nil
	}
	if containsFeed(feeds, "driver") {
		err = s.gate.withValid(*req.DriverGrant, register)
	} else {
		err = register()
	}
	if err != nil {
		session.Close()
		http.Error(w, "grant expired or peer limit reached", http.StatusForbidden)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	_ = json.NewEncoder(w).Encode(answerResponse{Answer: *local})
}

func (s *Server) newPeerConnection() (*webrtc.PeerConnection, error) {
	return s.newPeerConnectionFor(netip.Addr{})
}

func (s *Server) newPeerConnectionFor(peer netip.Addr) (*webrtc.PeerConnection, error) {
	engine := webrtc.SettingEngine{}
	engine.SetNetworkTypes([]webrtc.NetworkType{webrtc.NetworkTypeUDP4})
	if s.lan == nil || peer.IsLoopback() {
		engine.SetIncludeLoopbackCandidate(true)
		engine.SetIPFilter(func(ip net.IP) bool { return ip.IsLoopback() })
	} else {
		if !peer.Is4() || !s.lan.scope.Contains(peer) {
			return nil, errors.New("LAN ICE requires the authenticated client's private address")
		}
		engine.SetInterfaceFilter(func(name string) bool { return name == s.lan.interfaceName })
		engine.SetIPFilter(func(ip net.IP) bool { return ip.Equal(s.lan.bind.AsSlice()) })
		engine.SetRemoteIPFilter(func(ip net.IP) bool { return ip.Equal(peer.AsSlice()) })
	}
	mediaEngine := &webrtc.MediaEngine{}
	if err := mediaEngine.RegisterCodec(h264CodecParameters(negotiatedH264ProfileLevelID), webrtc.RTPCodecTypeVideo); err != nil {
		return nil, err
	}
	if err := mediaEngine.RegisterCodec(h264CodecParameters(h264ConstrainedBaselineLevel32), webrtc.RTPCodecTypeVideo); err != nil {
		return nil, err
	}
	api := webrtc.NewAPI(webrtc.WithMediaEngine(mediaEngine), webrtc.WithSettingEngine(engine))
	return api.NewPeerConnection(webrtc.Configuration{})
}

func h264CodecParameters(level [3]byte) webrtc.RTPCodecParameters {
	payloadType := webrtc.PayloadType(102)
	if level == h264ConstrainedBaselineLevel32 {
		payloadType = 103
	}
	return webrtc.RTPCodecParameters{
		RTPCodecCapability: webrtc.RTPCodecCapability{
			MimeType:     webrtc.MimeTypeH264,
			ClockRate:    videoRTPClock,
			SDPFmtpLine:  negotiatedH264SDPFmtpLine(level),
			RTCPFeedback: []webrtc.RTCPFeedback{{Type: "nack"}, {Type: "nack", Parameter: "pli"}},
		},
		PayloadType: payloadType,
	}
}

func setTrackH264ProfilePreference(pc *webrtc.PeerConnection, sender *webrtc.RTPSender, level [3]byte) error {
	for _, transceiver := range pc.GetTransceivers() {
		if transceiver.Sender() == sender {
			return transceiver.SetCodecPreferences([]webrtc.RTPCodecParameters{h264CodecParameters(level)})
		}
	}
	return errors.New("video sender has no matching transceiver")
}

func validateFeeds(feeds []requestFeed) ([]requestFeed, error) {
	if len(feeds) == 0 || len(feeds) > MaxFeedsPerPeer {
		return nil, errors.New("one to four feeds required")
	}
	seen := map[string]bool{}
	out := make([]requestFeed, 0, len(feeds))
	for _, id := range canonicalFeedIDs {
		for _, f := range feeds {
			if f.ID == id {
				if seen[id] {
					return nil, errors.New("duplicate feed")
				}
				seen[id] = true
				if f.Profile == "" {
					f.Profile = Primary
				}
				if !validProfile(f.Profile) {
					return nil, errors.New("invalid feed profile")
				}
				out = append(out, f)
			}
		}
	}
	if len(out) != len(feeds) {
		return nil, errors.New("unknown feed id")
	}
	return out, nil
}

func requestFeedsAreCanonical(requested, canonical []requestFeed) bool {
	if len(requested) != len(canonical) {
		return false
	}
	for i := range canonical {
		if requested[i].ID != canonical[i].ID {
			return false
		}
	}
	return true
}

type peerSession struct {
	mu              sync.Mutex
	id              uint64
	server          *Server
	pc              *webrtc.PeerConnection
	peerAddr        netip.Addr
	deviceID        string
	feeds           map[string]*peerFeed
	driverGrant     *DriverGrant
	closed          chan struct{}
	once            sync.Once
	disconnectTimer *time.Timer
	establishTimer  *time.Timer
}
type peerFeed struct {
	request      requestFeed
	profileLevel [3]byte
	sub          *Subscription
	sender       *webrtc.RTPSender
	track        webrtc.TrackLocal
	grant        DriverGrant
	sendMu       sync.RWMutex
	write        func(media.Sample) error
}

func (p *peerSession) installFeeds(feeds []*peerFeed) error {
	if err := p.publishFeeds(feeds); err != nil {
		return err
	}
	return p.startFeedWorkers(feeds)
}

func (p *peerSession) publishFeeds(feeds []*peerFeed) error {
	p.mu.Lock()
	select {
	case <-p.closed:
		p.mu.Unlock()
		return errors.New("peer closed during feed setup")
	default:
	}
	for _, feed := range feeds {
		if _, exists := p.feeds[feed.request.ID]; exists {
			p.mu.Unlock()
			return errors.New("duplicate peer feed")
		}
	}
	for _, feed := range feeds {
		p.feeds[feed.request.ID] = feed
	}
	p.mu.Unlock()
	return nil
}

func (p *peerSession) startFeedWorkers(feeds []*peerFeed) error {
	for _, feed := range feeds {
		select {
		case <-p.closed:
			return errors.New("peer closed during feed setup")
		default:
		}
		if err := feed.sub.startWorkers(2, func() {
			feed.sendMu.Lock()
			defer feed.sendMu.Unlock()
			_ = feed.sender.Stop()
		}); err != nil {
			return err
		}
		go func() {
			defer feed.sub.workerDone()
			p.pump(feed)
		}()
		go func() {
			defer feed.sub.workerDone()
			p.readRTCP(feed)
		}()
	}
	return nil
}

func (p *peerSession) pump(feed *peerFeed) {
	for {
		select {
		case <-p.closed:
			return
		case <-feed.sub.Done():
			return
		case unit, ok := <-feed.sub.queue:
			if !ok {
				return
			}
			if unit.Feed != feed.request.ID || unit.Profile != feed.request.Profile {
				continue
			}
			duration := nominalFrameInterval(feed.request.Profile)
			if err := p.sendAccessUnit(feed, unit, duration); err != nil {
				if feed.request.ID == "driver" && unit.DriverGrant == feed.grant {
					go p.revokeDriver(feed.grant)
					return
				}
			}
		}
	}
}

func (p *peerSession) sendAccessUnit(feed *peerFeed, unit AccessUnit, duration time.Duration) error {
	if unit.Feed != feed.request.ID || unit.Profile != feed.request.Profile {
		return errors.New("access unit does not match peer feed")
	}
	if feed.request.ID == "driver" && unit.DriverGrant != feed.grant {
		return errors.New("driver access unit grant mismatch")
	}
	level := feed.profileLevel
	if level == ([3]byte{}) {
		level = negotiatedH264ProfileLevelID
	}
	nals, err := parseNALs(unit.Config)
	if err != nil || !matchesH264SourceWithinLevel(nals, level) {
		return errors.New("access unit SPS does not match this feed's negotiated H.264 level")
	}
	writeActive := func() error {
		feed.sendMu.RLock()
		defer feed.sendMu.RUnlock()
		select {
		case <-p.closed:
			return errors.New("peer closed")
		case <-feed.sub.Done():
			return errors.New("feed closed")
		default:
			return feed.writeUnit(unit, duration)
		}
	}
	if feed.request.ID != "driver" {
		if p.deviceID != "" {
			if p.server.devices == nil {
				return errors.New("device registry unavailable")
			}
			active, err := p.server.devices.WithActiveFeed(p.deviceID, feed.request.ID, writeActive)
			if !active {
				return errors.New("device authorization revoked")
			}
			return err
		}
		return writeActive()
	}
	return p.server.gate.withValid(feed.grant, func() error {
		return writeActiveWithSessionState(p, feed, unit, duration)
	})
}

func writeActiveWithSessionState(p *peerSession, feed *peerFeed, unit AccessUnit, duration time.Duration) error {
	feed.sendMu.RLock()
	defer feed.sendMu.RUnlock()
	select {
	case <-p.closed:
		return errors.New("peer closed")
	case <-feed.sub.Done():
		return errors.New("feed closed")
	default:
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.driverGrant == nil || *p.driverGrant != feed.grant || p.feeds["driver"] != feed {
		return errors.New("driver feed grant no longer active")
	}
	return feed.writeUnit(unit, duration)
}

func (f *peerFeed) writeUnit(unit AccessUnit, duration time.Duration) error {
	if f.write != nil {
		return f.write(media.Sample{Data: toAnnexB(unit), Duration: duration})
	}
	if track, ok := f.track.(*videoRTPTrack); ok {
		return track.writeUnit(unit)
	}
	return errors.New("peer has no RTP writer")
}

func toAnnexB(unit AccessUnit) []byte {
	config, _ := parseNALs(unit.Config)
	frame, _ := parseNALs(unit.Payload)
	var out []byte
	for _, nal := range append(config, frame...) {
		out = append(out, 0, 0, 0, 1)
		out = append(out, nal...)
	}
	return out
}

func (p *peerSession) revokeDriver(token DriverGrant) {
	p.mu.Lock()
	if p.driverGrant == nil || *p.driverGrant != token {
		p.mu.Unlock()
		return
	}
	feed := p.feeds["driver"]
	delete(p.feeds, "driver")
	p.driverGrant = nil
	p.mu.Unlock()
	if feed != nil {
		feed.sub.Close()
	}
}
func (p *peerSession) connectionStateChanged(state webrtc.PeerConnectionState) {
	p.mu.Lock()
	if state == webrtc.PeerConnectionStateConnected {
		if p.establishTimer != nil {
			p.establishTimer.Stop()
			p.establishTimer = nil
		}
		if p.disconnectTimer != nil {
			p.disconnectTimer.Stop()
			p.disconnectTimer = nil
		}
		p.mu.Unlock()
		return
	}
	if state == webrtc.PeerConnectionStateDisconnected {
		if p.disconnectTimer == nil {
			p.disconnectTimer = time.AfterFunc(10*time.Second, func() {
				if p.pc.ConnectionState() == webrtc.PeerConnectionStateDisconnected || p.pc.ConnectionState() == webrtc.PeerConnectionStateFailed {
					p.Close()
				}
			})
		}
		p.mu.Unlock()
		return
	}
	if p.disconnectTimer != nil {
		p.disconnectTimer.Stop()
		p.disconnectTimer = nil
	}
	p.mu.Unlock()
	if state == webrtc.PeerConnectionStateFailed || state == webrtc.PeerConnectionStateClosed {
		p.Close()
	}
}
func (p *peerSession) startEstablishTimeout(timeout time.Duration) {
	p.mu.Lock()
	defer p.mu.Unlock()
	select {
	case <-p.closed:
		return
	default:
	}
	if p.pc.ConnectionState() == webrtc.PeerConnectionStateConnected {
		return
	}
	p.establishTimer = time.AfterFunc(timeout, func() {
		if p.pc.ConnectionState() != webrtc.PeerConnectionStateConnected {
			p.Close()
		}
	})
}
func (p *peerSession) readRTCP(feed *peerFeed) {
	buf := make([]byte, 1500)
	for {
		n, _, err := feed.sender.Read(buf)
		if err != nil {
			return
		}
		packets, err := rtcp.Unmarshal(buf[:n])
		if err != nil {
			continue
		}
		p.handleRTCPFeedback(feed, packets)
	}
}

func (p *peerSession) handleRTCPFeedback(feed *peerFeed, packets []rtcp.Packet) {
	if feed == nil || feed.request.ID == "driver" {
		return
	}
	var expectedSSRC uint32
	if feed.sender != nil {
		parameters := feed.sender.GetParameters()
		if len(parameters.Encodings) == 1 {
			expectedSSRC = uint32(parameters.Encodings[0].SSRC)
		}
	}
	for _, packet := range packets {
		switch report := packet.(type) {
		case *rtcp.PictureLossIndication, *rtcp.FullIntraRequest:
			p.server.requestKeyframe(feed.request.ID, feed.request.Profile)
		case *rtcp.ReceiverReport:
			if expectedSSRC == 0 {
				continue
			}
			for _, block := range report.Reports {
				if block.SSRC == expectedSSRC {
					p.server.recordReceiverReport(p, feed, block.FractionLost)
					break
				}
			}
		}
	}
}
func (p *peerSession) Close() {
	p.once.Do(func() {
		close(p.closed)
		p.mu.Lock()
		if p.disconnectTimer != nil {
			p.disconnectTimer.Stop()
			p.disconnectTimer = nil
		}
		if p.establishTimer != nil {
			p.establishTimer.Stop()
			p.establishTimer = nil
		}
		feeds := make([]*peerFeed, 0, len(p.feeds))
		for _, f := range p.feeds {
			feeds = append(feeds, f)
		}
		p.feeds = make(map[string]*peerFeed)
		p.driverGrant = nil
		p.mu.Unlock()
		for _, f := range feeds {
			f.sub.Close()
		}
		_ = p.pc.Close()
		p.server.mu.Lock()
		delete(p.server.peers, p.id)
		delete(p.server.pendingPeers, p.id)
		for key := range p.server.receiverReports {
			if key.peerID == p.id {
				delete(p.server.receiverReports, key)
			}
		}
		p.server.mu.Unlock()
	})
}

func (s *Server) Close() {
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		return
	}
	s.closed = true
	clear(s.keyframeRequests)
	clear(s.receiverReports)
	clear(s.receiverRevision)
	peers := make([]*peerSession, 0, len(s.peers)+len(s.pendingPeers))
	for _, p := range s.peers {
		peers = append(peers, p)
	}
	for _, p := range s.pendingPeers {
		peers = append(peers, p)
	}
	s.mu.Unlock()
	for _, p := range peers {
		p.Close()
	}
	// A LAN viewer borrows the producer's broker; disabling LAN must not
	// stop the local capture source or an independent loopback viewer.
	if s.lan == nil {
		s.broker.Close()
	}
}

func validFeed(feed string) bool {
	for _, v := range canonicalFeedIDs {
		if feed == v {
			return true
		}
	}
	return false
}
func validProfile(profile Profile) bool { return profile == Primary || profile == Secondary }
func containsFeed(feeds []requestFeed, feed string) bool {
	for _, f := range feeds {
		if f.ID == feed {
			return true
		}
	}
	return false
}
