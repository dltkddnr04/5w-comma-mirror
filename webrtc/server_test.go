package webrtcmirror

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/pion/rtcp"
	"github.com/pion/webrtc/v4"
	"github.com/pion/webrtc/v4/pkg/media"
)

func testIDR() AccessUnit {
	return AccessUnit{Feed: "ui", Profile: Primary, Sequence: 1, Timestamp: time.Second, Config: annexB([]byte{0x67, 0x42, 0xe0, 0x1f, 0xe5, 0x88, 0x68}, []byte{0x68, 0xce, 0x06, 0xe2}), Payload: annexB([]byte{0x65, 0x88, 0x84}), Keyframe: true}
}

func testIDRAtLevel(feed string, profile Profile, level byte) AccessUnit {
	unit := testIDR()
	unit.Feed, unit.Profile = feed, profile
	unit.Config = annexB([]byte{0x67, 0x42, 0xe0, level, 0xe5, 0x88, 0x68}, []byte{0x68, 0xce, 0x06, 0xe2})
	return unit
}

func newH264OfferPeer(t *testing.T, levels ...[3]byte) *webrtc.PeerConnection {
	t.Helper()
	engine := &webrtc.MediaEngine{}
	for index, level := range levels {
		if err := engine.RegisterCodec(webrtc.RTPCodecParameters{
			RTPCodecCapability: webrtc.RTPCodecCapability{
				MimeType: webrtc.MimeTypeH264, ClockRate: 90000,
				SDPFmtpLine: negotiatedH264SDPFmtpLine(level),
			},
			// Deliberately differ from the server's 102/103 mapping. A track
			// must emit the payload number in its own generated answer m-line.
			PayloadType: webrtc.PayloadType(116 + index),
		}, webrtc.RTPCodecTypeVideo); err != nil {
			t.Fatal(err)
		}
	}
	pc, err := webrtc.NewAPI(webrtc.WithMediaEngine(engine)).NewPeerConnection(webrtc.Configuration{})
	if err != nil {
		t.Fatal(err)
	}
	return pc
}

func TestScopeTighteningSelectsOnlyTargetDeviceSessionsUsingDeniedFeeds(t *testing.T) {
	blocked := map[string]struct{}{"wide": {}, "narrow": {}}
	road := &peerSession{deviceID: "viewer-a", feeds: map[string]*peerFeed{
		"ui": {request: requestFeed{ID: "ui"}}, "wide": {request: requestFeed{ID: "wide"}},
	}}
	uiOnly := &peerSession{deviceID: "viewer-a", feeds: map[string]*peerFeed{
		"ui": {request: requestFeed{ID: "ui"}},
	}}
	otherDevice := &peerSession{deviceID: "viewer-b", feeds: map[string]*peerFeed{
		"wide": {request: requestFeed{ID: "wide"}},
	}}
	if !sessionHasDeniedFeed(road, "viewer-a", blocked) {
		t.Fatal("target road-viewer session was not selected for close")
	}
	if sessionHasDeniedFeed(uiOnly, "viewer-a", blocked) {
		t.Fatal("unaffected UI-only session should stay open")
	}
	if sessionHasDeniedFeed(otherDevice, "viewer-a", blocked) {
		t.Fatal("scope update selected a different registered viewer")
	}
}

func testDriverIDR(grant DriverGrant) AccessUnit {
	unit := testIDR()
	unit.Feed = "driver"
	unit.DriverGrant = grant
	return unit
}

func annexB(nals ...[]byte) []byte {
	var out []byte
	for _, nal := range nals {
		out = append(out, 0, 0, 0, 1)
		out = append(out, nal...)
	}
	return out
}

type videoAnswerSection struct {
	msid      string
	direction string
	port      int
}

func videoAnswerSectionsByMID(sdp string) map[string]videoAnswerSection {
	result := make(map[string]videoAnswerSection)
	var kind, mid, msid, direction string
	var port int
	flush := func() {
		if kind == "video" && mid != "" {
			result[mid] = videoAnswerSection{msid: msid, direction: direction, port: port}
		}
	}
	for _, line := range strings.Split(sdp, "\n") {
		line = strings.TrimSuffix(line, "\r")
		if strings.HasPrefix(line, "m=") {
			flush()
			fields := strings.Fields(strings.TrimPrefix(line, "m="))
			kind, mid, msid, direction, port = "", "", "", "", 0
			if len(fields) > 1 {
				kind = fields[0]
				port, _ = strconv.Atoi(strings.SplitN(fields[1], "/", 2)[0])
			}
			continue
		}
		if strings.HasPrefix(line, "a=mid:") {
			mid = strings.TrimPrefix(line, "a=mid:")
		} else if strings.HasPrefix(line, "a=msid:") {
			msid = strings.TrimPrefix(line, "a=msid:")
		} else if strings.HasPrefix(line, "a=") {
			switch strings.TrimPrefix(line, "a=") {
			case "sendrecv", "sendonly", "recvonly", "inactive":
				direction = strings.TrimPrefix(line, "a=")
			}
		}
	}
	flush()
	return result
}

func readRTPAccessUnit(track *webrtc.TrackRemote, timeout time.Duration) ([][]byte, error) {
	if err := track.SetReadDeadline(time.Now().Add(timeout)); err != nil {
		return nil, err
	}
	var payloads [][]byte
	for {
		packet, _, err := track.ReadRTP()
		if err != nil {
			return nil, err
		}
		payloads = append(payloads, append([]byte(nil), packet.Payload...))
		if packet.Marker {
			return payloads, nil
		}
	}
}

func hasRTPPayload(payloads [][]byte, expected []byte) bool {
	for _, payload := range payloads {
		if bytes.Equal(payload, expected) {
			return true
		}
	}
	return false
}

func TestH264FramingAndAccessUnitValidation(t *testing.T) {
	unit := testIDR()
	if err := NewBroker().Publish(unit); err != nil {
		t.Fatal(err)
	}
	length := func(nals ...[]byte) []byte {
		var out []byte
		for _, n := range nals {
			var p [4]byte
			binary.BigEndian.PutUint32(p[:], uint32(len(n)))
			out = append(out, p[:]...)
			out = append(out, n...)
		}
		return out
	}
	if nals, err := parseNALs(length([]byte{0x67, 1}, []byte{0x68, 1})); err != nil || !containsType(nals, 7) || !containsType(nals, 8) {
		t.Fatalf("length prefixed parse: %v", err)
	}
	unit.Payload = annexB([]byte{0x41, 0x01})
	if err := NewBroker().Publish(unit); err == nil {
		t.Fatal("accepted keyframe flag without IDR")
	}
	unit = testIDR()
	unit.Config = annexB([]byte{0x67, 1})
	if err := NewBroker().Publish(unit); err == nil {
		t.Fatal("accepted SPS without PPS")
	}
}

func TestBrokerRejectsEncoderProfileThatWasNotNegotiated(t *testing.T) {
	broker := NewBroker()
	unit := testIDR()
	if err := broker.Publish(unit); err != nil {
		t.Fatalf("accepted baseline fixture rejected: %v", err)
	}
	unit.Config = annexB([]byte{0x67, 0x64, 0x00, 0x1f, 0x01}, []byte{0x68, 0xce}) // High
	if err := broker.Publish(unit); err == nil || !strings.Contains(err.Error(), "supported Constrained Baseline levels") {
		t.Fatalf("unnegotiated High profile accepted: %v", err)
	}
	unit.Config = annexB([]byte{0x67, 0x42, 0xc0, 0x1f}, []byte{0x68, 0xce}) // RFC-equivalent constrained baseline
	if err := broker.Publish(unit); err != nil {
		t.Fatalf("compatible constrained-baseline SPS rejected: %v", err)
	}
	unit = testIDRAtLevel("wide", Primary, 0x20)
	if err := broker.Publish(unit); err != nil {
		t.Fatalf("constrained-baseline level-3.2 SPS rejected: %v", err)
	}
	unit.Config = annexB([]byte{0x67, 0x42, 0xa0, 0x1f}, []byte{0x68, 0xce}) // incompatible constraints
	if err := broker.Publish(unit); err == nil {
		t.Fatal("SPS outside the negotiated Constrained Baseline sub-profile accepted")
	}
	unit.Config = annexB([]byte{0x67, 0x42, 0xe0}, []byte{0x68, 0xce}) // truncated SPS
	if err := broker.Publish(unit); err == nil {
		t.Fatal("truncated SPS accepted")
	}
}

func TestFeedModeRequiresItsExactH264LevelInTheBoundAnswer(t *testing.T) {
	answer := "v=0\r\n" +
		"o=- 1 1 IN IP4 127.0.0.1\r\n" + "s=-\r\n" + "t=0 0\r\n" +
		"m=video 9 UDP/TLS/RTP/SAVPF 102\r\n" + "c=IN IP4 0.0.0.0\r\n" +
		"a=mid:0\r\n" + "a=sendonly\r\n" + "a=msid:comma-mirror ui\r\n" +
		"a=rtpmap:102 H264/90000\r\n" +
		"a=fmtp:102 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f\r\n" +
		"m=video 9 UDP/TLS/RTP/SAVPF 103\r\n" + "c=IN IP4 0.0.0.0\r\n" +
		"a=mid:1\r\n" + "a=sendonly\r\n" + "a=msid:comma-mirror wide\r\n" +
		"a=rtpmap:103 H264/90000\r\n" +
		"a=fmtp:103 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e020\r\n"
	feeds := []requestFeed{{ID: "ui", Profile: Primary}, {ID: "wide", Profile: Primary}}
	if err := validateH264AnswerForFeeds(answer, feeds, [][3]byte{negotiatedH264ProfileLevelID, h264ConstrainedBaselineLevel32}); err != nil {
		t.Fatalf("matching per-feed profile-level answer rejected: %v", err)
	}
	wrongRoadLevel := strings.Replace(answer, "profile-level-id=42e020", "profile-level-id=42e01f", 1)
	if err := validateH264AnswerForFeeds(wrongRoadLevel, feeds, [][3]byte{negotiatedH264ProfileLevelID, h264ConstrainedBaselineLevel32}); err == nil {
		t.Fatal("Level 3.1 answer accepted for 1344x760@20 road primary")
	}
	wrongFeed := strings.Replace(answer, "a=msid:comma-mirror wide", "a=msid:comma-mirror narrow", 1)
	if err := validateH264AnswerForFeeds(wrongFeed, feeds, [][3]byte{negotiatedH264ProfileLevelID, h264ConstrainedBaselineLevel32}); err == nil {
		t.Fatal("cross-feed answer identity accepted")
	}
	if !matchesNegotiatedH264ProfileID([][]byte{{0x67, 0x42, 0xe0, 0x20}}, h264ConstrainedBaselineLevel32) ||
		matchesNegotiatedH264ProfileID([][]byte{{0x67, 0x42, 0xe0, 0x1f}}, h264ConstrainedBaselineLevel32) {
		t.Fatal("SPS level was not bound exactly to the selected receiver capability")
	}
	if !matchesH264SourceWithinLevel([][]byte{{0x67, 0x42, 0xe0, 0x1f}}, h264ConstrainedBaselineLevel32) ||
		matchesH264SourceWithinLevel([][]byte{{0x67, 0x42, 0xe0, 0x20}}, negotiatedH264ProfileLevelID) {
		t.Fatal("source SPS was not bounded by the negotiated decoder level")
	}
}

func TestRoadPrimaryOfferSelectsLevelByDecoderCapability(t *testing.T) {
	for _, tc := range []struct {
		name    string
		feed    requestFeed
		offered [][3]byte
		want    [3]byte
		ok      bool
	}{
		{"legacy road primary", requestFeed{ID: "wide", Profile: Primary}, [][3]byte{negotiatedH264ProfileLevelID}, negotiatedH264ProfileLevelID, true},
		{"capable road primary", requestFeed{ID: "narrow", Profile: Primary}, [][3]byte{negotiatedH264ProfileLevelID, h264ConstrainedBaselineLevel32}, h264ConstrainedBaselineLevel32, true},
		{"UI remains level 31", requestFeed{ID: "ui", Profile: Primary}, [][3]byte{negotiatedH264ProfileLevelID, h264ConstrainedBaselineLevel32}, negotiatedH264ProfileLevelID, true},
		{"secondary remains level 31", requestFeed{ID: "wide", Profile: Secondary}, [][3]byte{negotiatedH264ProfileLevelID, h264ConstrainedBaselineLevel32}, negotiatedH264ProfileLevelID, true},
		{"UI rejects level-32-only decoder", requestFeed{ID: "ui", Profile: Primary}, [][3]byte{h264ConstrainedBaselineLevel32}, [3]byte{}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := profileLevelForFeedOffer(tc.feed.ID, tc.feed.Profile, tc.offered)
			if (err == nil) != tc.ok || (tc.ok && got != tc.want) {
				t.Fatalf("selection = %x, %v; want %x, ok=%v", got, err, tc.want, tc.ok)
			}
		})
	}
}

func TestOfferedProfileCapabilitiesBindToCanonicalVideoMlines(t *testing.T) {
	media := func(mid, payload, level string) string {
		return "m=video 9 UDP/TLS/RTP/SAVPF " + payload + "\r\n" +
			"c=IN IP4 0.0.0.0\r\n" + "a=mid:" + mid + "\r\n" + "a=recvonly\r\n" +
			"a=rtpmap:" + payload + " H264/90000\r\n" +
			"a=fmtp:" + payload + " level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=" + level + "\r\n"
	}
	base := "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\n"
	feeds := []requestFeed{{ID: "wide", Profile: Primary}, {ID: "narrow", Profile: Primary}}
	offer := base + media("0", "116", "42e020") + media("1", "117", "42e01f")
	levels, err := offeredH264ProfileLevels(offer, feeds)
	if err != nil || !reflect.DeepEqual(levels, [][3]byte{h264ConstrainedBaselineLevel32, negotiatedH264ProfileLevelID}) {
		t.Fatalf("offered levels = %x, err=%v", levels, err)
	}
	for name, invalid := range map[string]string{
		"wrong direction":   strings.Replace(offer, "a=recvonly", "a=sendonly", 1),
		"missing m-line":    base + media("0", "116", "42e01f"),
		"unsupported level": base + media("0", "116", "42e029") + media("1", "117", "42e01f"),
		"missing MID":       strings.Replace(offer, "a=mid:0\r\n", "", 1),
		"duplicate MID":     strings.Replace(offer, "a=mid:1\r\n", "a=mid:0\r\n", 1),
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := offeredH264ProfileLevels(invalid, feeds); err == nil {
				t.Fatal("ambiguous or unsupported offer accepted")
			}
		})
	}
	canonical, err := validateFeeds(feeds)
	if err != nil || !requestFeedsAreCanonical(feeds, canonical) {
		t.Fatalf("canonical feed order rejected: canonical=%v err=%v", canonical, err)
	}
	if requestFeedsAreCanonical([]requestFeed{{ID: "narrow", Profile: Primary}, {ID: "wide", Profile: Primary}}, canonical) {
		t.Fatal("permuted request feeds were allowed to bind capabilities to canonical m-lines")
	}
}

func TestOfferAnswerLegacyLevel31RoadPrimaryStillDeliversRTP(t *testing.T) {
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

	feeds := []requestFeed{{ID: "wide", Profile: Primary}, {ID: "narrow", Profile: Primary}}
	client := newH264OfferPeer(t, negotiatedH264ProfileLevelID)
	defer client.Close()
	for range feeds {
		if _, err = client.AddTransceiverFromKind(webrtc.RTPCodecTypeVideo,
			webrtc.RTPTransceiverInit{Direction: webrtc.RTPTransceiverDirectionRecvonly}); err != nil {
			t.Fatal(err)
		}
	}
	gotTrack := make(chan *webrtc.TrackRemote, len(feeds))
	client.OnTrack(func(track *webrtc.TrackRemote, _ *webrtc.RTPReceiver) { gotTrack <- track })
	offer, err := client.CreateOffer(nil)
	if err != nil {
		t.Fatal(err)
	}
	gather := webrtc.GatheringCompletePromise(client)
	if err = client.SetLocalDescription(offer); err != nil {
		t.Fatal(err)
	}
	select {
	case <-gather:
	case <-time.After(3 * time.Second):
		t.Fatal("legacy client ICE gather timeout")
	}
	offered, err := offeredH264ProfileLevels(client.LocalDescription().SDP, feeds)
	if err != nil || len(offered) != 2 || offered[0] != negotiatedH264ProfileLevelID || offered[1] != negotiatedH264ProfileLevelID {
		t.Fatalf("legacy offer levels = %x, err=%v", offered, err)
	}
	body, err := json.Marshal(offerRequest{Offer: *client.LocalDescription(), Feeds: feeds})
	if err != nil {
		t.Fatal(err)
	}
	resp, err := http.Post(httpServer.URL+"/v1/offer", "application/json", bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("legacy Level 3.1 road offer returned %s", resp.Status)
	}
	var answer answerResponse
	if err = json.NewDecoder(resp.Body).Decode(&answer); err != nil {
		t.Fatal(err)
	}
	if err = validateH264AnswerForFeeds(answer.Answer.SDP, feeds, offered); err != nil {
		t.Fatalf("legacy Level 3.1 road answer rejected: %v", err)
	}
	if err = client.SetRemoteDescription(answer.Answer); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for client.ConnectionState() != webrtc.PeerConnectionStateConnected && time.Now().Before(deadline) {
		time.Sleep(20 * time.Millisecond)
	}
	if client.ConnectionState() != webrtc.PeerConnectionStateConnected {
		t.Fatalf("legacy peer did not connect: %s", client.ConnectionState())
	}
	server.mu.Lock()
	var legacyWide *peerFeed
	for _, session := range server.peers {
		legacyWide = session.feeds["wide"]
		if legacyWide != nil {
			break
		}
	}
	server.mu.Unlock()
	if legacyWide == nil || legacyWide.profileLevel != negotiatedH264ProfileLevelID {
		t.Fatal("legacy wide session did not retain its Level 3.1 limit")
	}
	if err := (&peerSession{closed: make(chan struct{})}).sendAccessUnit(
		legacyWide, testIDRAtLevel("wide", Primary, h264ConstrainedBaselineLevel32[2]), nominalFrameInterval(Primary)); err == nil {
		t.Fatal("Level 3.2 source was accepted by the legacy Level 3.1 road session")
	}
	for i, feed := range feeds {
		unit := testIDRAtLevel(feed.ID, feed.Profile, negotiatedH264ProfileLevelID[2])
		unit.Payload = annexB([]byte{0x65, 0x88, byte(i + 21)})
		if err = broker.Publish(unit); err != nil {
			t.Fatalf("publish Level 3.1 %s: %v", feed.ID, err)
		}
	}
	tracks := make(map[string]*webrtc.TrackRemote, len(feeds))
	for range feeds {
		select {
		case track := <-gotTrack:
			tracks[track.ID()] = track
		case <-time.After(5 * time.Second):
			t.Fatal("legacy road receiver track timeout")
		}
	}
	for i, feed := range feeds {
		track := tracks[feed.ID]
		if track == nil {
			t.Fatalf("missing legacy track %q (tracks=%v)", feed.ID, tracks)
		}
		packets, readErr := readRTPAccessUnit(track, 3*time.Second)
		if readErr != nil || !hasRTPPayload(packets, []byte{0x65, 0x88, byte(i + 21)}) {
			t.Fatalf("legacy Level 3.1 %s frame not delivered: err=%v", feed.ID, readErr)
		}
	}
}

func TestH264ConfigMustMatchNegotiatedAnswerProfileLevel(t *testing.T) {
	answer := "v=0\r\n" +
		"o=- 1 1 IN IP4 127.0.0.1\r\n" +
		"s=-\r\n" +
		"t=0 0\r\n" +
		"m=video 9 UDP/TLS/RTP/SAVPF 102\r\n" +
		"c=IN IP4 0.0.0.0\r\n" +
		"a=mid:0\r\n" +
		"a=sendonly\r\n" +
		"a=rtpmap:102 H264/90000\r\n" +
		"a=fmtp:102 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f\r\n"
	config := testIDR().Config
	if err := validateH264ConfigForAnswer(config, answer); err != nil {
		t.Fatalf("matching constrained-baseline level-3.1 config rejected: %v", err)
	}
	secondVideo := "m=video 9 UDP/TLS/RTP/SAVPF 103\r\n" +
		"c=IN IP4 0.0.0.0\r\n" +
		"a=mid:1\r\n" +
		"a=sendonly\r\n" +
		"a=rtpmap:103 H264/90000\r\n" +
		"a=fmtp:103 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f\r\n"
	if err := validateH264ConfigForAnswer(config, answer+secondVideo); err != nil {
		t.Fatalf("matching config rejected for a second video m-line: %v", err)
	}
	if err := validateNegotiatedH264SDP(answer + strings.Replace(secondVideo, "42e01f", "42e029", 1)); err == nil {
		t.Fatal("one incompatible video m-line was accepted")
	}

	for name, changed := range map[string]string{
		"profile":        strings.Replace(answer, "profile-level-id=42e01f", "profile-level-id=64001f", 1),
		"level":          strings.Replace(answer, "profile-level-id=42e01f", "profile-level-id=42e029", 1),
		"packetization":  strings.Replace(answer, "packetization-mode=1", "packetization-mode=0", 1),
		"rejected mline": strings.Replace(answer, "m=video 9", "m=video 0", 1),
	} {
		t.Run(name, func(t *testing.T) {
			if err := validateNegotiatedH264SDP(changed); err == nil {
				t.Fatal("incompatible negotiated H.264 SDP accepted")
			}
		})
	}

	for name, badConfig := range map[string][]byte{
		"mixed SPS levels":          annexB([]byte{0x67, 0x42, 0xc0, 0x1f}, []byte{0x67, 0x42, 0xc0, 0x20}, []byte{0x68, 0xce}),
		"High profile":              annexB([]byte{0x67, 0x64, 0x00, 0x1f}, []byte{0x68, 0xce}),
		"wrong level":               annexB([]byte{0x67, 0x42, 0xe0, 0x29}, []byte{0x68, 0xce}),
		"wrong profile constraints": annexB([]byte{0x67, 0x42, 0xa0, 0x1f}, []byte{0x68, 0xce}),
	} {
		t.Run(name, func(t *testing.T) {
			if err := validateH264ConfigForAnswer(badConfig, answer); err == nil {
				t.Fatal("SPS not matching the negotiated profile-level-id accepted")
			}
		})
	}
}

func TestKeyframeRequestsAreCoalescedBoundedAndPublicOnly(t *testing.T) {
	server := NewServer(NewBroker())
	server.requestKeyframe("wide", Primary)
	server.requestKeyframe("wide", Primary)
	server.requestKeyframe("narrow", Secondary)
	server.requestKeyframe("driver", Primary)
	server.requestKeyframe("bogus", Primary)
	got := server.TakeKeyframeRequests()
	want := []KeyframeRequest{{Feed: "wide", Profile: Primary}, {Feed: "narrow", Profile: Secondary}}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("TakeKeyframeRequests() = %#v, want %#v", got, want)
	}
	if got := server.TakeKeyframeRequests(); len(got) != 0 {
		t.Fatalf("keyframe requests were not drained: %#v", got)
	}
	server.requestKeyframe("ui", Primary)
	server.Close()
	if got := server.TakeKeyframeRequests(); len(got) != 0 {
		t.Fatalf("closed server retained keyframe requests: %#v", got)
	}
}

func newReceiverReportPeer(t *testing.T, server *Server, id uint64, deviceID, feedID string, profile Profile) (*peerSession, *peerFeed, uint32) {
	t.Helper()
	pc, err := webrtc.NewPeerConnection(webrtc.Configuration{})
	if err != nil {
		t.Fatal(err)
	}
	track, err := newVideoRTPTrack(webrtc.RTPCodecCapability{
		MimeType: webrtc.MimeTypeH264, ClockRate: 90000, SDPFmtpLine: negotiatedH264SDPFmtpLine(negotiatedH264ProfileLevelID),
	}, feedID)
	if err != nil {
		t.Fatal(err)
	}
	sender, err := pc.AddTrack(track)
	if err != nil {
		t.Fatal(err)
	}
	params := sender.GetParameters()
	if len(params.Encodings) != 1 || params.Encodings[0].SSRC == 0 {
		t.Fatalf("test sender has no unique media SSRC: %+v", params.Encodings)
	}
	sub, err := server.broker.Subscribe(feedID, profile)
	if err != nil {
		t.Fatal(err)
	}
	feed := &peerFeed{request: requestFeed{ID: feedID, Profile: profile}, sender: sender, track: track, sub: sub}
	peer := &peerSession{
		id: id, server: server, pc: pc, deviceID: deviceID,
		feeds: map[string]*peerFeed{feedID: feed}, closed: make(chan struct{}),
	}
	server.mu.Lock()
	server.peers[id] = peer
	server.mu.Unlock()
	return peer, feed, uint32(params.Encodings[0].SSRC)
}

func findReceiverFeedback(rows []ReceiverFeedback, feed string, profile Profile) (ReceiverFeedback, bool) {
	for _, row := range rows {
		if row.Feed == feed && row.Profile == profile {
			return row, true
		}
	}
	return ReceiverFeedback{}, false
}

func TestReceiverReportIsMappedToTrackAndAggregatedAcrossAuthenticatedPeers(t *testing.T) {
	server := NewServer(NewBroker())
	defer server.Close()
	server.devices = &DeviceRegistry{
		devices: map[string]pairedDevice{
			"authenticated-a": {Scope: "ui"}, "authenticated-b": {Scope: "ui"},
		},
		auth: map[string]*deviceAuthorization{
			"authenticated-a": {active: true, scope: "ui"},
			"authenticated-b": {active: true, scope: "ui"},
		},
	}
	peerA, feedA, ssrcA := newReceiverReportPeer(t, server, 1001, "authenticated-a", "ui", Primary)
	peerB, feedB, ssrcB := newReceiverReportPeer(t, server, 1002, "authenticated-b", "ui", Primary)
	defer peerA.Close()
	defer peerB.Close()
	if ssrcA == ssrcB {
		t.Fatal("test sender SSRCs unexpectedly collided")
	}
	peerA.handleRTCPFeedback(feedA, []rtcp.Packet{&rtcp.ReceiverReport{Reports: []rtcp.ReceptionReport{{
		SSRC: ssrcA, FractionLost: 64,
	}}}})
	peerB.handleRTCPFeedback(feedB, []rtcp.Packet{&rtcp.ReceiverReport{Reports: []rtcp.ReceptionReport{{
		SSRC: ssrcB, FractionLost: 128,
	}}}})
	// A report for another track must not alter the matching stream aggregate.
	peerA.handleRTCPFeedback(feedA, []rtcp.Packet{&rtcp.ReceiverReport{Reports: []rtcp.ReceptionReport{{
		SSRC: ssrcB, FractionLost: 255,
	}}}})
	row, ok := findReceiverFeedback(server.ReceiverFeedbackSnapshot(server.broker.DemandSnapshot()), "ui", Primary)
	if !ok || !row.HasData || row.Reporters != 2 || row.Subscribers != 2 ||
		row.WorstLossPPM == nil || *row.WorstLossPPM != 500_000 || row.AgeMS == nil || row.Revision != 2 {
		t.Fatalf("unexpected aggregate for authenticated UI viewers: %+v", row)
	}
	if row.Feed != "ui" || row.Profile != Primary {
		t.Fatalf("receiver report was mapped to wrong stream: %+v", row)
	}
	encoded, err := json.Marshal(server.ReceiverFeedbackSnapshot(server.broker.DemandSnapshot()))
	if err != nil {
		t.Fatal(err)
	}
	for _, forbidden := range []string{"authenticated-a", "authenticated-b", "1001", "1002", "token", "address", "label"} {
		if bytes.Contains(encoded, []byte(forbidden)) {
			t.Fatalf("receiver feedback leaked peer identity field %q: %s", forbidden, encoded)
		}
	}
}

func TestReceiverFeedbackStalePeerCloseBoundAndNoData(t *testing.T) {
	server := NewServer(NewBroker())
	defer server.Close()
	server.devices = &DeviceRegistry{
		devices: map[string]pairedDevice{"authenticated": {Scope: "road"}},
		auth:    map[string]*deviceAuthorization{"authenticated": {active: true, scope: "road"}},
	}
	peer, feed, ssrc := newReceiverReportPeer(t, server, 2001, "authenticated", "wide", Secondary)
	peer.handleRTCPFeedback(feed, []rtcp.Packet{&rtcp.ReceiverReport{Reports: []rtcp.ReceptionReport{{
		SSRC: ssrc, FractionLost: 20,
	}}}})
	rows := server.ReceiverFeedbackSnapshot(server.broker.DemandSnapshot())
	if len(rows) != 6 {
		t.Fatalf("feedback list size = %d, want six public feed/profile rows", len(rows))
	}
	row, ok := findReceiverFeedback(rows, "wide", Secondary)
	if !ok || !row.HasData || row.Reporters != 1 || row.Subscribers != 1 || row.WorstLossPPM == nil || *row.WorstLossPPM != 78_125 || row.Revision != 1 {
		t.Fatalf("matching receiver report missing: %+v", row)
	}
	server.mu.Lock()
	key := receiverReportKey{feed: "wide", profile: Secondary, peerID: peer.id}
	sample := server.receiverReports[key]
	sample.observedAt = time.Now().Add(-ReceiverReportMaxAge - time.Second)
	server.receiverReports[key] = sample
	server.mu.Unlock()
	row, _ = findReceiverFeedback(server.ReceiverFeedbackSnapshot(server.broker.DemandSnapshot()), "wide", Secondary)
	if row.HasData || row.Reporters != 0 || row.Subscribers != 1 || row.AgeMS != nil || row.WorstLossPPM != nil || row.Revision != 1 {
		t.Fatalf("stale report did not expire to explicit no-data: %+v", row)
	}
	peer.handleRTCPFeedback(feed, []rtcp.Packet{&rtcp.ReceiverReport{Reports: []rtcp.ReceptionReport{{
		SSRC: ssrc, FractionLost: 32,
	}}}})
	peer.Close()
	row, _ = findReceiverFeedback(server.ReceiverFeedbackSnapshot(server.broker.DemandSnapshot()), "wide", Secondary)
	if row.HasData || row.Reporters != 0 || row.Subscribers != 0 || row.Revision != 2 {
		t.Fatalf("peer close retained receiver report: %+v", row)
	}
	for _, empty := range server.ReceiverFeedbackSnapshot(server.broker.DemandSnapshot()) {
		if empty.Feed == "driver" || empty.HasData || empty.Reporters != 0 ||
			empty.AgeMS != nil || empty.WorstLossPPM != nil || empty.Source != "dtls-srtp-rtcp-rr" {
			t.Fatalf("unexpected no-data row: %+v", empty)
		}
	}
}

func TestReceiverReportsRequireAuthenticationAndNeverIncludeDriver(t *testing.T) {
	server := NewServer(NewBroker())
	defer server.Close()
	pc, err := webrtc.NewPeerConnection(webrtc.Configuration{})
	if err != nil {
		t.Fatal(err)
	}
	defer pc.Close()
	track, err := newVideoRTPTrack(webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeH264,
		ClockRate: 90000, SDPFmtpLine: negotiatedH264SDPFmtpLine(negotiatedH264ProfileLevelID)}, "ui")
	if err != nil {
		t.Fatal(err)
	}
	sender, err := pc.AddTrack(track)
	if err != nil {
		t.Fatal(err)
	}
	ssrc := uint32(sender.GetParameters().Encodings[0].SSRC)
	unauthenticated := &peerSession{id: 3001, server: server, pc: pc, feeds: map[string]*peerFeed{}, closed: make(chan struct{})}
	server.mu.Lock()
	server.peers[unauthenticated.id] = unauthenticated
	server.mu.Unlock()
	unauthenticated.handleRTCPFeedback(&peerFeed{request: requestFeed{ID: "ui", Profile: Primary}, sender: sender},
		[]rtcp.Packet{&rtcp.ReceiverReport{Reports: []rtcp.ReceptionReport{{SSRC: ssrc, FractionLost: 9}}}})
	driver := &peerFeed{request: requestFeed{ID: "driver", Profile: Primary}, sender: sender}
	unauthenticated.handleRTCPFeedback(driver,
		[]rtcp.Packet{&rtcp.ReceiverReport{Reports: []rtcp.ReceptionReport{{SSRC: ssrc, FractionLost: 9}}}})
	for _, row := range server.ReceiverFeedbackSnapshot(server.broker.DemandSnapshot()) {
		if row.HasData || row.Feed == "driver" {
			t.Fatalf("unauthenticated or Driver feedback was included: %+v", row)
		}
	}
	server.mu.Lock()
	delete(server.peers, unauthenticated.id)
	server.mu.Unlock()
}

func TestReceiverReportsRespectCurrentPerDeviceFeedScope(t *testing.T) {
	server := NewServer(NewBroker())
	defer server.Close()
	authorization := &deviceAuthorization{active: true, scope: "ui"}
	server.devices = &DeviceRegistry{
		devices: map[string]pairedDevice{"road-viewer": {Scope: "ui"}},
		auth:    map[string]*deviceAuthorization{"road-viewer": authorization},
	}
	peer, feed, ssrc := newReceiverReportPeer(t, server, 4001, "road-viewer", "wide", Primary)
	defer peer.Close()
	newReport := func(lost uint8) {
		peer.handleRTCPFeedback(feed, []rtcp.Packet{&rtcp.ReceiverReport{Reports: []rtcp.ReceptionReport{{
			SSRC: ssrc, FractionLost: lost,
		}}}})
	}
	newReport(200)
	row, _ := findReceiverFeedback(server.ReceiverFeedbackSnapshot(server.broker.DemandSnapshot()), "wide", Primary)
	if row.HasData || row.Reporters != 0 {
		t.Fatalf("UI-only device contributed a road-feed report: %+v", row)
	}

	authorization.mu.Lock()
	authorization.scope = "road"
	authorization.mu.Unlock()
	newReport(80)
	row, _ = findReceiverFeedback(server.ReceiverFeedbackSnapshot(server.broker.DemandSnapshot()), "wide", Primary)
	if !row.HasData || row.Reporters != 1 || row.WorstLossPPM == nil || *row.WorstLossPPM != 312_500 {
		t.Fatalf("road-authorized device report was not recorded: %+v", row)
	}

	authorization.mu.Lock()
	authorization.scope = "ui"
	authorization.mu.Unlock()
	row, _ = findReceiverFeedback(server.ReceiverFeedbackSnapshot(server.broker.DemandSnapshot()), "wide", Primary)
	if row.HasData || row.Reporters != 0 || row.Subscribers != 1 {
		t.Fatalf("revoked road scope remained in congestion aggregation: %+v", row)
	}
}

func TestReceiverReportStorageHasHardBound(t *testing.T) {
	server := NewServer(NewBroker())
	defer server.Close()
	server.devices = &DeviceRegistry{
		devices: map[string]pairedDevice{"authenticated": {Scope: "road"}},
		auth:    map[string]*deviceAuthorization{"authenticated": {active: true, scope: "road"}},
	}
	feed := &peerFeed{request: requestFeed{ID: "ui", Profile: Primary}}
	for id := uint64(1); id <= maxReceiverReportEntries+1; id++ {
		peer := &peerSession{id: id, server: server, deviceID: "authenticated"}
		server.mu.Lock()
		server.peers[id] = peer
		server.mu.Unlock()
		server.recordReceiverReport(peer, feed, uint8(id))
	}
	if got := len(server.receiverReports); got != maxReceiverReportEntries {
		t.Fatalf("receiver report storage grew to %d entries, limit %d", got, maxReceiverReportEntries)
	}
	if rows := server.ReceiverFeedbackSnapshot(server.broker.DemandSnapshot()); len(rows) != 6 {
		t.Fatalf("aggregate API returned %d rows, expected fixed six", len(rows))
	}
	// These are synthetic identity-only peers without Pion connections; remove
	// them before Server.Close, which owns closing real peer sessions.
	server.mu.Lock()
	clear(server.peers)
	server.mu.Unlock()
}

func TestPLIAndFIRBecomePerFeedProfileRequests(t *testing.T) {
	server := NewServer(NewBroker())
	peer := &peerSession{server: server}
	wide := &peerFeed{request: requestFeed{ID: "wide", Profile: Primary}}
	peer.handleRTCPFeedback(wide, []rtcp.Packet{
		&rtcp.PictureLossIndication{SenderSSRC: 1, MediaSSRC: 2},
		&rtcp.FullIntraRequest{SenderSSRC: 1, MediaSSRC: 2, FIR: []rtcp.FIREntry{{SSRC: 2, SequenceNumber: 1}}},
	})
	public := server.TakeKeyframeRequests()
	if !reflect.DeepEqual(public, []KeyframeRequest{{Feed: "wide", Profile: Primary}}) {
		t.Fatalf("PLI/FIR feedback = %#v", public)
	}
	driver := &peerFeed{request: requestFeed{ID: "driver", Profile: Primary}}
	peer.handleRTCPFeedback(driver, []rtcp.Packet{&rtcp.PictureLossIndication{SenderSSRC: 1, MediaSSRC: 2}})
	if requests := server.TakeKeyframeRequests(); len(requests) != 0 {
		t.Fatalf("Driver feedback entered sender bridge: %#v", requests)
	}
}

func TestCanonicalFeedIDsAreCopyAndPublishRequiresValidProfile(t *testing.T) {
	ids := CanonicalFeedIDs()
	ids[0] = "mutated"
	if got := CanonicalFeedIDs(); got[0] != "ui" || got[1] != "wide" || got[2] != "narrow" || got[3] != "driver" {
		t.Fatalf("canonical order was mutable: %v", got)
	}
	unit := testIDR()
	unit.Profile = ""
	if err := NewBroker().Publish(unit); err == nil {
		t.Fatal("publisher accepted invalid feed profile")
	}
}

func TestBrokerRejectsOversizedPublisherInputsBeforeFanout(t *testing.T) {
	b := NewBroker()
	sub, err := b.Subscribe("ui", Primary)
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Close()
	unit := testIDR()
	unit.Config = make([]byte, maxCodecConfigBytes+1)
	if err = b.Publish(unit); err == nil {
		t.Fatal("oversized codec configuration accepted")
	}
	unit = testIDR()
	unit.Payload = make([]byte, maxPayloadBytes+1)
	if err = b.Publish(unit); err == nil {
		t.Fatal("oversized access unit accepted")
	}
	select {
	case <-sub.queue:
		t.Fatal("invalid publisher input reached subscriber")
	default:
	}
}

func TestDriverSubscriptionMismatchCannotRestoreIDRBoundary(t *testing.T) {
	b := NewBroker()
	current := DriverGrant{ID: "current", Epoch: 3}
	stale := DriverGrant{ID: "stale", Epoch: 2}
	sub, err := b.SubscribeDriver(Primary, current)
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Close()
	wrongIDR := testDriverIDR(stale)
	if err = b.Publish(wrongIDR); err != nil {
		t.Fatal(err)
	}
	dependent := testDriverIDR(current)
	dependent.Keyframe = false
	dependent.Payload = annexB([]byte{0x41, 0x22})
	if err = b.Publish(dependent); err != nil {
		t.Fatal(err)
	}
	select {
	case <-sub.queue:
		t.Fatal("mismatched IDR restored decoder state")
	default:
	}
	if err = b.Publish(testDriverIDR(current)); err != nil {
		t.Fatal(err)
	}
	if got := <-sub.queue; got.DriverGrant != current || !got.Keyframe {
		t.Fatal("current grant IDR did not restore decoder state")
	}
}

func TestSubscriptionClosePurgesAndJoinsWorkersDuringPublish(t *testing.T) {
	b := NewBroker()
	sub, err := b.Subscribe("ui", Primary)
	if err != nil {
		t.Fatal(err)
	}
	hookCalled := make(chan struct{})
	workerExited := make(chan struct{})
	if err = sub.startWorkers(1, func() { close(hookCalled) }); err != nil {
		t.Fatal(err)
	}
	go func() {
		defer sub.workerDone()
		<-sub.Done()
		close(workerExited)
	}()
	if err = b.Publish(testIDR()); err != nil {
		t.Fatal(err)
	}
	var publishers sync.WaitGroup
	start := make(chan struct{})
	for i := 0; i < 8; i++ {
		publishers.Add(1)
		go func() {
			defer publishers.Done()
			<-start
			for n := 0; n < 20; n++ {
				_ = b.Publish(testIDR())
			}
		}()
	}
	close(start)
	sub.Close()
	publishers.Wait()
	sub.Close()
	select {
	case <-hookCalled:
	default:
		t.Fatal("subscription close hook did not run")
	}
	select {
	case <-workerExited:
	default:
		t.Fatal("subscription close returned before worker exit")
	}
	if len(sub.queue) != 0 {
		t.Fatalf("subscription retained %d queued frame(s)", len(sub.queue))
	}
	replacement, err := b.Subscribe("ui", Primary)
	if err != nil {
		t.Fatalf("closed subscription remained registered: %v", err)
	}
	replacement.Close()
}

func TestBrokerProfileAndSlowSubscriberIDRRecovery(t *testing.T) {
	b := NewBroker()
	slow, _ := b.Subscribe("ui", Primary)
	secondary, _ := b.Subscribe("ui", Secondary)
	defer slow.Close()
	defer secondary.Close()
	first := testIDR()
	preIDR := first
	preIDR.Keyframe = false
	preIDR.Payload = annexB([]byte{0x41, 0x01})
	if err := b.Publish(preIDR); err != nil {
		t.Fatal(err)
	}
	select {
	case <-slow.queue:
		t.Fatal("dependent frame delivered before initial IDR")
	default:
	}
	if err := b.Publish(first); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 4; i++ {
		u := first
		u.Sequence++
		u.Payload = annexB([]byte{0x41, byte(i + 1)})
		u.Keyframe = false
		if err := b.Publish(u); err != nil {
			t.Fatal(err)
		}
	}
	dependent := first
	dependent.Sequence = 8
	dependent.Keyframe = false
	dependent.Payload = annexB([]byte{0x41, 0x09})
	if err := b.Publish(dependent); err != nil {
		t.Fatal(err)
	}
	recovery := first
	recovery.Sequence += 10
	if err := b.Publish(recovery); err != nil {
		t.Fatal(err)
	}
	if got := <-slow.queue; !got.Keyframe {
		t.Fatal("slow subscriber did not recover at IDR")
	}
	select {
	case <-secondary.queue:
		t.Fatal("cross-profile delivery")
	default:
	}
}

func TestOfferAnswerFourCanonicalTracksAndDriverRevocation(t *testing.T) {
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
	client := newH264OfferPeer(t, negotiatedH264ProfileLevelID, h264ConstrainedBaselineLevel32)
	defer client.Close()
	feeds := []requestFeed{{ID: "ui", Profile: Primary}, {ID: "wide", Profile: Primary}, {ID: "narrow", Profile: Primary}, {ID: "driver", Profile: Primary}}
	for range feeds {
		if _, err = client.AddTransceiverFromKind(webrtc.RTPCodecTypeVideo, webrtc.RTPTransceiverInit{Direction: webrtc.RTPTransceiverDirectionRecvonly}); err != nil {
			t.Fatal(err)
		}
	}
	gotTrack := make(chan *webrtc.TrackRemote, len(feeds))
	client.OnTrack(func(track *webrtc.TrackRemote, _ *webrtc.RTPReceiver) { gotTrack <- track })
	offer, err := client.CreateOffer(nil)
	if err != nil {
		t.Fatal(err)
	}
	gather := webrtc.GatheringCompletePromise(client)
	if err = client.SetLocalDescription(offer); err != nil {
		t.Fatal(err)
	}
	select {
	case <-gather:
	case <-time.After(3 * time.Second):
		t.Fatal("client ICE gather timeout")
	}
	driverGrant, err := server.GrantDriver("synthetic-e2e")
	if err != nil {
		t.Fatal(err)
	}
	body, err := json.Marshal(offerRequest{Offer: *client.LocalDescription(), Feeds: feeds, DriverGrant: &driverGrant})
	if err != nil {
		t.Fatal(err)
	}
	resp, err := http.Post(httpServer.URL+"/v1/offer", "application/json", bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("offer returned %s", resp.Status)
	}
	var answer answerResponse
	if err = json.NewDecoder(resp.Body).Decode(&answer); err != nil {
		t.Fatal(err)
	}
	feedLevels, levelErr := offeredH264ProfileLevels(offer.SDP, feeds)
	if levelErr != nil {
		t.Fatalf("could not derive offered decoder levels: %v", levelErr)
	}
	if err = validateH264AnswerForFeeds(answer.Answer.SDP, feeds, feedLevels); err != nil {
		t.Fatalf("actual Pion answer does not bind per-feed constrained-baseline levels: %v", err)
	}
	sections := videoAnswerSectionsByMID(answer.Answer.SDP)
	transceivers := client.GetTransceivers()
	if len(transceivers) != len(feeds) || len(sections) != len(feeds) {
		t.Fatalf("answer must map exactly %d video m-lines: transceivers=%d sections=%v", len(feeds), len(transceivers), sections)
	}
	for i, feed := range feeds {
		mid := transceivers[i].Mid()
		got := sections[mid]
		if got.msid != "comma-mirror "+feed.ID || got.direction != "sendonly" || got.port == 0 {
			t.Fatalf("answer MID %q must be active sendonly for requested feed %q, got %+v (all=%v)", mid, feed.ID, got, sections)
		}
	}
	if !strings.Contains(answer.Answer.SDP, " typ host ") || strings.Contains(answer.Answer.SDP, " typ srflx ") || strings.Contains(answer.Answer.SDP, " typ relay ") {
		t.Fatalf("expected host candidates only: %s", answer.Answer.SDP)
	}
	for _, line := range strings.Split(answer.Answer.SDP, "\n") {
		if strings.Contains(line, "a=candidate:") && !strings.Contains(line, "127.0.0.1") && !strings.Contains(line, "::1") {
			t.Fatalf("development candidate escaped loopback: %s", line)
		}
	}
	if err = client.SetRemoteDescription(answer.Answer); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for client.ConnectionState() != webrtc.PeerConnectionStateConnected && time.Now().Before(deadline) {
		time.Sleep(20 * time.Millisecond)
	}
	if client.ConnectionState() != webrtc.PeerConnectionStateConnected {
		t.Fatalf("peer did not connect: %s", client.ConnectionState())
	}
	tracks := make(map[string]*webrtc.TrackRemote, len(feeds))
	for i, feed := range feeds {
		unit := testIDR()
		unit.Feed = feed.ID
		unit.Payload = annexB([]byte{0x65, 0x88, byte(i + 1)})
		if feed.ID == "wide" || feed.ID == "narrow" {
			unit = testIDRAtLevel(feed.ID, feed.Profile, 0x20)
			unit.Payload = annexB([]byte{0x65, 0x88, byte(i + 1)})
		}
		if feed.ID == "driver" {
			unit.DriverGrant = driverGrant
		}
		if err = broker.Publish(unit); err != nil {
			t.Fatal(err)
		}
	}
	for range feeds {
		select {
		case track := <-gotTrack:
			if _, duplicate := tracks[track.ID()]; duplicate {
				t.Fatalf("duplicate track id %q", track.ID())
			}
			tracks[track.ID()] = track
		case <-time.After(5 * time.Second):
			t.Fatal("receiver track timeout")
		}
	}
	for i, feed := range feeds {
		track := tracks[feed.ID]
		if track == nil {
			t.Fatalf("canonical feed %q did not map to a remote track (got %v)", feed.ID, tracks)
		}
		payloads, readErr := readRTPAccessUnit(track, 3*time.Second)
		if readErr != nil {
			t.Fatalf("feed %s received no initial RTP sample: %v", feed.ID, readErr)
		}
		if !strings.EqualFold(track.Codec().MimeType, webrtc.MimeTypeH264) {
			t.Fatalf("feed %s negotiated unexpected codec %q", feed.ID, track.Codec().MimeType)
		}
		params, parseErr := parseFMTPParameters(track.Codec().SDPFmtpLine)
		level, levelErr := parseH264ProfileLevelID(params["profile-level-id"])
		wantLevel := feedLevels[i]
		if parseErr != nil || levelErr != nil || level != wantLevel {
			t.Fatalf("feed %s bound unexpected H.264 level %q (params=%v, parse=%v, level=%v)",
				feed.ID, track.Codec().SDPFmtpLine, params, parseErr, levelErr)
		}
		if !hasRTPPayload(payloads, []byte{0x65, 0x88, byte(i + 1)}) {
			t.Fatalf("feed %s did not receive its distinct synthetic payload", feed.ID)
		}
	}
	if !server.RevokeDriver(driverGrant) {
		t.Fatal("driver revocation failed")
	}
	for i, feed := range feeds {
		if feed.ID == "driver" {
			continue
		}
		unit := testIDR()
		if feed.ID == "wide" || feed.ID == "narrow" {
			unit = testIDRAtLevel(feed.ID, feed.Profile, 0x20)
		} else {
			unit.Feed = feed.ID
		}
		unit.Keyframe = false
		unit.Sequence++
		unit.Payload = annexB([]byte{0x41, byte(i + 11)})
		if err = broker.Publish(unit); err != nil {
			t.Fatal(err)
		}
		track := tracks[feed.ID]
		payloads, readErr := readRTPAccessUnit(track, 2*time.Second)
		if readErr != nil {
			t.Fatalf("feed %s stopped after driver revoke: %v", feed.ID, readErr)
		}
		if !hasRTPPayload(payloads, []byte{0x41, byte(i + 11)}) {
			t.Fatalf("feed %s received a non-matching payload after driver revoke", feed.ID)
		}
	}
	if err = broker.Publish(testDriverIDR(driverGrant)); err != nil {
		t.Fatal(err)
	}
	driverTrack := tracks["driver"]
	if _, readErr := readRTPAccessUnit(driverTrack, 150*time.Millisecond); readErr == nil {
		t.Fatal("driver track sent RTP after revoke")
	}
}

func TestDriverGrantIsCheckedAtActualSendAndRevocationInvalidatesEpoch(t *testing.T) {
	s := NewServer(NewBroker())
	token, err := s.GrantDriver("pairing-session")
	if err != nil {
		t.Fatal(err)
	}
	called := false
	if err = s.gate.withValid(token, func() error { called = true; return nil }); err != nil || !called {
		t.Fatalf("valid driver grant not accepted: %v", err)
	}
	if !s.RevokeDriver(token) {
		t.Fatal("grant revoke failed")
	}
	called = false
	if err = s.gate.withValid(token, func() error { called = true; return nil }); err == nil || called {
		t.Fatal("revoked grant reached send callback")
	}
	next, err := s.GrantDriver("next-session")
	if err != nil {
		t.Fatal(err)
	}
	if next.Epoch <= token.Epoch {
		t.Fatal("driver epoch did not advance")
	}
	if err = s.gate.withValid(token, func() error { return nil }); err == nil {
		t.Fatal("old grant revived after regrant")
	}
}

func TestConcurrentDriverSendAndRevokeAreLinearized(t *testing.T) {
	b := NewBroker()
	s := NewServer(b)
	pc, err := s.newPeerConnection()
	if err != nil {
		t.Fatal(err)
	}
	token, err := s.GrantDriver("send-race")
	if err != nil {
		t.Fatal(err)
	}
	sub, err := b.SubscribeDriver(Primary, token)
	if err != nil {
		t.Fatal(err)
	}
	entered := make(chan struct{})
	release := make(chan struct{})
	var writes atomic.Int32
	feed := &peerFeed{request: requestFeed{ID: "driver", Profile: Primary}, sub: sub, grant: token}
	feed.write = func(media.Sample) error {
		if writes.Add(1) == 1 {
			close(entered)
			<-release
		}
		return nil
	}
	p := &peerSession{id: 101, server: s, pc: pc, feeds: map[string]*peerFeed{"driver": feed}, driverGrant: &token, closed: make(chan struct{})}
	s.mu.Lock()
	s.peers[p.id] = p
	s.mu.Unlock()
	sendDone := make(chan error, 1)
	go func() { sendDone <- p.sendAccessUnit(feed, testDriverIDR(token), 50*time.Millisecond) }()
	select {
	case <-entered:
	case <-time.After(time.Second):
		t.Fatal("driver send did not enter write boundary")
	}
	revokeDone := make(chan bool, 1)
	go func() { revokeDone <- s.RevokeDriver(token) }()
	select {
	case <-revokeDone:
		t.Fatal("revocation completed while a send held the epoch read lock")
	case <-time.After(20 * time.Millisecond):
	}
	close(release)
	if err = <-sendDone; err != nil {
		t.Fatalf("in-flight pre-revoke send failed: %v", err)
	}
	select {
	case ok := <-revokeDone:
		if !ok {
			t.Fatal("revoke failed")
		}
	case <-time.After(time.Second):
		t.Fatal("revoke did not complete after send release")
	}
	if err = p.sendAccessUnit(feed, testDriverIDR(token), 50*time.Millisecond); err == nil {
		t.Fatal("stale epoch sent after revoke")
	}
	if writes.Load() != 1 {
		t.Fatalf("stale frame reached sender %d times", writes.Load()-1)
	}
	s.Close()
}

func TestPeerCloseWinsAgainstUnpublishedFeedSetup(t *testing.T) {
	b := NewBroker()
	s := NewServer(b)
	pc, err := s.newPeerConnection()
	if err != nil {
		t.Fatal(err)
	}
	track, err := webrtc.NewTrackLocalStaticSample(webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeH264, ClockRate: 90000}, "ui", "test")
	if err != nil {
		t.Fatal(err)
	}
	sender, err := pc.AddTrack(track)
	if err != nil {
		t.Fatal(err)
	}
	sub, err := b.Subscribe("ui", Primary)
	if err != nil {
		t.Fatal(err)
	}
	p := &peerSession{id: 102, server: s, pc: pc, feeds: make(map[string]*peerFeed), closed: make(chan struct{})}
	feed := &peerFeed{request: requestFeed{ID: "ui", Profile: Primary}, sub: sub, sender: sender, track: track}
	p.mu.Lock()
	closeDone := make(chan struct{})
	go func() { p.Close(); close(closeDone) }()
	<-p.closed // Close has begun but is held before session cleanup by p.mu.
	installDone := make(chan error, 1)
	go func() { installDone <- p.installFeeds([]*peerFeed{feed}) }()
	p.mu.Unlock()
	if err = <-installDone; err == nil {
		t.Fatal("feed setup published after peer close began")
	}
	p.mu.Lock()
	feedsEmpty := len(p.feeds) == 0
	p.mu.Unlock()
	if !feedsEmpty {
		t.Fatal("closed peer retained a partially published feed")
	}
	sub.Close()
	_ = sender.Stop()
	select {
	case <-sub.Done():
	default:
		t.Fatal("unpublished feed subscription was not cleaned up")
	}
	select {
	case <-closeDone:
	case <-time.After(time.Second):
		t.Fatal("peer close did not complete")
	}
	s.Close()
}

func TestPeerCloseBetweenFeedPublicationAndWorkerStart(t *testing.T) {
	b := NewBroker()
	s := NewServer(b)
	pc, err := s.newPeerConnection()
	if err != nil {
		t.Fatal(err)
	}
	track, err := webrtc.NewTrackLocalStaticSample(webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeH264, ClockRate: 90000}, "ui", "setup-test")
	if err != nil {
		t.Fatal(err)
	}
	sender, err := pc.AddTrack(track)
	if err != nil {
		t.Fatal(err)
	}
	sub, err := b.Subscribe("ui", Primary)
	if err != nil {
		t.Fatal(err)
	}
	p := &peerSession{id: 103, server: s, pc: pc, feeds: make(map[string]*peerFeed), closed: make(chan struct{})}
	feed := &peerFeed{request: requestFeed{ID: "ui", Profile: Primary}, sub: sub, sender: sender, track: track}
	if err = p.publishFeeds([]*peerFeed{feed}); err != nil {
		t.Fatal(err)
	}
	p.Close()
	if err = p.startFeedWorkers([]*peerFeed{feed}); err == nil {
		t.Fatal("worker started after peer cleanup")
	}
	select {
	case <-sub.Done():
	default:
		t.Fatal("published feed subscription was not removed by close")
	}
	p.mu.Lock()
	remaining := len(p.feeds)
	p.mu.Unlock()
	if remaining != 0 {
		t.Fatalf("peer retained %d feeds after close", remaining)
	}
	s.Close()
}

func TestPeerEstablishmentTimeoutCleansSessionAndCanBeCanceled(t *testing.T) {
	newSession := func(t *testing.T) (*Server, *peerSession) {
		t.Helper()
		s := NewServer(NewBroker())
		pc, err := s.newPeerConnection()
		if err != nil {
			t.Fatal(err)
		}
		p := &peerSession{id: 99, server: s, pc: pc, feeds: make(map[string]*peerFeed), closed: make(chan struct{})}
		pc.OnConnectionStateChange(func(state webrtc.PeerConnectionState) { p.connectionStateChanged(state) })
		s.mu.Lock()
		s.peers[p.id] = p
		s.mu.Unlock()
		return s, p
	}
	t.Run("expires unconnected peer", func(t *testing.T) {
		s, p := newSession(t)
		defer s.Close()
		p.startEstablishTimeout(20 * time.Millisecond)
		select {
		case <-p.closed:
		case <-time.After(time.Second):
			t.Fatal("unconnected peer did not expire")
		}
		cleanupDeadline := time.Now().Add(time.Second)
		for {
			s.mu.Lock()
			_, retained := s.peers[p.id]
			s.mu.Unlock()
			if !retained {
				break
			}
			if time.Now().After(cleanupDeadline) {
				t.Fatal("expired peer remained registered")
			}
			time.Sleep(time.Millisecond)
		}
	})
	t.Run("connected peer cancels deadline", func(t *testing.T) {
		s, p := newSession(t)
		defer s.Close()
		p.startEstablishTimeout(20 * time.Millisecond)
		p.connectionStateChanged(webrtc.PeerConnectionStateConnected)
		time.Sleep(40 * time.Millisecond)
		select {
		case <-p.closed:
			t.Fatal("connected peer was closed by stale deadline")
		default:
		}
	})
}

func TestLoopbackHandlerAndListenerRejectExternalBind(t *testing.T) {
	s := NewServer(NewBroker())
	defer s.Close()
	r := httptest.NewRequest(http.MethodGet, "http://example/healthz", nil)
	r.RemoteAddr = "192.0.2.4:1234"
	w := httptest.NewRecorder()
	s.Handler().ServeHTTP(w, r)
	if w.Code != http.StatusForbidden {
		t.Fatalf("non-loopback request status %d", w.Code)
	}
	if err := s.ListenAndServe(context.Background(), "0.0.0.0:0"); err == nil {
		t.Fatal("external bind accepted")
	}
}
