package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os/exec"
	"testing"
	"time"

	webrtcmirror "github.com/dltkddnr04/5w-comma-mirror/webrtc"
)

func testAnnexB(nals ...[]byte) []byte {
	var out []byte
	for _, nal := range nals {
		out = append(out, 0, 0, 0, 1)
		out = append(out, nal...)
	}
	return out
}

func testHandler() (http.Handler, *ingestService, *webrtcmirror.Server) {
	broker := webrtcmirror.NewBroker()
	server := webrtcmirror.NewServer(broker)
	ingest := newIngestService(broker)
	return developmentHandler(server, ingest), ingest, server
}

func postIngest(h http.Handler, feed string, profile webrtcmirror.Profile, body []byte, remote string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, "/dev/ingest/"+feed, bytes.NewReader(body))
	r.RemoteAddr = remote
	r.Header.Set("Content-Type", "video/h264")
	if profile != "" {
		r.Header.Set("X-Comma-Profile", string(profile))
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

func TestHTTPIngestIsLoopbackOnlyBoundedAndProfileScoped(t *testing.T) {
	h, ingest, server := testHandler()
	defer server.Close()
	rootRequest := httptest.NewRequest(http.MethodGet, "http://127.0.0.1/", nil)
	rootRequest.RemoteAddr = "127.0.0.1:5000"
	rootResponse := httptest.NewRecorder()
	h.ServeHTTP(rootResponse, rootRequest)
	if rootResponse.Code != http.StatusOK || !bytes.Contains(rootResponse.Body.Bytes(), []byte("Comma Mirror")) {
		t.Fatalf("viewer root not served: status=%d", rootResponse.Code)
	}
	frame := testAnnexB([]byte{0x67, 0x42, 0xe0, 0x1f}, []byte{0x68, 0xce}, []byte{0x65, 0x01})
	if w := postIngest(h, "ui", webrtcmirror.Primary, frame, "192.0.2.1:5000"); w.Code != http.StatusForbidden {
		t.Fatalf("non-loopback ingest status = %d", w.Code)
	}
	if w := postIngest(h, "driver", webrtcmirror.Primary, frame, "127.0.0.1:5000"); w.Code != http.StatusForbidden {
		t.Fatalf("Driver ingest status = %d", w.Code)
	}
	if w := postIngest(h, "ui", "", frame, "127.0.0.1:5000"); w.Code != http.StatusBadRequest {
		t.Fatalf("missing profile status = %d", w.Code)
	}
	wrongType := httptest.NewRequest(http.MethodPost, "/dev/ingest/ui", bytes.NewReader(frame))
	wrongType.SetPathValue("feed", "ui")
	wrongType.RemoteAddr = "127.0.0.1:5000"
	wrongType.Header.Set("X-Comma-Profile", string(webrtcmirror.Primary))
	wrongType.Header.Set("Content-Type", "application/octet-stream")
	wrongTypeResult := httptest.NewRecorder()
	ingest.ServeHTTP(wrongTypeResult, wrongType)
	if wrongTypeResult.Code != http.StatusUnsupportedMediaType {
		t.Fatalf("wrong content type status = %d", wrongTypeResult.Code)
	}
	if w := postIngest(h, "ui", webrtcmirror.Primary, testAnnexB([]byte{0x65, 0x01}), "127.0.0.1:5000"); w.Code != http.StatusBadRequest {
		t.Fatalf("first access unit without SPS/PPS status = %d", w.Code)
	}
	w := postIngest(h, "ui", webrtcmirror.Primary, frame, "127.0.0.1:5000")
	if w.Code != http.StatusAccepted {
		t.Fatalf("valid primary access unit status = %d: %s", w.Code, w.Body.String())
	}
	var response struct {
		Feed     string `json:"feed"`
		Sequence uint64 `json:"sequence"`
		IDR      bool   `json:"idr"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &response); err != nil {
		t.Fatal(err)
	}
	if response.Feed != "ui" || response.Sequence != 1 || !response.IDR {
		t.Fatalf("unexpected ingest response: %+v", response)
	}
	pframe := testAnnexB([]byte{0x41, 0x02})
	if w = postIngest(h, "ui", webrtcmirror.Secondary, pframe, "127.0.0.1:5000"); w.Code != http.StatusBadRequest {
		t.Fatalf("profile accepted another profile's config: %d", w.Code)
	}
	// Use the x264-compatible constrained-baseline profile-iop (42c0),
	// while keeping this profile's codec config distinct from primary.
	secondaryIDR := testAnnexB([]byte{0x67, 0x42, 0xc0, 0x1f, 0x01}, []byte{0x68, 0xaa}, []byte{0x65, 0x03})
	if w = postIngest(h, "ui", webrtcmirror.Secondary, secondaryIDR, "127.0.0.1:5000"); w.Code != http.StatusAccepted {
		t.Fatalf("valid secondary IDR status = %d: %s", w.Code, w.Body.String())
	}
	if bytes.Equal(ingest.config[sourceKey{feed: "ui", profile: webrtcmirror.Primary}].sps, ingest.config[sourceKey{feed: "ui", profile: webrtcmirror.Secondary}].sps) {
		t.Fatal("profile-specific codec config was cross-contaminated")
	}
	oversized := make([]byte, maxRequestBody+1)
	if w = postIngest(h, "ui", webrtcmirror.Primary, oversized, "127.0.0.1:5000"); w.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("oversized request status = %d", w.Code)
	}
	for i := 0; i < maxConcurrent; i++ {
		ingest.active <- struct{}{}
	}
	if w = postIngest(h, "ui", webrtcmirror.Primary, frame, "127.0.0.1:5000"); w.Code != http.StatusServiceUnavailable {
		t.Fatalf("concurrency limit status = %d", w.Code)
	}
	for i := 0; i < maxConcurrent; i++ {
		<-ingest.active
	}
}

func TestAnnexBParserRejectsMalformedAndEnforcesSize(t *testing.T) {
	if _, err := splitAnnexB([]byte("not an Annex-B stream")); err == nil {
		t.Fatal("accepted input without start code")
	}
	if _, err := splitAnnexB(make([]byte, maxRequestBody+1)); err == nil {
		t.Fatal("accepted oversized input")
	}
	if _, _, _, err := splitConfigAndFrame([][]byte{{0x67, 1}, {0x65, 2}}); err == nil {
		t.Fatal("accepted SPS without PPS")
	}
}

func TestCMIPStdinOptInRejectsDriverAndMalformedRecords(t *testing.T) {
	broker := webrtcmirror.NewBroker()
	if err := ingestCMIP(bytes.NewReader([]byte("bad")), broker); err == nil {
		t.Fatal("malformed stdin record did not stop ingest")
	}
	if err := ingestCMIP(bytes.NewReader(testCMIPRecord(3)), broker); err == nil {
		t.Fatal("Driver CMIP record was accepted")
	}
	if err := ingestCMIP(bytes.NewReader(testCMIPRecord(0)), broker); err != nil {
		t.Fatalf("valid UI CMIP record rejected: %v", err)
	}
}

func testCMIPRecord(feedID byte) []byte {
	config := testAnnexB([]byte{0x67, 0x42, 0xe0, 0x1f}, []byte{0x68, 0xce})
	payload := testAnnexB([]byte{0x65, 0x01})
	epoch := []byte("test-epoch")
	header := make([]byte, 38)
	copy(header[:4], "CMIP")
	header[4] = 3
	header[5] = 1
	header[6] = feedID
	header[7] = 1 // IDR
	header[8] = 0 // primary
	header[9] = 0 // monotonic clock
	binary.BigEndian.PutUint64(header[12:20], 1)
	binary.BigEndian.PutUint64(header[20:28], uint64(time.Second))
	binary.BigEndian.PutUint32(header[28:32], uint32(len(config)))
	binary.BigEndian.PutUint32(header[32:36], uint32(len(payload)))
	binary.BigEndian.PutUint16(header[36:38], uint16(len(epoch)))
	return bytes.Join([][]byte{header, epoch, config, payload}, nil)
}

func TestFFmpegDecodesRealAnnexBH264FromIngest(t *testing.T) {
	ffmpeg, err := exec.LookPath("ffmpeg")
	if err != nil {
		t.Skip("ffmpeg is unavailable")
	}
	encoders, err := exec.Command(ffmpeg, "-hide_banner", "-encoders").CombinedOutput()
	if err != nil || !bytes.Contains(encoders, []byte("libx264")) {
		t.Skip("ffmpeg libx264 encoder is unavailable")
	}
	generate := exec.Command(ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=64x48:r=1", "-frames:v", "1", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-profile:v", "baseline", "-level:v", "3.1", "-preset", "ultrafast", "-tune", "zerolatency", "-x264-params", "aud=1:repeat-headers=1", "-f", "h264", "pipe:1")
	encoded, err := generate.Output()
	if err != nil {
		t.Fatalf("generate Annex-B fixture: %v (%s)", err, stderr(err))
	}
	nals, err := splitAnnexB(encoded)
	if err != nil {
		t.Fatal(err)
	}
	config, payload, idr, err := splitConfigAndFrame(nals)
	if err != nil || !idr || len(config) == 0 || len(payload) == 0 {
		t.Fatalf("invalid generated IDR access unit: idr=%v config=%d payload=%d err=%v", idr, len(config), len(payload), err)
	}
	h, _, server := testHandler()
	defer server.Close()
	w := postIngest(h, "ui", webrtcmirror.Primary, encoded, "127.0.0.1:5000")
	if w.Code != http.StatusAccepted {
		t.Fatalf("FFmpeg-generated access unit rejected: %d %s", w.Code, w.Body.String())
	}
	decodedInput := append(append([]byte(nil), config...), payload...)
	decode := exec.Command(ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "h264", "-i", "pipe:0", "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1")
	decode.Stdin = bytes.NewReader(decodedInput)
	decoded, err := decode.Output()
	if err != nil {
		t.Fatalf("decode ingested access unit: %v (%s)", err, stderr(err))
	}
	if got, want := len(decoded), 64*48*3/2; got != want {
		t.Fatalf("decoded raw frame length=%d want=%d", got, want)
	}
}

func stderr(err error) string {
	if exit, ok := err.(*exec.ExitError); ok {
		return string(exit.Stderr)
	}
	return ""
}
