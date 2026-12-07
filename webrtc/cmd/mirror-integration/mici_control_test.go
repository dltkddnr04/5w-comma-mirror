package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	webrtcmirror "github.com/dltkddnr04/5w-comma-mirror/webrtc"
)

type testMICICtl struct {
	mu             sync.Mutex
	enabled        bool
	status         miciStatus
	sets           int
	pairing        bool
	issued         int
	revokedPairing int
	revokedDevice  string
}

func (c *testMICICtl) Enabled() bool { c.mu.Lock(); defer c.mu.Unlock(); return c.enabled }
func (c *testMICICtl) SetEnabled(enabled bool) error {
	c.mu.Lock()
	c.enabled = enabled
	c.sets++
	c.mu.Unlock()
	return nil
}
func (c *testMICICtl) Status() miciStatus {
	c.mu.Lock()
	defer c.mu.Unlock()
	s := c.status
	s.Enabled = c.enabled
	s.Schema = miciSchema
	s.OK = true
	s.PairingActive = c.pairing
	if s.Devices == nil {
		s.Devices = []webrtcmirror.DeviceInfo{}
	}
	return s
}
func (c *testMICICtl) IssuePairing(target string) (string, int, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.issued++
	c.pairing = true
	c.status.PairingTarget = target
	return "01234567", 120, nil
}
func (c *testMICICtl) RevokePairing() {
	c.mu.Lock()
	c.revokedPairing++
	c.pairing = false
	c.status.PairingTarget = ""
	c.mu.Unlock()
}
func (c *testMICICtl) RevokeDevice(id string) error {
	c.mu.Lock()
	c.revokedDevice = id
	c.mu.Unlock()
	return nil
}
func (c *testMICICtl) SetDeviceLabel(id, label string) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.status.LastError = "label:" + id + ":" + label
	return nil
}
func (c *testMICICtl) SetDeviceScope(id, expectedScope string, expectedRevision uint64, scope string) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.status.LastError = fmt.Sprintf("scope:%s:%s:%d:%s", id, expectedScope, expectedRevision, scope)
	return nil
}

func startMICITestServer(t *testing.T) (*miciControlServer, *testMICICtl) {
	t.Helper()
	dir, err := os.MkdirTemp("/tmp", "mci-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(dir) })
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	fps := 19.8
	age := int64(42)
	ctl := &testMICICtl{enabled: true, status: miciStatus{
		ServiceReady: true, PublisherConnected: true, ActiveViewers: 2,
		Interface: "wlan0", BindAddress: "192.168.0.92:8769",
		FeedIngress: []miciFeedIngress{
			{Feed: "ui", PrimaryIngressFPS: &fps, PrimaryFrameAgeMS: &age},
			{Feed: "wide"}, {Feed: "narrow"},
		},
	}}
	socket := filepath.Join(dir, "mici.sock")
	server, err := listenMICISocket(socket, ctl)
	if errors.Is(err, syscall.EPERM) || strings.Contains(strings.ToLower(fmt.Sprint(err)), "operation not permitted") {
		t.Skip("sandbox denies AF_UNIX bind; Linux CI runs this socket test")
	}
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = server.Close() })
	return server, ctl
}

func miciExchange(t *testing.T, path, request string) miciStatus {
	t.Helper()
	conn, err := net.DialTimeout("unix", path, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(time.Second))
	if _, err := conn.Write([]byte(request + "\n")); err != nil {
		t.Fatal(err)
	}
	line, err := bufio.NewReader(conn).ReadBytes('\n')
	if err != nil {
		t.Fatal(err)
	}
	var response miciStatus
	if err := json.Unmarshal(line, &response); err != nil {
		t.Fatal(err)
	}
	return response
}

func TestMICIStatusTogglePeerCredentialsAndSocketMode(t *testing.T) {
	server, controller := startMICITestServer(t)
	info, err := os.Lstat(server.path)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0600 || !ownedByUID(info, os.Geteuid()) {
		t.Fatalf("unsafe socket mode/owner: %v", info.Mode())
	}
	if uid, err := peerUIDForTest(server.path); err != nil || uid != uint32(os.Geteuid()) {
		t.Fatalf("SO_PEERCRED uid=%d err=%v", uid, err)
	}
	done := make(chan struct{})
	serveDone := make(chan error, 1)
	go func() { serveDone <- server.Serve(done) }()
	status := miciExchange(t, server.path, `{"schema":2,"action":"status"}`)
	if !status.OK || !status.Enabled || !status.ServiceReady || !status.PublisherConnected || status.ActiveViewers != 2 || status.Interface != "wlan0" || status.BindAddress != "192.168.0.92:8769" || len(status.FeedIngress) != 3 || status.FeedIngress[0].Feed != "ui" || status.FeedIngress[1].Feed != "wide" || status.FeedIngress[2].Feed != "narrow" || status.FeedIngress[0].PrimaryIngressFPS == nil || *status.FeedIngress[0].PrimaryIngressFPS != 19.8 || status.FeedIngress[0].PrimaryFrameAgeMS == nil || *status.FeedIngress[0].PrimaryFrameAgeMS != 42 {
		t.Fatalf("unexpected bounded status: %+v", status)
	}
	status = miciExchange(t, server.path, `{"schema":2,"action":"set_enabled","enabled":false}`)
	if !status.OK || status.Enabled || controller.Enabled() {
		t.Fatalf("toggle failed: %+v", status)
	}
	controller.mu.Lock()
	sets := controller.sets
	controller.mu.Unlock()
	if sets != 1 {
		t.Fatalf("set calls=%d, want 1", sets)
	}
	conn, err := net.DialTimeout("unix", server.path, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	_ = conn.SetDeadline(time.Now().Add(time.Second))
	start := time.Now()
	line, err := bufio.NewReader(conn).ReadBytes('\n')
	_ = conn.Close()
	if err != nil {
		t.Fatalf("idle client did not get bounded rejection: %v", err)
	}
	var timeoutResponse miciStatus
	if err := json.Unmarshal(line, &timeoutResponse); err != nil || timeoutResponse.OK || time.Since(start) > time.Second {
		t.Fatalf("idle request was not bounded/rejected: response=%+v elapsed=%v err=%v", timeoutResponse, time.Since(start), err)
	}
	close(done)
	select {
	case err := <-serveDone:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("serve did not stop")
	}
	if _, err := os.Lstat(server.path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("owned socket not removed on close: %v", err)
	}
}

func TestMICIPairingAndDeviceRevocationRequireExactLocalActions(t *testing.T) {
	server, controller := startMICITestServer(t)
	done := make(chan struct{})
	go func() { _ = server.Serve(done) }()
	pair := miciExchange(t, server.path, `{"schema":2,"action":"issue_pairing","target":"gen5w"}`)
	if !pair.OK || pair.PairCode != "01234567" || pair.PairExpiresSeconds != 120 || !pair.PairingActive || pair.PairingTarget != "gen5w" {
		t.Fatalf("one-time code was not returned to local owner: %+v", pair)
	}
	revoked := miciExchange(t, server.path, `{"schema":2,"action":"revoke_pairing"}`)
	if !revoked.OK || revoked.PairingActive || controller.revokedPairing != 1 {
		t.Fatalf("PIN revoke failed: %+v", revoked)
	}
	device := "abcdefghijklmnopqrstuv"
	revoked = miciExchange(t, server.path, `{"schema":2,"action":"revoke_device","device_id":"`+device+`"}`)
	if !revoked.OK || controller.revokedDevice != device {
		t.Fatalf("device revoke failed: %+v", revoked)
	}
	close(done)
	_ = server.Close()
}

func TestMICIRequiresExplicitPairingTarget(t *testing.T) {
	for _, raw := range []string{
		`{"schema":2,"action":"issue_pairing"}`,
		`{"schema":2,"action":"issue_pairing","target":"unknown"}`,
		`{"schema":2,"action":"status","target":"gen5w"}`,
		`{"schema":2,"action":"revoke_pairing","target":"browser"}`,
	} {
		if _, err := readMICIRequest(strings.NewReader(raw + "\n")); err == nil {
			t.Errorf("accepted ambiguous or invalid target request %s", raw)
		}
	}
	request, err := readMICIRequest(strings.NewReader(`{"schema":2,"action":"issue_pairing","target":"gen5w"}` + "\n"))
	if err != nil || request.Target != webrtcmirror.PairingGen5W {
		t.Fatalf("valid Gen5W target rejected: %+v %v", request, err)
	}
}

func peerUIDForTest(path string) (uint32, error) {
	conn, err := net.DialTimeout("unix", path, time.Second)
	if err != nil {
		return 0, err
	}
	defer conn.Close()
	unixConn, ok := conn.(*net.UnixConn)
	if !ok {
		return 0, errors.New("not a unix connection")
	}
	return peerUID(unixConn)
}

func TestMICIRejectsWrongPeerUIDAndMalformedOrOversizedRequests(t *testing.T) {
	server, _ := startMICITestServer(t)
	server.peerUID = func(*net.UnixConn) (uint32, error) { return uint32(os.Geteuid() + 1), nil }
	done := make(chan struct{})
	go func() { _ = server.Serve(done) }()
	response := miciExchange(t, server.path, `{"schema":2,"action":"status"}`)
	if response.OK || response.LastError != "request_rejected" {
		t.Fatalf("wrong UID was not rejected: %+v", response)
	}
	close(done)
	_ = server.Close()

	server, controller := startMICITestServer(t)
	serveDone := make(chan error, 1)
	done = make(chan struct{})
	go func() { serveDone <- server.Serve(done) }()
	bad := []string{
		`{"schema":1,"action":"status"}`,
		`{"schema":2,"action":"status","enabled":true}`,
		`{"schema":2,"action":"set_enabled"}`,
		`{"schema":2,"action":"set_enabled","enabled":"false"}`,
		`{"schema":2,"action":"shutdown"}`,
		`{"schema":2,"action":"status"} {}`,
	}
	for _, request := range bad {
		response := miciExchange(t, server.path, request)
		if response.OK {
			t.Errorf("invalid request accepted: %s", request)
		}
	}
	conn, err := net.DialTimeout("unix", server.path, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	_ = conn.SetDeadline(time.Now().Add(time.Second))
	_, _ = conn.Write([]byte(strings.Repeat("x", miciMaxRequest+1) + "\n"))
	line, err := bufio.NewReader(conn).ReadBytes('\n')
	_ = conn.Close()
	if err != nil {
		t.Fatal(err)
	}
	var oversized miciStatus
	if json.Unmarshal(line, &oversized) != nil || oversized.OK || len(oversized.FeedIngress) != 3 {
		t.Fatalf("oversized request not rejected: %s", line)
	}
	controller.mu.Lock()
	sets := controller.sets
	controller.mu.Unlock()
	if sets != 0 {
		t.Fatal("invalid requests changed media state")
	}
	close(done)
	_ = server.Close()
	select {
	case <-serveDone:
	case <-time.After(time.Second):
		t.Fatal("serve did not stop")
	}
}

func TestMICISocketOnlyRemovesOwnedStaleSocket(t *testing.T) {
	dir, err := os.MkdirTemp("/tmp", "mci-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(dir) })
	_ = os.Chmod(dir, 0700)
	path := filepath.Join(dir, "mici.sock")
	listener, err := net.ListenUnix("unix", &net.UnixAddr{Name: path, Net: "unix"})
	if errors.Is(err, syscall.EPERM) || strings.Contains(strings.ToLower(fmt.Sprint(err)), "operation not permitted") {
		t.Skip("sandbox denies AF_UNIX bind; Linux CI runs this stale-socket test")
	}
	if err != nil {
		t.Fatal(err)
	}
	listener.SetUnlinkOnClose(false)
	_ = listener.Close()
	if err := os.Chmod(path, 0600); err != nil {
		t.Fatal(err)
	}
	if err := removeOwnedStaleSocket(path); err != nil {
		t.Fatalf("owned stale socket not removed: %v", err)
	}
	if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("stale socket remains: %v", err)
	}
	if err := os.WriteFile(path, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := removeOwnedStaleSocket(path); err == nil {
		t.Fatal("regular file at socket path was removed")
	}
	if b, err := os.ReadFile(path); err != nil || string(b) != "keep" {
		t.Fatal("unsafe path was modified")
	}
}

func TestMICIIngressRateAndFreshnessAreIndependentPerFeedProfile(t *testing.T) {
	state := &readinessState{ready: true, publisherConnected: true, interfaceName: "wlan0", bindAddress: "192.168.0.92:8769"}
	base := time.Unix(1_800_000_000, 0)
	if got := state.miciSnapshotAt(base); len(got.feedIngress) != 3 || got.feedIngress[0].PrimaryIngressFPS != nil || got.feedIngress[1].PrimaryFrameAgeMS != nil {
		t.Fatalf("unobserved feed values must remain unknown: %+v", got.feedIngress)
	}
	state.recordEnvelopeAt(webrtcmirror.SourceEnvelope{Feed: "ui", Profile: webrtcmirror.Primary, Kind: "idr"}, base)
	state.recordEnvelopeAt(webrtcmirror.SourceEnvelope{Feed: "ui", Profile: webrtcmirror.Primary, Kind: "p"}, base.Add(100*time.Millisecond))
	state.recordEnvelopeAt(webrtcmirror.SourceEnvelope{Feed: "wide", Profile: webrtcmirror.Secondary, Kind: "idr"}, base)
	state.recordEnvelopeAt(webrtcmirror.SourceEnvelope{Feed: "wide", Profile: webrtcmirror.Secondary, Kind: "p"}, base.Add(200*time.Millisecond))
	state.recordEnvelopeAt(webrtcmirror.SourceEnvelope{Feed: "driver", Profile: webrtcmirror.Primary, Kind: "idr"}, base.Add(250*time.Millisecond))
	state.recordError(errors.New("private token=secret 192.168.0.92"))
	got := state.miciSnapshotAt(base.Add(300 * time.Millisecond))
	ui, wide, narrow := got.feedIngress[0], got.feedIngress[1], got.feedIngress[2]
	if ui.PrimaryIngressFPS == nil || *ui.PrimaryIngressFPS < 9.9 || *ui.PrimaryIngressFPS > 10.1 || ui.PrimaryFrameAgeMS == nil || *ui.PrimaryFrameAgeMS != 200 {
		t.Fatalf("UI primary ingress measurement incorrect: %+v", ui)
	}
	if ui.SecondaryIngressFPS != nil || wide.PrimaryIngressFPS != nil || wide.SecondaryIngressFPS == nil || *wide.SecondaryIngressFPS < 4.9 || *wide.SecondaryIngressFPS > 5.1 {
		t.Fatalf("feed/profile measurements were aggregated or misrouted: UI=%+v Wide=%+v", ui, wide)
	}
	if narrow.PrimaryIngressFPS != nil || narrow.PrimaryFrameAgeMS != nil || narrow.SecondaryIngressFPS != nil || narrow.SecondaryFrameAgeMS != nil {
		t.Fatalf("an unobserved feed was reported as measured: %+v", narrow)
	}
	if got := state.snapshot().FramesPublished; got != 4 {
		t.Fatalf("non-public Driver ingress affected status counters: frames=%d", got)
	}
	if got.lastError == "" || strings.Contains(got.lastError, "secret") || strings.Contains(got.lastError, "192.168") {
		t.Fatalf("status error was not sanitized: %q", got.lastError)
	}
	state.recordEnvelopeAt(webrtcmirror.SourceEnvelope{Feed: "ui", Profile: webrtcmirror.Primary, Kind: "p"}, base.Add(2200*time.Millisecond))
	state.recordEnvelopeAt(webrtcmirror.SourceEnvelope{Feed: "ui", Profile: webrtcmirror.Primary, Kind: "p"}, base.Add(2300*time.Millisecond))
	stale := state.miciSnapshotAt(base.Add(2400 * time.Millisecond)).feedIngress
	if stale[0].PrimaryIngressFPS == nil || stale[0].PrimaryFrameAgeMS == nil || *stale[0].PrimaryFrameAgeMS != 100 {
		t.Fatalf("active UI lane lost its independent fresh rate: %+v", stale[0])
	}
	if stale[1].SecondaryIngressFPS != nil || stale[1].SecondaryFrameAgeMS == nil || *stale[1].SecondaryFrameAgeMS != 2200 {
		t.Fatalf("stopped Wide lane was masked by active UI ingress: %+v", stale[1])
	}
	// A recent last arrival does not make older rate-estimation samples recent.
	sampling := state.miciSnapshotAt(base.Add(4250 * time.Millisecond)).feedIngress[0]
	if sampling.PrimaryIngressFPS != nil || sampling.PrimaryFrameAgeMS == nil || *sampling.PrimaryFrameAgeMS != 1950 {
		t.Fatalf("rate used arrivals outside the snapshot window: %+v", sampling)
	}
	state.recordEnvelopeAt(webrtcmirror.SourceEnvelope{Feed: "narrow", Profile: webrtcmirror.Primary, Kind: "idr"}, base.Add(5*time.Second))
	state.recordEnvelopeAt(webrtcmirror.SourceEnvelope{Feed: "narrow", Profile: webrtcmirror.Primary, Kind: "p"}, base.Add(5001*time.Millisecond))
	burst := state.miciSnapshotAt(base.Add(5001 * time.Millisecond)).feedIngress[2]
	if burst.PrimaryIngressFPS != nil || burst.PrimaryFrameAgeMS == nil || *burst.PrimaryFrameAgeMS != 0 {
		t.Fatalf("an out-of-contract ingress burst must retain age but no reported rate: %+v", burst)
	}
	old := state.miciSnapshotAt(base.Add(25 * time.Hour)).feedIngress[0]
	if old.PrimaryIngressFPS != nil || old.PrimaryFrameAgeMS == nil || *old.PrimaryFrameAgeMS <= 86_400_000 {
		t.Fatalf("day-old source sample must remain stale data, not break the status contract: %+v", old)
	}
}

func TestMICIStatusSerializesObservedPerFeedIngressThroughExistingStatusAPI(t *testing.T) {
	state := &readinessState{ready: true, publisherConnected: true}
	now := time.Now()
	state.recordEnvelopeAt(webrtcmirror.SourceEnvelope{Feed: "ui", Profile: webrtcmirror.Primary, Kind: "idr"}, now.Add(-100*time.Millisecond))
	state.recordEnvelopeAt(webrtcmirror.SourceEnvelope{Feed: "ui", Profile: webrtcmirror.Primary, Kind: "p"}, now)
	state.recordEnvelopeAt(webrtcmirror.SourceEnvelope{Feed: "wide", Profile: webrtcmirror.Secondary, Kind: "idr"}, now)
	status := (&mediaAdmission{state: state}).Status()
	encoded, err := json.Marshal(status)
	if err != nil {
		t.Fatal(err)
	}
	var decoded miciStatus
	if err := json.Unmarshal(encoded, &decoded); err != nil {
		t.Fatal(err)
	}
	if decoded.Schema != miciSchema || len(decoded.FeedIngress) != 3 ||
		decoded.FeedIngress[0].PrimaryIngressFPS == nil || decoded.FeedIngress[0].PrimaryFrameAgeMS == nil ||
		decoded.FeedIngress[1].SecondaryIngressFPS != nil || decoded.FeedIngress[1].SecondaryFrameAgeMS == nil ||
		decoded.FeedIngress[2].PrimaryFrameAgeMS != nil || decoded.FeedIngress[2].SecondaryFrameAgeMS != nil {
		t.Fatalf("status API lost feed/profile observation scope: %+v", decoded)
	}
}

func TestMICIRequestSchemaIsExactAndBounded(t *testing.T) {
	valid := []string{
		`{"schema":2,"action":"status"}` + "\n",
		`{"schema":2,"action":"set_enabled","enabled":false}` + "\n",
		`{"schema":2,"action":"set_enabled","enabled":true}` + "\n",
	}
	for _, input := range valid {
		if _, err := readMICIRequest(strings.NewReader(input)); err != nil {
			t.Errorf("valid request rejected: %v", err)
		}
	}
	invalid := []string{
		`{"schema":1,"action":"status"}` + "\n",
		`{"schema":2,"action":"status","enabled":true}` + "\n",
		`{"schema":2,"action":"set_enabled","enabled":null}` + "\n",
		`{"schema":2,"action":"set_enabled","enabled":1}` + "\n",
		`{"schema":2,"action":"status"}` + "\n{}",
		strings.Repeat("x", miciMaxRequest+1) + "\n",
	}
	for _, input := range invalid {
		if _, err := readMICIRequest(strings.NewReader(input)); err == nil {
			t.Errorf("invalid request accepted: %q", input[:min(len(input), 80)])
		}
	}
}

func TestMediaEnabledStateIsAtomicPrivateAndFailsClosed(t *testing.T) {
	dir, err := os.MkdirTemp("/tmp", "mci-state-")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(dir)
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, "mici.enabled")
	if enabled, err := loadMediaEnabledState(path); err != nil || enabled {
		t.Fatalf("missing state must fail closed: enabled=%t err=%v", enabled, err)
	}
	if err := writeMediaEnabledState(path, true); err != nil {
		t.Fatal(err)
	}
	if enabled, err := loadMediaEnabledState(path); err != nil || !enabled {
		t.Fatalf("explicit enabled state lost: enabled=%t err=%v", enabled, err)
	}
	info, err := os.Lstat(path)
	if err != nil || info.Mode().Perm() != 0600 || !ownedByUID(info, os.Geteuid()) {
		t.Fatalf("unsafe persistent state: info=%v err=%v", info, err)
	}
	if err := writeMediaEnabledState(path, false); err != nil {
		t.Fatal(err)
	}
	if enabled, err := loadMediaEnabledState(path); err != nil || enabled {
		t.Fatalf("explicit disabled state lost: enabled=%t err=%v", enabled, err)
	}
	if err := os.WriteFile(path, []byte(`{"schema":1,"enabled":"yes"}`), 0600); err != nil {
		t.Fatal(err)
	}
	if enabled, err := loadMediaEnabledState(path); err == nil || enabled {
		t.Fatalf("malformed state did not fail closed: enabled=%t err=%v", enabled, err)
	}
	_ = os.Remove(path)
	if err := os.Symlink("/etc/passwd", path); err != nil {
		t.Fatal(err)
	}
	if err := writeMediaEnabledState(path, true); err == nil {
		t.Fatal("state writer accepted a symlink")
	}
}

func TestMediaAdmissionPersistenceFailureDoesNotEnable(t *testing.T) {
	server := &testMediaGate{enabled: true}
	admission := newMediaAdmission(server, &readinessState{}, true, "/no/such/private/dir/mici.enabled")
	if err := admission.SetEnabled(false); err == nil {
		t.Fatal("state write failure was accepted")
	}
	if !admission.Enabled() || !server.enabled {
		t.Fatal("failed persistence changed active admission")
	}
}

func TestMICIDeviceLabelCAScopeProtocolAndTighteningTargetsOnlyRoadSessions(t *testing.T) {
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	registry, err := webrtcmirror.OpenDeviceRegistry(filepath.Join(dir, "devices.json"))
	if err != nil {
		t.Fatal(err)
	}
	device, _, err := registry.Pair(webrtcmirror.PairingBrowser)
	if err != nil {
		t.Fatal(err)
	}
	if err := registry.CompareAndSetScope(device.ID, "ui", 0, "road"); err != nil {
		t.Fatal(err)
	}
	gate := &testMediaGate{}
	admission := &mediaAdmission{devices: registry, server: gate}
	if err := admission.SetDeviceScope(device.ID, "road", 1, "ui"); err != nil {
		t.Fatal(err)
	}
	if gate.closedDevice != device.ID || strings.Join(gate.closedFeeds, ",") != "wide,narrow" {
		t.Fatalf("scope tightening did not target road-only sessions: %+v", gate)
	}
	labelRequest, err := readMICIRequest(strings.NewReader(`{"schema":2,"action":"set_device_label","device_id":"` + device.ID + `","label":"Road tablet"}` + "\n"))
	if err != nil || labelRequest.DeviceID != device.ID || labelRequest.Label != "Road tablet" || labelRequest.Scope != "" {
		t.Fatalf("valid MICI label request rejected: %+v %v", labelRequest, err)
	}
	scopeRequest, err := readMICIRequest(strings.NewReader(`{"schema":2,"action":"set_device_scope","device_id":"` + device.ID + `","expected_scope":"road","expected_revision":1,"scope":"ui"}` + "\n"))
	if err != nil || scopeRequest.ExpectedScope != "road" || scopeRequest.Scope != "ui" || scopeRequest.Label != "" || scopeRequest.ExpectedRevision == nil || *scopeRequest.ExpectedRevision != 1 {
		t.Fatalf("valid MICI CAS scope request rejected: %+v %v", scopeRequest, err)
	}
	if _, err := readMICIRequest(strings.NewReader(`{"schema":2,"action":"set_device_scope","device_id":"` + device.ID + `","expected_scope":"road","expected_revision":1,"scope":"driver"}` + "\n")); err == nil {
		t.Fatal("unsupported scope accepted by MICI parser")
	}
	if _, err := readMICIRequest(strings.NewReader(`{"schema":2,"action":"set_device_scope","device_id":"` + device.ID + `","expected_scope":"ui","scope":"road"}` + "\n")); err == nil {
		t.Fatal("scope compare-and-set accepted missing revision")
	}
}

func TestMICIIndependentDeviceLabelAndRevisionedScopeActions(t *testing.T) {
	server, control := startMICITestServer(t)
	done := make(chan struct{})
	serveDone := make(chan error, 1)
	go func() { serveDone <- server.Serve(done) }()
	t.Cleanup(func() {
		close(done)
		_ = server.Close()
		<-serveDone
	})
	id := "AAAAAAAAAAAAAAAAAAAAAA"
	label := miciExchange(t, server.path,
		`{"schema":2,"action":"set_device_label","device_id":"`+id+`","label":"Console"}`)
	if !label.OK || control.status.LastError != "label:"+id+":Console" {
		t.Fatalf("label action did not route independently: %+v %q", label, control.status.LastError)
	}
	scope := miciExchange(t, server.path,
		`{"schema":2,"action":"set_device_scope","device_id":"`+id+`","expected_scope":"ui","expected_revision":7,"scope":"road"}`)
	if !scope.OK || control.status.LastError != fmt.Sprintf("scope:%s:ui:7:road", id) {
		t.Fatalf("revisioned scope action did not route: %+v %q", scope, control.status.LastError)
	}
	legacy := miciExchange(t, server.path,
		`{"schema":2,"action":"set_device_policy","device_id":"`+id+`","label":"Console","scope":"road"}`)
	if legacy.OK {
		t.Fatal("combined stale-prone policy action remains accepted")
	}
}

func TestMICIProcessStartupWithSocketAndMissingStateStartsDisabled(t *testing.T) {
	server := &testMediaGate{enabled: true}
	state := &readinessState{}
	dir, err := os.MkdirTemp("/tmp", "mci-default-")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(dir)
	_ = os.Chmod(dir, 0700)
	statePath := filepath.Join(dir, "mici.enabled")
	if enabled, err := loadMediaEnabledState(statePath); err != nil || enabled {
		t.Fatalf("unset state did not resolve disabled: %t %v", enabled, err)
	}
	admission := newMediaAdmission(server, state, false, statePath)
	if admission.Enabled() || server.enabled {
		t.Fatal("Mici startup implicitly enabled media")
	}
}

type testMediaGate struct {
	enabled      bool
	active       int
	closedDevice string
	closedFeeds  []string
}

func (g *testMediaGate) SetMediaEnabled(enabled bool) { g.enabled = enabled }
func (g *testMediaGate) ActiveViewers() int           { return g.active }
func (g *testMediaGate) CloseDevicePeers(string)      {}
func (g *testMediaGate) CloseDeviceFeeds(device string, feeds []string) {
	g.closedDevice = device
	g.closedFeeds = append([]string(nil), feeds...)
}
