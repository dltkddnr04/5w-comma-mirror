package webrtcmirror

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os/exec"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/pion/rtp/codecs"
	"github.com/pion/webrtc/v4"
)

type decodedColor struct {
	name string
	rgb  [3]byte
}

func TestThreePublicFeedsRouteAndDecodeDistinctH264Pixels(t *testing.T) {
	ffmpeg, err := exec.LookPath("ffmpeg")
	if err != nil {
		t.Skip("ffmpeg is required for actual H.264 pixel decoding")
	}
	fixtures := map[string][]byte{}
	for _, color := range []string{"red", "green", "blue"} {
		fixtures[color], err = makeColorH264(ffmpeg, color)
		if err != nil {
			t.Fatalf("generate %s H.264 fixture: %v", color, err)
		}
	}

	broker := NewBroker()
	server := NewServer(broker)
	defer server.Close()
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	httpServer := httptest.NewUnstartedServer(server.Handler())
	httpServer.Listener = listener
	httpServer.Start()
	defer httpServer.Close()

	feeds := []requestFeed{{ID: "ui", Profile: Primary}, {ID: "wide", Profile: Secondary}, {ID: "narrow", Profile: Secondary}}
	client, err := webrtc.NewPeerConnection(webrtc.Configuration{})
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	tracksFound := make(chan *webrtc.TrackRemote, len(feeds))
	client.OnTrack(func(track *webrtc.TrackRemote, _ *webrtc.RTPReceiver) { tracksFound <- track })
	for range feeds {
		if _, err = client.AddTransceiverFromKind(webrtc.RTPCodecTypeVideo,
			webrtc.RTPTransceiverInit{Direction: webrtc.RTPTransceiverDirectionRecvonly}); err != nil {
			t.Fatal(err)
		}
	}
	offer, err := client.CreateOffer(nil)
	if err != nil {
		t.Fatal(err)
	}
	gathered := webrtc.GatheringCompletePromise(client)
	if err = client.SetLocalDescription(offer); err != nil {
		t.Fatal(err)
	}
	select {
	case <-gathered:
	case <-time.After(3 * time.Second):
		t.Fatal("ICE gather timeout")
	}
	if _, err = offeredH264ProfileLevels(client.LocalDescription().SDP, feeds); err != nil {
		t.Fatalf("offer H.264 profile/m-line contract rejected: %v", err)
	}
	body, err := json.Marshal(offerRequest{Offer: *client.LocalDescription(), Feeds: feeds})
	if err != nil {
		t.Fatal(err)
	}
	response, err := http.Post(httpServer.URL+"/v1/offer", "application/json", bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		t.Fatalf("offer status %s", response.Status)
	}
	var answer answerResponse
	if err = json.NewDecoder(response.Body).Decode(&answer); err != nil {
		t.Fatal(err)
	}
	if err = client.SetRemoteDescription(answer.Answer); err != nil {
		t.Fatal(err)
	}
	waitPeerConnected(t, client)
	colors := map[string]decodedColor{"ui": {name: "red", rgb: [3]byte{253, 0, 0}},
		"wide": {name: "green", rgb: [3]byte{0, 127, 0}}, "narrow": {name: "blue", rgb: [3]byte{0, 0, 254}}}
	for _, feed := range feeds {
		publishH264Frame(t, broker, feed.ID, fixtures[colors[feed.ID].name], 1)
	}

	tracks := map[string]*webrtc.TrackRemote{}
	for range feeds {
		select {
		case track := <-tracksFound:
			tracks[track.ID()] = track
		case <-time.After(5 * time.Second):
			t.Fatal("timed out waiting for three video tracks")
		}
	}
	for _, feed := range feeds {
		track := tracks[feed.ID]
		if track == nil || !strings.EqualFold(track.Codec().MimeType, webrtc.MimeTypeH264) {
			t.Fatalf("feed %s has no H.264 track", feed.ID)
		}
	}

	// Decode one access unit from every remote track, then step primary focus
	// through the same canonical track map and assert each selected pixel color.
	for _, feed := range feeds {
		got := receiveAndDecode(t, ffmpeg, tracks[feed.ID])
		want := colors[feed.ID]
		if !closeRGB(got, want.rgb, 40) {
			t.Fatalf("%s decoded RGB=%v, want %s near %v", feed.ID, got, want.name, want.rgb)
		}
	}
	for index, selected := range []string{"ui", "wide", "narrow", "ui"} {
		publishH264Frame(t, broker, selected, fixtures[colors[selected].name], uint64(index+2))
		got := receiveAndDecode(t, ffmpeg, tracks[selected])
		if !closeRGB(got, colors[selected].rgb, 40) {
			t.Fatalf("focus %s decoded the wrong feed RGB=%v", selected, got)
		}
	}

	// An unavailable feed has no RTP and cannot be mislabeled as a selected
	// canonical feed. The receiver reports freshness by track arrival deadline.
	if _, err := receiveAndDecodeBounded(ffmpeg, tracks["wide"], 250*time.Millisecond); err == nil {
		t.Fatal("stopped Wide stream unexpectedly produced a fresh frame")
	}
	if _, requested := tracks["driver"]; requested {
		t.Fatal("Driver track was not requested or authorized")
	}
	// Publish each framed capture through CMIP and read its RTP marker before
	// submitting another frame. This catches a one-frame timing dependency.
	var captureToRTP []time.Duration
	sequences := make(map[string]uint64)
	var timedFrames []struct {
		feed string
		rtpFrame
	}
	capture := func(feed, epoch string, stamp time.Duration) uint32 {
		t.Helper()
		unit := colorAccessUnit(t, feed, fixtures[colors[feed].name], 1)
		var feedID, profile byte
		if feed == "wide" {
			feedID, profile = 1, 1
		}
		sequences[feed]++
		capturedAt := time.Now() // synthetic encoded capture made available to CMIP now
		record := encodeFixtureEnvelope(1, feedID, profile, 0, epoch, unit.Config, unit.Payload, uint64(stamp))
		binary.BigEndian.PutUint64(record[12:20], sequences[feed])
		envelope, err := ReadSourceEnvelope(bytes.NewReader(record))
		if err != nil {
			t.Fatal(err)
		}
		if err := broker.PublishEnvelope(envelope); err != nil {
			t.Fatal(err)
		}
		frame, err := readRTPFrame(tracks[feed], time.Second)
		received := time.Now()
		if err != nil {
			t.Fatalf("%s %s: %v", feed, epoch, err)
		}
		captureToRTP = append(captureToRTP, received.Sub(capturedAt))
		timedFrames = append(timedFrames, struct {
			feed string
			rtpFrame
		}{feed, frame})
		return frame.timestamp
	}
	ui0 := capture("ui", "ui-clock-a", time.Second)
	wide0 := capture("wide", "wide-clock-a", 10*time.Second)
	ui1 := capture("ui", "ui-clock-a", time.Second+37*time.Millisecond)
	wide1 := capture("wide", "wide-clock-a", 10*time.Second+117*time.Millisecond)
	ui2 := capture("ui", "ui-clock-a", time.Second+128*time.Millisecond)
	ui3 := capture("ui", "ui-clock-b", 4*time.Millisecond)
	ui4 := capture("ui", "ui-clock-b", 72*time.Millisecond)
	wide2 := capture("wide", "wide-clock-a", 10*time.Second+209*time.Millisecond)
	for _, check := range []struct{ actual, expected uint32 }{
		{ui1 - ui0, 3330}, {ui2 - ui1, 8190}, {ui3 - ui2, 4500}, {ui4 - ui3, 6120},
		{wide1 - wide0, 10530}, {wide2 - wide1, 8280},
	} {
		if check.actual != check.expected {
			t.Fatalf("received RTP timestamp delta %d, expected %d", check.actual, check.expected)
		}
	}
	for _, frame := range timedFrames {
		got, err := decodeAnnexB(ffmpeg, frame.annexB)
		if err != nil || !closeRGB(got, colors[frame.feed].rgb, 40) {
			t.Fatalf("%s timestamped frame RGB=%v: %v", frame.feed, got, err)
		}
	}
	sort.Slice(captureToRTP, func(i, j int) bool { return captureToRTP[i] < captureToRTP[j] })
	fmt.Printf("CAPTURE_CLOCK_RTP_PASS samples=%d encoded_capture_to_rtp_min=%s median=%s max=%s\n",
		len(captureToRTP), captureToRTP[0], (captureToRTP[3]+captureToRTP[4])/2, captureToRTP[len(captureToRTP)-1])
	fmt.Println("THREE_FEED_H264_DECODE_PASS ui=red wide=green narrow=blue switch=verified driver=denied")
}

func makeColorH264(ffmpeg, color string) ([]byte, error) {
	command := exec.Command(ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
		fmt.Sprintf("color=c=%s:s=64x48:r=1", color), "-frames:v", "1", "-pix_fmt", "yuv420p",
		"-c:v", "libx264", "-profile:v", "baseline", "-level:v", "3.1", "-preset", "ultrafast",
		"-tune", "zerolatency", "-x264-params", "aud=1:repeat-headers=1", "-f", "h264", "pipe:1")
	return command.Output()
}

func publishH264Frame(t *testing.T, broker *Broker, feed string, stream []byte, sequence uint64) {
	t.Helper()
	if err := broker.Publish(colorAccessUnit(t, feed, stream, sequence)); err != nil {
		t.Fatalf("publish %s access unit: %v", feed, err)
	}
}

func colorAccessUnit(t *testing.T, feed string, stream []byte, sequence uint64) AccessUnit {
	t.Helper()
	nals, err := parseAnnexB(stream)
	if err != nil {
		t.Fatal(err)
	}
	var config, payload []byte
	for _, nal := range nals {
		typ := nal[0] & 0x1f
		switch typ {
		case 7, 8:
			config = append(config, 0, 0, 0, 1)
			config = append(config, nal...)
		case 1, 5:
			payload = append(payload, 0, 0, 0, 1)
			payload = append(payload, nal...)
		}
	}
	return AccessUnit{Feed: feed, Profile: profileFor(feed), Sequence: sequence,
		Timestamp: time.Duration(sequence) * time.Second, Config: config, Payload: payload, Keyframe: true}
}

func profileFor(feed string) Profile {
	if feed == "ui" {
		return Primary
	}
	return Secondary
}

func receiveAndDecode(t *testing.T, ffmpeg string, track *webrtc.TrackRemote) [3]byte {
	t.Helper()
	pixels, err := receiveAndDecodeBounded(ffmpeg, track, 3*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	return pixels
}

func receiveAndDecodeBounded(ffmpeg string, track *webrtc.TrackRemote, timeout time.Duration) ([3]byte, error) {
	frame, err := readRTPFrame(track, timeout)
	if err != nil {
		return [3]byte{}, err
	}
	return decodeAnnexB(ffmpeg, frame.annexB)
}

type rtpFrame struct {
	annexB    []byte
	timestamp uint32
}

func readRTPFrame(track *webrtc.TrackRemote, timeout time.Duration) (rtpFrame, error) {
	var frame rtpFrame
	if err := track.SetReadDeadline(time.Now().Add(timeout)); err != nil {
		return frame, err
	}
	depacketizer := &codecs.H264Packet{}
	first := true
	for {
		packet, _, err := track.ReadRTP()
		if err != nil {
			return frame, err
		}
		if first {
			frame.timestamp = packet.Timestamp
			first = false
		} else if frame.timestamp != packet.Timestamp {
			return frame, fmt.Errorf("RTP timestamp changed within an access unit")
		}
		nal, err := depacketizer.Unmarshal(packet.Payload)
		if err != nil {
			return frame, err
		}
		if len(nal) > 0 {
			frame.annexB = append(frame.annexB, 0, 0, 0, 1)
			frame.annexB = append(frame.annexB, nal...)
		}
		if packet.Marker {
			return frame, nil
		}
	}
}

func decodeAnnexB(ffmpeg string, annexB []byte) ([3]byte, error) {
	var rgb [3]byte
	decoder := exec.Command(ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "h264", "-i", "pipe:0",
		"-frames:v", "1", "-vf", "crop=iw/2:ih/2:iw/4:ih/4", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1")
	decoder.Stdin = bytes.NewReader(annexB)
	decoded, err := decoder.Output()
	if err != nil {
		return rgb, fmt.Errorf("decode RTP access unit: %w", err)
	}
	if len(decoded) < 3 {
		return rgb, fmt.Errorf("decoder returned only %d bytes", len(decoded))
	}
	for i := range rgb {
		rgb[i] = decoded[i]
	}
	return rgb, nil
}

func closeRGB(got, want [3]byte, tolerance byte) bool {
	for i := range got {
		delta := int(got[i]) - int(want[i])
		if delta < 0 {
			delta = -delta
		}
		if delta > int(tolerance) {
			return false
		}
	}
	return true
}

func waitPeerConnected(t *testing.T, peer *webrtc.PeerConnection) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for peer.ConnectionState() != webrtc.PeerConnectionStateConnected && time.Now().Before(deadline) {
		time.Sleep(20 * time.Millisecond)
	}
	if peer.ConnectionState() != webrtc.PeerConnectionStateConnected {
		t.Fatalf("peer state %s", peer.ConnectionState())
	}
}
