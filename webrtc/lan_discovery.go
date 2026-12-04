package webrtcmirror

import (
	"context"
	"encoding/binary"
	"errors"
	"net"
	"net/netip"
	"strconv"
	"time"

	"golang.org/x/net/ipv4"
)

const (
	LANDiscoveryPort    = 8770
	HTTPSOfferPort      = 8769
	lanDiscoverySize    = 4 + 1 + 16
	lanDiscoveryMagic   = "C5WD"
	lanDiscoveryVersion = 2
)

// LANDiscovery responds to the HTTPS discovery version of the nonce-only C5WD protocol. It is
// constructed only alongside explicitly configured private HTTPS signaling.
// It discloses no credential and its port hint is fixed to the HTTPS endpoint.
type LANDiscovery struct {
	interfaceIndex int
	local          netip.Addr
	broadcast      netip.Addr
	scope          netip.Prefix
}

func NewLANDiscovery(config LANSignalingConfig) (*LANDiscovery, error) {
	if config.Bind.Port() != HTTPSOfferPort {
		return nil, errors.New("LAN discovery requires HTTPS port 8769; enter a custom port manually")
	}
	if err := scopeAssignedToInterface(config); err != nil {
		return nil, err
	}
	if !config.Scope.IsValid() || !config.Scope.Addr().Is4() ||
		config.Scope.Bits() < 16 || config.Scope.Bits() > 30 {
		return nil, errors.New("LAN discovery requires a private broadcast subnet between /16 and /30")
	}
	iface, err := net.InterfaceByName(config.Interface)
	if err != nil || iface.Flags&net.FlagUp == 0 || iface.Flags&net.FlagLoopback != 0 || iface.Flags&net.FlagPointToPoint != 0 {
		return nil, errors.New("LAN discovery interface is unavailable or not broadcast capable")
	}
	addresses, err := iface.Addrs()
	if err != nil {
		return nil, err
	}
	var local netip.Addr
	var mask netip.Prefix
	for _, raw := range addresses {
		prefix, parseErr := netip.ParsePrefix(raw.String())
		if parseErr != nil || !prefix.Addr().Is4() || prefix.Addr() != config.Bind.Addr() {
			continue
		}
		if mask.IsValid() {
			return nil, errors.New("LAN discovery address is ambiguous on the selected interface")
		}
		mask = prefix
		local = prefix.Addr()
	}
	if !mask.IsValid() || mask.Bits() < 16 || mask.Bits() > 30 ||
		!config.Scope.Contains(local) || config.Scope.Bits() < mask.Bits() {
		return nil, errors.New("LAN discovery scope does not match the selected interface subnet")
	}
	var broadcastBytes [4]byte
	localBytes := local.As4()
	broadcastBytes = localBytes
	for bit := mask.Bits(); bit < 32; bit++ {
		broadcastBytes[bit/8] |= 1 << (7 - bit%8)
	}
	broadcast := netip.AddrFrom4(broadcastBytes)
	if !broadcast.IsPrivate() {
		return nil, errors.New("LAN discovery broadcast is outside private IPv4 space")
	}
	return &LANDiscovery{interfaceIndex: iface.Index, local: local, broadcast: broadcast, scope: config.Scope}, nil
}

func handleLANDiscoveryRequest(data []byte, source netip.Addr, scope netip.Prefix) []byte {
	if len(data) != lanDiscoverySize || !source.Is4() || !source.IsPrivate() ||
		!scope.IsValid() || !scope.Contains(source) || string(data[:4]) != lanDiscoveryMagic || data[4] != lanDiscoveryVersion {
		return nil
	}
	response := make([]byte, lanDiscoverySize+2)
	copy(response, data)
	binary.BigEndian.PutUint16(response[lanDiscoverySize:], HTTPSOfferPort)
	return response
}

func (d *LANDiscovery) ListenAndServe(ctx context.Context) error {
	if d == nil || d.interfaceIndex <= 0 || !d.local.Is4() || !d.broadcast.Is4() {
		return errors.New("LAN discovery is not configured")
	}
	packet, err := net.ListenPacket("udp4", net.JoinHostPort("", strconv.Itoa(LANDiscoveryPort)))
	if err != nil {
		return err
	}
	defer packet.Close()
	conn := ipv4.NewPacketConn(packet)
	if err = conn.SetControlMessage(ipv4.FlagInterface|ipv4.FlagDst, true); err != nil {
		return err
	}
	done := make(chan struct{})
	defer close(done)
	go func() {
		select {
		case <-ctx.Done():
			_ = packet.Close()
		case <-done:
		}
	}()
	buf := make([]byte, lanDiscoverySize+1)
	for {
		_ = packet.SetReadDeadline(time.Now().Add(500 * time.Millisecond))
		n, control, source, readErr := conn.ReadFrom(buf)
		if ctx.Err() != nil {
			return nil
		}
		if readErr != nil {
			if timeout, ok := readErr.(net.Error); ok && timeout.Timeout() {
				continue
			}
			return readErr
		}
		if control == nil || control.IfIndex != d.interfaceIndex || len(control.Dst) != net.IPv4len {
			continue
		}
		destination := netip.AddrFrom4([4]byte(control.Dst))
		if destination != d.broadcast {
			continue
		}
		peer, ok := source.(*net.UDPAddr)
		if !ok {
			continue
		}
		peerIP, ok := netip.AddrFromSlice(peer.IP)
		if !ok {
			continue
		}
		peerIP = peerIP.Unmap()
		if peerIP == d.local || peerIP == d.broadcast {
			continue
		}
		response := handleLANDiscoveryRequest(buf[:n], peerIP, d.scope)
		if response == nil {
			continue
		}
		_, _ = conn.WriteTo(response, &ipv4.ControlMessage{
			IfIndex: d.interfaceIndex,
			Src:     net.IP(d.local.AsSlice()),
		}, peer)
	}
}
