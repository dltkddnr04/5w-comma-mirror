package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	webrtcmirror "github.com/dltkddnr04/5w-comma-mirror/webrtc"
)

func cmipRecord(feed, kind, profile, clock byte, epoch string) []byte {
	config := annexB([]byte{0x67, 0x42, 0xe0, 0x1f}, []byte{0x68, 0xce})
	payload := annexB([]byte{0x65, 0x01})
	if kind == 2 {
		payload = annexB([]byte{0x41, 0x02})
	}
	epochBytes := []byte(epoch)
	header := make([]byte, 38)
	copy(header[:4], "CMIP")
	header[4] = 3
	header[5] = 1
	header[6] = feed
	header[7] = kind
	header[8] = profile
	header[9] = clock
	binary.BigEndian.PutUint64(header[12:20], 5)
	binary.BigEndian.PutUint64(header[20:28], uint64(time.Second))
	binary.BigEndian.PutUint32(header[28:32], uint32(len(config)))
	binary.BigEndian.PutUint32(header[32:36], uint32(len(payload)))
	binary.BigEndian.PutUint16(header[36:38], uint16(len(epochBytes)))
	return bytes.Join([][]byte{header, epochBytes, config, payload}, nil)
}

func annexB(nals ...[]byte) []byte {
	var data []byte
	for _, nal := range nals {
		data = append(data, 0, 0, 0, 1)
		data = append(data, nal...)
	}
	return data
}

func TestIntegrationReadinessAndDemandAreLoopbackOnlyAndDriverFiltered(t *testing.T) {
	broker := webrtcmirror.NewBroker()
	server := webrtcmirror.NewServer(broker)
	defer server.Close()
	// These five public subscriptions model two clients with divergent
	// primary feeds: one UI-primary and one Wide-primary. Narrow secondary is
	// shared, so the producer sees five unique feed/profile demands.
	ui, err := broker.Subscribe("ui", webrtcmirror.Primary)
	if err != nil {
		t.Fatal(err)
	}
	defer ui.Close()
	uiSecondary, err := broker.Subscribe("ui", webrtcmirror.Secondary)
	if err != nil {
		t.Fatal(err)
	}
	defer uiSecondary.Close()
	wide, err := broker.Subscribe("wide", webrtcmirror.Primary)
	if err != nil {
		t.Fatal(err)
	}
	defer wide.Close()
	wideSecondary, err := broker.Subscribe("wide", webrtcmirror.Secondary)
	if err != nil {
		t.Fatal(err)
	}
	defer wideSecondary.Close()
	narrowA, err := broker.Subscribe("narrow", webrtcmirror.Secondary)
	if err != nil {
		t.Fatal(err)
	}
	defer narrowA.Close()
	narrowB, err := broker.Subscribe("narrow", webrtcmirror.Secondary)
	if err != nil {
		t.Fatal(err)
	}
	defer narrowB.Close()
	grant, err := server.GrantDriver("test-driver")
	if err != nil {
		t.Fatal(err)
	}
	driver, err := broker.SubscribeDriver(webrtcmirror.Primary, grant)
	if err != nil {
		t.Fatal(err)
	}
	defer driver.Close()
	state := &readinessState{ready: true, httpAddress: "127.0.0.1:8767", publisherAddress: "127.0.0.1:8768"}
	h := integrationHandler(server, broker, state)

	request := httptest.NewRequest(http.MethodGet, "http://127.0.0.1/local/v1/readiness", nil)
	request.RemoteAddr = "127.0.0.1:5000"
	response := httptest.NewRecorder()
	h.ServeHTTP(response, request)
	if response.Code != http.StatusOK {
		t.Fatalf("readiness status = %d", response.Code)
	}
	var readiness readinessResponse
	if err := json.Unmarshal(response.Body.Bytes(), &readiness); err != nil {
		t.Fatal(err)
	}
	if !readiness.Ready || readiness.HTTPAddress != "127.0.0.1:8767" || readiness.PublisherAddress != "127.0.0.1:8768" || readiness.PublisherConnected {
		t.Fatalf("unexpected readiness: %+v", readiness)
	}
	noHTTPIngest := httptest.NewRequest(http.MethodPost, "http://127.0.0.1/dev/ingest/ui", bytes.NewReader([]byte{0, 0, 1, 0x65}))
	noHTTPIngest.RemoteAddr = "127.0.0.1:5000"
	noHTTPIngest.Header.Set("Content-Type", "video/h264")
	noHTTPIngest.Header.Set("X-Comma-Profile", "primary")
	noHTTPIngestResponse := httptest.NewRecorder()
	h.ServeHTTP(noHTTPIngestResponse, noHTTPIngest)
	if noHTTPIngestResponse.Code == http.StatusAccepted {
		t.Fatal("integration process exposed an HTTP media ingest route")
	}

	request = httptest.NewRequest(http.MethodGet, "http://127.0.0.1/local/v1/demand", nil)
	request.RemoteAddr = "127.0.0.1:5000"
	response = httptest.NewRecorder()
	h.ServeHTTP(response, request)
	if response.Code != http.StatusOK {
		t.Fatalf("demand status = %d", response.Code)
	}
	var demandResponse struct {
		Feeds            []webrtcmirror.SubscriberDemand `json:"feeds"`
		KeyframeRequests []webrtcmirror.KeyframeRequest  `json:"keyframe_requests"`
		ReceiverFeedback []webrtcmirror.ReceiverFeedback `json:"receiver_feedback"`
	}
	if err := json.Unmarshal(response.Body.Bytes(), &demandResponse); err != nil {
		t.Fatal(err)
	}
	if len(demandResponse.Feeds) != 6 {
		t.Fatalf("demand should contain three feeds × two profiles; got %d", len(demandResponse.Feeds))
	}
	if len(demandResponse.KeyframeRequests) != 0 {
		t.Fatalf("unexpected startup feedback: %#v", demandResponse.KeyframeRequests)
	}
	if len(demandResponse.ReceiverFeedback) != 6 {
		t.Fatalf("receiver feedback must be bounded to three public feeds × two profiles; got %d",
			len(demandResponse.ReceiverFeedback))
	}
	for _, feedback := range demandResponse.ReceiverFeedback {
		if feedback.Feed == "driver" || feedback.HasData || feedback.Reporters != 0 ||
			feedback.WorstLossPPM != nil || feedback.AgeMS != nil || feedback.Source != "dtls-srtp-rtcp-rr" {
			t.Fatalf("empty receiver feedback row is invalid or leaks data: %+v", feedback)
		}
		var subscribers int
		for _, demand := range demandResponse.Feeds {
			if demand.Feed == feedback.Feed && demand.Profile == feedback.Profile {
				subscribers = demand.Subscribers
				break
			}
		}
		if feedback.Subscribers != subscribers || feedback.Revision != 0 {
			t.Fatalf("no-data feedback mismatches current stream demand or revision: %+v", feedback)
		}
	}
	for _, forbidden := range []string{"device", "peer", "address", "token", "label", "192.0.2."} {
		if strings.Contains(strings.ToLower(response.Body.String()), forbidden) {
			t.Fatalf("demand response leaked forbidden receiver identity field %q", forbidden)
		}
	}
	for _, demand := range demandResponse.Feeds {
		if demand.Feed == "driver" {
			t.Fatal("Driver demand was exposed to local producer")
		}
		want := map[string]int{
			"ui/primary": 1, "ui/secondary": 1,
			"wide/primary": 1, "wide/secondary": 1,
			"narrow/primary": 0, "narrow/secondary": 2,
		}
		key := demand.Feed + "/" + string(demand.Profile)
		if demand.Subscribers != want[key] {
			t.Fatalf("demand %s subscribers = %d, want %d", key, demand.Subscribers, want[key])
		}
	}

	request = httptest.NewRequest(http.MethodGet, "http://127.0.0.1/local/v1/demand", nil)
	request.RemoteAddr = "192.0.2.4:5000"
	response = httptest.NewRecorder()
	h.ServeHTTP(response, request)
	if response.Code != http.StatusForbidden {
		t.Fatalf("remote demand status = %d", response.Code)
	}
}

func TestLoopbackAddressValidation(t *testing.T) {
	for _, address := range []string{"127.0.0.1:8767", "[::1]:8767"} {
		if !numericLoopbackAddress(address) {
			t.Fatalf("accepted loopback address rejected: %s", address)
		}
	}
	for _, address := range []string{"0.0.0.0:8767", "192.0.2.1:8767", "localhost:8767", ":8767"} {
		if numericLoopbackAddress(address) {
			t.Fatalf("non-numeric or non-loopback address accepted: %s", address)
		}
	}
}

func TestCMIPPublisherPreservesRecordsAndRejectsDriver(t *testing.T) {
	broker := webrtcmirror.NewBroker()
	state := &readinessState{}
	publisher := &cmipPublisher{broker: broker, state: state}
	serverSide, clientSide := net.Pipe()
	done := make(chan struct{})
	go func() {
		publisher.handleConnection(serverSide)
		close(done)
	}()
	if _, err := clientSide.Write(cmipRecord(0, 1, 0, 0, "ui-epoch")); err != nil {
		t.Fatal(err)
	}
	if _, err := clientSide.Write(cmipRecord(3, 1, 0, 0, "driver-epoch")); err != nil {
		t.Fatal(err)
	}
	_ = clientSide.Close()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("publisher did not close rejected CMIP connection")
	}
	snapshot := state.snapshot()
	if snapshot.PublisherConnected || snapshot.FramesPublished != 1 {
		t.Fatalf("unexpected publisher readiness after Driver rejection: %+v", snapshot)
	}
	if snapshot.LastError != "driver_feed_rejected" {
		t.Fatalf("Driver rejection not visible: %q", snapshot.LastError)
	}
}

func TestCMIPPublisherDropsInputWhenMediaIsDisabled(t *testing.T) {
	broker := webrtcmirror.NewBroker()
	server := webrtcmirror.NewServer(broker)
	defer server.Close()
	state := &readinessState{}
	admission := newMediaAdmission(server, state, true, "")
	if err := admission.SetEnabled(false); err != nil {
		t.Fatal(err)
	}
	publisher := &cmipPublisher{broker: broker, state: state, admission: admission}
	serverSide, clientSide := net.Pipe()
	done := make(chan struct{})
	go func() { publisher.handleConnection(serverSide); close(done) }()
	if _, err := clientSide.Write(cmipRecord(0, 1, 0, 0, "disabled-ui-epoch")); err != nil {
		t.Fatal(err)
	}
	_ = clientSide.Close()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("publisher did not drain disabled input")
	}
	if got := state.snapshot().FramesPublished; got != 0 {
		t.Fatalf("disabled media recorded %d frames", got)
	}
	for _, demand := range broker.DemandSnapshot() {
		if demand.Subscribers != 0 {
			t.Fatalf("disabled media created demand: %+v", demand)
		}
	}
}
