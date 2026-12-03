package webrtcmirror

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"strings"
	"time"
)

const (
	ipcV3HeaderSize = 38
	maxIPCEpoch     = 128
	maxIPCRecord    = 8 * 1024 * 1024
)

type SourceClock string

const (
	ClockMonotonic SourceClock = "monotonic_ns"
	ClockBoottime  SourceClock = "boottime_ns"
)

// SourceEnvelope retains source identity and clock metadata through validation.
type SourceEnvelope struct {
	Feed       string
	Profile    Profile
	Kind       string
	Clock      SourceClock
	Epoch      string
	Sequence   uint64
	CapturedNS uint64
	Config     []byte
	Payload    []byte
}

func ReadSourceEnvelope(r io.Reader) (SourceEnvelope, error) {
	var out SourceEnvelope
	header := make([]byte, ipcV3HeaderSize)
	if _, err := io.ReadFull(r, header); err != nil {
		return out, err
	}
	if string(header[:4]) != "CMIP" || header[4] != 3 || header[5] != 1 || header[10] != 0 || header[11] != 0 {
		return out, errors.New("unsupported media IPC header")
	}
	feedID, kind, profile, clock := header[6], header[7], header[8], header[9]
	if feedID >= byte(len(canonicalFeedIDs)) || kind > 3 || profile > 1 || clock > 1 {
		return out, errors.New("invalid media IPC metadata")
	}
	sequence := binary.BigEndian.Uint64(header[12:20])
	captured := binary.BigEndian.Uint64(header[20:28])
	configLen := binary.BigEndian.Uint32(header[28:32])
	payloadLen := binary.BigEndian.Uint32(header[32:36])
	epochLen := binary.BigEndian.Uint16(header[36:38])
	if epochLen == 0 || epochLen > maxIPCEpoch || configLen > 64*1024 ||
		payloadLen > 1024*1024 || configLen+payloadLen > maxIPCRecord || captured == 0 {
		return out, errors.New("invalid media IPC lengths or timestamp")
	}
	data := make([]byte, int(epochLen)+int(configLen)+int(payloadLen))
	if _, err := io.ReadFull(r, data); err != nil {
		return out, err
	}
	epoch := string(data[:epochLen])
	if !utf8Valid(epoch) {
		return out, errors.New("invalid source epoch encoding")
	}
	out = SourceEnvelope{
		Feed: canonicalFeedIDs[feedID], Profile: []Profile{Primary, Secondary}[profile],
		Kind:  []string{"config", "idr", "p", "discontinuity"}[kind],
		Clock: []SourceClock{ClockMonotonic, ClockBoottime}[clock], Epoch: epoch,
		Sequence: sequence, CapturedNS: captured,
		Config:  append([]byte(nil), data[int(epochLen):int(epochLen)+int(configLen)]...),
		Payload: append([]byte(nil), data[int(epochLen)+int(configLen):]...),
	}
	if err := out.validate(); err != nil {
		return SourceEnvelope{}, err
	}
	return out, nil
}

func (e SourceEnvelope) validate() error {
	if !validFeed(e.Feed) || !validProfile(e.Profile) || e.Epoch == "" || e.CapturedNS == 0 {
		return errors.New("invalid source envelope identity")
	}
	switch e.Kind {
	case "config":
		if len(e.Config) == 0 || len(e.Payload) != 0 {
			return errors.New("invalid codec config envelope")
		}
	case "idr", "p":
		if len(e.Config) == 0 || len(e.Config) > 64*1024 || len(e.Payload) == 0 || len(e.Payload) > 1024*1024 {
			return errors.New("invalid config or access unit size")
		}
	case "discontinuity":
		if len(e.Config)+len(e.Payload) != 0 {
			return errors.New("discontinuity must not contain media")
		}
	default:
		return fmt.Errorf("unsupported envelope kind %q", e.Kind)
	}
	return nil
}

func utf8Valid(s string) bool {
	return strings.ToValidUTF8(s, "") == s
}

// PublishEnvelope forwards only complete independently decodable AUs. It
// preserves the original timestamp unit as nanoseconds in AccessUnit.Timestamp.
func (b *Broker) PublishEnvelope(e SourceEnvelope) error {
	if err := e.validate(); err != nil {
		return err
	}
	if e.Kind == "config" || e.Kind == "discontinuity" {
		if e.Kind == "discontinuity" {
			return b.Discontinue(e.Feed, e.Profile, e.Epoch)
		}
		return nil
	}
	return b.Publish(AccessUnit{
		Feed: e.Feed, Profile: e.Profile, SourceEpoch: e.Epoch,
		ClockDomain: string(e.Clock), Sequence: e.Sequence,
		Timestamp: time.Duration(e.CapturedNS), Config: e.Config,
		Payload: e.Payload, Keyframe: e.Kind == "idr",
	})
}
