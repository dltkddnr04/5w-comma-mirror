package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"sync"
	"sync/atomic"
	"time"

	webrtcmirror "github.com/dltkddnr04/5w-comma-mirror/webrtc"
)

const localFrameLimit = 4096

// The local producer generates UUIDv4 epochs. Do not export an arbitrary
// caller-supplied CMIP epoch as diagnostic text.
var localFrameEpoch = regexp.MustCompile(`^[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}$`)

type localFrameEvent struct {
	Stage         string                   `json:"stage"`
	Feed          string                   `json:"feed"`
	Profile       webrtcmirror.Profile     `json:"profile"`
	Epoch         string                   `json:"epoch"`
	Sequence      uint64                   `json:"sequence"`
	CapturedNS    uint64                   `json:"captured_ns"`
	SourceClock   webrtcmirror.SourceClock `json:"source_clock"`
	ObservedNS    int64                    `json:"observed_ns"`
	ObservedClock string                   `json:"observed_clock"`
}

type localPerformance struct {
	mu      sync.Mutex
	closed  atomic.Bool
	dropped atomic.Uint64
	origin  time.Time
	events  []localFrameEvent
	file    *os.File
}

func openLocalPerformance(path string) (*localPerformance, error) {
	if path == "" {
		return nil, nil
	}
	parent, err := os.Lstat(filepath.Dir(path))
	if err != nil || !parent.IsDir() || parent.Mode().Perm() != 0700 {
		return nil, errors.New("local performance output requires a private directory")
	}
	file, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return nil, errors.New("cannot reserve the local performance log")
	}
	return &localPerformance{file: file, origin: time.Now(), events: make([]localFrameEvent, 0, localFrameLimit)}, nil
}

func (p *localPerformance) observe(e webrtcmirror.SourceEnvelope) {
	if p == nil || p.closed.Load() || (e.Kind != "idr" && e.Kind != "p") {
		return
	}
	if (e.Feed != "ui" && e.Feed != "wide" && e.Feed != "narrow") ||
		(e.Profile != webrtcmirror.Primary && e.Profile != webrtcmirror.Secondary) ||
		(e.Clock != webrtcmirror.ClockMonotonic && e.Clock != webrtcmirror.ClockBoottime) ||
		!localFrameEpoch.MatchString(e.Epoch) || e.Sequence > math.MaxInt64 ||
		e.CapturedNS == 0 || e.CapturedNS > math.MaxInt64 {
		p.dropped.Add(1)
		return
	}
	observed := time.Since(p.origin).Nanoseconds()
	if !p.mu.TryLock() {
		p.dropped.Add(1)
		return
	}
	defer p.mu.Unlock()
	if p.closed.Load() {
		return
	}
	if len(p.events) == localFrameLimit {
		p.dropped.Add(1)
		return
	}
	p.events = append(p.events, localFrameEvent{
		Stage: "bridge_cmip_received", Feed: e.Feed, Profile: e.Profile, Epoch: e.Epoch,
		Sequence: e.Sequence, CapturedNS: e.CapturedNS, SourceClock: e.Clock,
		ObservedNS: observed, ObservedClock: "bridge.process_elapsed_ns",
	})
}

func (p *localPerformance) flush() (err error) {
	if p == nil || p.closed.Swap(true) {
		return nil
	}
	defer func() { err = errors.Join(err, p.file.Close()) }()
	p.mu.Lock()
	events := p.events
	p.events = nil
	p.mu.Unlock()
	writer := bufio.NewWriter(p.file)
	encoder := json.NewEncoder(writer)
	if err := encoder.Encode(map[string]any{
		"kind": "local-frame-trace", "schema": 1, "participant": "cmip-bridge",
		"event_count": len(events), "dropped": p.dropped.Load(),
	}); err != nil {
		return err
	}
	for _, event := range events {
		if err := encoder.Encode(event); err != nil {
			return err
		}
	}
	return writer.Flush()
}
