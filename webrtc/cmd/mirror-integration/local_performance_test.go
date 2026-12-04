package main

import (
	"bufio"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	webrtcmirror "github.com/dltkddnr04/5w-comma-mirror/webrtc"
)

func TestLocalPerformanceIsPrivateBoundedAndMetadataOnly(t *testing.T) {
	if off, err := openLocalPerformance(""); err != nil || off != nil {
		t.Fatal("default must not create a trace")
	}
	path := filepath.Join(t.TempDir(), "private")
	if err := os.Mkdir(path, 0700); err != nil {
		t.Fatal(err)
	}
	log := filepath.Join(path, "bridge.jsonl")
	trace, err := openLocalPerformance(log)
	if err != nil {
		t.Fatal(err)
	}
	e := webrtcmirror.SourceEnvelope{Feed: "wide", Profile: webrtcmirror.Secondary, Kind: "idr",
		Clock: webrtcmirror.ClockBoottime, Epoch: "abcdef0123454abc8def0123456789ab",
		CapturedNS: 100, Payload: []byte("must-not-be-logged")}
	bad := e
	bad.Epoch = "must-not-be-logged"
	trace.observe(bad)
	bad = e
	bad.Feed = "driver"
	trace.observe(bad)
	trace.mu.Lock()
	trace.observe(e) // Contention rejects an event without blocking media.
	trace.mu.Unlock()
	for index := 0; index <= localFrameLimit; index++ {
		e.Sequence = uint64(index)
		trace.observe(e)
	}
	if err := trace.flush(); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(log)
	if err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(log)
	if err != nil || info.Mode().Perm() != 0600 || info.Size() >= 2*1024*1024 ||
		strings.Contains(string(data), "must-not-be-logged") || strings.Contains(string(data), "driver") {
		t.Fatal("trace exposed content or exceeded its private bounds")
	}
	scanner := bufio.NewScanner(strings.NewReader(string(data)))
	scanner.Scan()
	var header struct {
		EventCount int `json:"event_count"`
		Dropped    int `json:"dropped"`
	}
	if err := json.Unmarshal(scanner.Bytes(), &header); err != nil || header.EventCount != localFrameLimit || header.Dropped != 4 {
		t.Fatalf("invalid count or drop accounting: %+v %v", header, err)
	}
	scanner.Scan()
	var row localFrameEvent
	if err := json.Unmarshal(scanner.Bytes(), &row); err != nil || row.Feed != e.Feed ||
		row.Profile != e.Profile || row.Epoch != e.Epoch || row.Sequence != 0 || row.CapturedNS != e.CapturedNS ||
		row.ObservedClock != "bridge.process_elapsed_ns" {
		t.Fatalf("unexpected recorded metadata: %+v %v", row, err)
	}
	if _, err := openLocalPerformance(log); err == nil {
		t.Fatal("recorder overwrote a prior trace")
	}
}
