package main

import (
	"context"
	"encoding/binary"
	"net"
	"testing"
	"time"

	webrtcmirror "github.com/dltkddnr04/5w-comma-mirror/webrtc"
)

func cmipRecordWithSequence(feed, kind, profile, clock byte, epoch string, sequence uint64) []byte {
	record := cmipRecord(feed, kind, profile, clock, epoch)
	binary.BigEndian.PutUint64(record[12:20], sequence)
	return record
}

func waitCMIPFrames(t *testing.T, state *readinessState, want uint64) {
	t.Helper()
	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		if got := state.snapshot().FramesPublished; got >= want {
			return
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatalf("timed out waiting for %d CMIP frames; readiness=%+v", want, state.snapshot())
}

func waitCMIPClosed(t *testing.T, conn net.Conn) {
	t.Helper()
	if err := conn.SetReadDeadline(time.Now().Add(time.Second)); err != nil {
		t.Fatal(err)
	}
	var one [1]byte
	_, err := conn.Read(one[:])
	if err == nil {
		t.Fatal("rejected CMIP stream remained open")
	}
	if netErr, ok := err.(net.Error); ok && netErr.Timeout() {
		t.Fatal("rejected CMIP stream was not closed before deadline")
	}
}

func TestCMIPProducerConnectionCountIsBounded(t *testing.T) {
	publisher := &cmipPublisher{}
	var held []net.Conn
	var peers []net.Conn
	for i := 0; i < maxCMIPConnections; i++ {
		server, peer := net.Pipe()
		if !publisher.reserveConnection(server) {
			t.Fatalf("connection %d was rejected below fixed socket cap", i+1)
		}
		held, peers = append(held, server), append(peers, peer)
	}
	extra, extraPeer := net.Pipe()
	if publisher.reserveConnection(extra) {
		publisher.releaseConnection(extra)
		_ = extraPeer.Close()
		t.Fatal("publisher accepted more than the fixed connection cap")
	}
	_ = extra.Close()
	_ = extraPeer.Close()
	publisher.mu.Lock()
	got := len(publisher.connections)
	publisher.mu.Unlock()
	if got != maxCMIPConnections {
		t.Fatalf("reserved connections=%d want=%d", got, maxCMIPConnections)
	}
	for _, conn := range held {
		publisher.releaseConnection(conn)
	}
	for _, peer := range peers {
		_ = peer.Close()
	}
	publisher.closeAll()
}

func TestCMIPPerFeedConnectionsIsolateStalledStream(t *testing.T) {
	broker := webrtcmirror.NewBroker()
	state := &readinessState{}
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	publisher := &cmipPublisher{broker: broker, state: state}
	serveDone := make(chan error, 1)
	go func() { serveDone <- publisher.serve(ctx, listener) }()
	var clients []net.Conn
	t.Cleanup(func() {
		for _, conn := range clients {
			_ = conn.Close()
		}
		cancel()
		select {
		case err := <-serveDone:
			if err != nil {
				t.Errorf("publisher serve returned: %v", err)
			}
		case <-time.After(time.Second):
			t.Error("publisher listener did not stop within one second")
		}
		broker.Close()
	})

	connect := func() net.Conn {
		t.Helper()
		conn, err := net.DialTimeout("tcp4", listener.Addr().String(), time.Second)
		if err != nil {
			t.Fatalf("connect CMIP stream: %v", err)
		}
		clients = append(clients, conn)
		return conn
	}
	ui := connect()
	if _, err := ui.Write(cmipRecord(0, 1, 0, 0, "ui-stall")); err != nil {
		t.Fatal(err)
	}
	waitCMIPFrames(t, state, 1)

	// Leave the next UI record incomplete after its fixed header. The UI
	// handler must wait for the rest of that bounded record while sibling feed
	// sockets continue to be accepted and drained independently.
	partial := cmipRecord(0, 2, 0, 0, "ui-stall")
	if _, err := ui.Write(partial[:len(partial)-2]); err != nil {
		t.Fatal(err)
	}

	uiSecondary, wide, narrow := connect(), connect(), connect()
	if _, err := uiSecondary.Write(cmipRecord(0, 1, 1, 0, "ui-secondary")); err != nil {
		t.Fatal(err)
	}
	if _, err := wide.Write(cmipRecord(1, 1, 0, 0, "wide-live")); err != nil {
		t.Fatal(err)
	}
	if _, err := narrow.Write(cmipRecord(2, 1, 1, 0, "narrow-live")); err != nil {
		t.Fatal(err)
	}
	waitCMIPFrames(t, state, 4)
	if snap := state.snapshot(); !snap.PublisherConnected || snap.LastError != "" {
		t.Fatalf("one blocked stream affected healthy sibling streams: %+v", snap)
	}
}

func TestCMIPConnectionsRejectDuplicateMismatchedAndNonPublicClaims(t *testing.T) {
	testCases := []struct {
		name         string
		initial      []byte
		sibling      []byte
		rejected     []byte
		initialCount uint64
		priorCount   uint64
		sameConn     bool
	}{
		{name: "duplicate feed-profile claim", initial: cmipRecord(0, 1, 0, 0, "ui"),
			sibling: cmipRecord(1, 1, 0, 0, "wide"), rejected: cmipRecord(0, 1, 0, 0, "duplicate"), initialCount: 1, priorCount: 2},
		{name: "connection changes identity", initial: cmipRecord(0, 1, 0, 0, "ui"),
			rejected: cmipRecord(1, 1, 0, 0, "wide"), initialCount: 1, priorCount: 1, sameConn: true},
		{name: "driver feed", rejected: cmipRecord(3, 1, 0, 0, "driver"), priorCount: 0},
		{name: "unknown feed", rejected: cmipRecord(255, 1, 0, 0, "unknown"), priorCount: 0},
		{name: "invalid profile", rejected: cmipRecord(0, 1, 2, 0, "bad-profile"), priorCount: 0},
	}
	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			broker := webrtcmirror.NewBroker()
			state := &readinessState{}
			listener, err := net.Listen("tcp4", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithCancel(context.Background())
			publisher := &cmipPublisher{broker: broker, state: state}
			serveDone := make(chan error, 1)
			go func() { serveDone <- publisher.serve(ctx, listener) }()
			var clients []net.Conn
			t.Cleanup(func() {
				for _, conn := range clients {
					_ = conn.Close()
				}
				cancel()
				select {
				case err := <-serveDone:
					if err != nil {
						t.Errorf("publisher serve returned: %v", err)
					}
				case <-time.After(time.Second):
					t.Error("publisher listener did not stop within one second")
				}
				broker.Close()
			})
			dial := func() net.Conn {
				t.Helper()
				conn, err := net.DialTimeout("tcp4", listener.Addr().String(), time.Second)
				if err != nil {
					t.Fatalf("connect CMIP stream: %v", err)
				}
				clients = append(clients, conn)
				return conn
			}
			var first net.Conn
			var siblingConn net.Conn
			if len(tc.initial) != 0 {
				first = dial()
				if _, err := first.Write(tc.initial); err != nil {
					t.Fatal(err)
				}
				waitCMIPFrames(t, state, tc.initialCount)
			}
			if len(tc.sibling) != 0 {
				siblingConn = dial()
				if _, err := siblingConn.Write(tc.sibling); err != nil {
					t.Fatal(err)
				}
				waitCMIPFrames(t, state, tc.priorCount)
			}
			var rejected net.Conn
			if tc.sameConn {
				if first == nil {
					t.Fatal("same-connection mismatch case has no claimed stream")
				}
				rejected = first
			} else {
				rejected = dial()
			}
			if _, err := rejected.Write(tc.rejected); err != nil {
				t.Fatal(err)
			}
			waitCMIPClosed(t, rejected)
			if got := state.snapshot().FramesPublished; got != tc.priorCount {
				t.Fatalf("rejected identity published a frame: got=%d want=%d", got, tc.priorCount)
			}
			if siblingConn != nil {
				if _, err := siblingConn.Write(cmipRecordWithSequence(1, 2, 0, 0, "wide", 6)); err != nil {
					t.Fatalf("duplicate claim disrupted unrelated Wide stream: %v", err)
				}
				waitCMIPFrames(t, state, tc.priorCount+1)
			}
		})
	}
}
