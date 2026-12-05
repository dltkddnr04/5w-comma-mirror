package webrtcmirror

import (
	"bytes"
	"encoding/json"
	"net/http/httptest"
	"net/netip"
	"testing"
	"time"

	"github.com/pion/webrtc/v4"
)

func TestMediaAdmissionClosesCurrentViewerAndAllowsExplicitResume(t *testing.T) {
	broker := NewBroker()
	server := NewServer(broker)
	defer server.Close()
	pc, err := server.newPeerConnection()
	if err != nil {
		t.Fatal(err)
	}
	sub, err := broker.Subscribe("ui", Primary)
	if err != nil {
		t.Fatal(err)
	}
	session := &peerSession{id: 901, server: server, pc: pc, feeds: map[string]*peerFeed{
		"ui": {request: requestFeed{ID: "ui", Profile: Primary}, sub: sub},
	}, closed: make(chan struct{})}
	server.mu.Lock()
	server.peers[session.id] = session
	server.mu.Unlock()
	pendingPC, err := server.newPeerConnection()
	if err != nil {
		t.Fatal(err)
	}
	pending := &peerSession{id: 902, server: server, pc: pendingPC, feeds: map[string]*peerFeed{}, closed: make(chan struct{})}
	server.mu.Lock()
	server.pendingPeers[pending.id] = pending
	server.mu.Unlock()
	if got := server.ActiveViewers(); got != 1 {
		t.Fatalf("active viewers = %d, want 1", got)
	}

	server.SetMediaEnabled(false)
	select {
	case <-session.closed:
	case <-time.After(time.Second):
		t.Fatal("disable did not close active viewer")
	}
	select {
	case <-sub.Done():
	case <-time.After(time.Second):
		t.Fatal("disable did not release media subscription")
	}
	select {
	case <-pending.closed:
	case <-time.After(time.Second):
		t.Fatal("disable did not close negotiating viewer")
	}
	if server.ActiveViewers() != 0 || server.MediaEnabled() {
		t.Fatal("media disable left active state")
	}

	request, err := json.Marshal(offerRequest{
		Offer: webrtc.SessionDescription{Type: webrtc.SDPTypeOffer, SDP: "v=0\r\n"},
		Feeds: []requestFeed{{ID: "ui", Profile: Primary}},
	})
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest("POST", "/v1/offer", bytes.NewReader(request))
	req.RemoteAddr = "127.0.0.1:34567"
	response := httptest.NewRecorder()
	server.handleOffer(response, req)
	if response.Code != 503 {
		t.Fatalf("offer while disabled status=%d, want 503", response.Code)
	}
	if server.ActiveViewers() != 0 {
		t.Fatal("disabled offer created a viewer")
	}

	server.SetMediaEnabled(true)
	if !server.MediaEnabled() {
		t.Fatal("explicit enable did not reopen media admission")
	}
}

func TestMediaAdmissionDefaultsEnabledAndPreservesService(t *testing.T) {
	server := NewServer(NewBroker())
	defer server.Close()
	if !server.MediaEnabled() {
		t.Fatal("new server must preserve existing enabled behavior")
	}
	server.SetMediaEnabled(false)
	if server.closed {
		t.Fatal("media toggle changed service lifecycle")
	}
	server.SetMediaEnabled(true)
	if server.closed {
		t.Fatal("media re-enable changed service lifecycle")
	}
}

func TestSharedLANServerPreservesLoopbackViewerAndRevokesOnlyLANPeers(t *testing.T) {
	server := NewServer(NewBroker())
	server.lan = &lanICEPolicy{bind: netip.MustParseAddr("192.168.0.92"), scope: netip.MustParsePrefix("192.168.0.0/24"), interfaceName: "wlan0"}
	defer server.Close()

	localPC, err := server.newPeerConnectionFor(netip.MustParseAddr("127.0.0.1"))
	if err != nil {
		t.Fatalf("shared server rejected existing loopback viewer: %v", err)
	}
	lanPC, err := server.newPeerConnectionFor(netip.MustParseAddr("192.168.0.44"))
	if err != nil {
		t.Fatalf("shared server rejected scoped LAN viewer: %v", err)
	}
	local := &peerSession{id: 920, server: server, pc: localPC, peerAddr: netip.MustParseAddr("127.0.0.1"), feeds: map[string]*peerFeed{}, closed: make(chan struct{})}
	lan := &peerSession{id: 921, server: server, pc: lanPC, peerAddr: netip.MustParseAddr("192.168.0.44"), feeds: map[string]*peerFeed{}, closed: make(chan struct{})}
	server.mu.Lock()
	server.peers[local.id] = local
	server.peers[lan.id] = lan
	server.mu.Unlock()
	server.CloseLANPeers()
	select {
	case <-lan.closed:
	case <-time.After(time.Second):
		t.Fatal("LAN revocation did not close LAN peer")
	}
	select {
	case <-local.closed:
		t.Fatal("LAN revocation closed independent loopback peer")
	default:
	}
	if server.ActiveViewers() != 1 {
		t.Fatalf("active viewers after LAN-only revoke=%d, want loopback peer only", server.ActiveViewers())
	}
}
