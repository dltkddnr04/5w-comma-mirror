package webrtcmirror

import (
	"bytes"
	"encoding/binary"
	"net/netip"
	"testing"
)

func discoveryRequest() []byte {
	request := make([]byte, lanDiscoverySize)
	copy(request[:4], lanDiscoveryMagic)
	request[4] = lanDiscoveryVersion
	for i := 5; i < len(request); i++ {
		request[i] = byte(i)
	}
	return request
}

func TestLANDiscoveryEchoesOnlyPrivateScopedNonceAndFixedHTTPSPort(t *testing.T) {
	scope := netip.MustParsePrefix("192.168.25.0/24")
	request := discoveryRequest()
	response := handleLANDiscoveryRequest(request, netip.MustParseAddr("192.168.25.90"), scope)
	if len(response) != lanDiscoverySize+2 || !bytes.Equal(response[:lanDiscoverySize], request) {
		t.Fatalf("bad nonce response: %x", response)
	}
	if got := binary.BigEndian.Uint16(response[lanDiscoverySize:]); got != HTTPSOfferPort {
		t.Fatalf("advertised port = %d, want fixed TLS port %d", got, HTTPSOfferPort)
	}
}

func TestLANDiscoveryRejectsMalformedOrOutOfScopeRequests(t *testing.T) {
	scope := netip.MustParsePrefix("10.40.0.0/16")
	request := discoveryRequest()
	cases := []struct {
		name   string
		data   []byte
		source netip.Addr
	}{
		{"short", request[:len(request)-1], netip.MustParseAddr("10.40.1.2")},
		{"long", append(append([]byte{}, request...), 0), netip.MustParseAddr("10.40.1.2")},
		{"magic", append([]byte("NOPE"), request[4:]...), netip.MustParseAddr("10.40.1.2")},
		{"version", append(append([]byte{}, request[:4]...), append([]byte{1}, request[5:]...)...), netip.MustParseAddr("10.40.1.2")},
		{"public-source", request, netip.MustParseAddr("8.8.8.8")},
		{"carrier-grade-source", request, netip.MustParseAddr("100.64.0.2")},
		{"link-local-source", request, netip.MustParseAddr("169.254.0.2")},
		{"off-subnet-private-source", request, netip.MustParseAddr("10.41.1.2")},
		{"ipv6-source", request, netip.MustParseAddr("2001:db8::1")},
	}
	for _, test := range cases {
		t.Run(test.name, func(t *testing.T) {
			if response := handleLANDiscoveryRequest(test.data, test.source, scope); response != nil {
				t.Fatalf("unexpected discovery response: %x", response)
			}
		})
	}
}

func TestLANDiscoveryRejectsCustomOfferPort(t *testing.T) {
	_, err := NewLANDiscovery(LANSignalingConfig{
		Bind:  netip.MustParseAddrPort("192.168.25.2:9000"),
		Scope: netip.MustParsePrefix("192.168.25.0/24"),
	})
	if err == nil || err.Error() != "LAN discovery requires HTTPS port 8769; enter a custom port manually" {
		t.Fatalf("custom port must use manual entry: %v", err)
	}
}
