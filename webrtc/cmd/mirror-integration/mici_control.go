package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	webrtcmirror "github.com/dltkddnr04/5w-comma-mirror/webrtc"
)

const (
	miciSchema        = 2
	miciEnabledSchema = 1
	miciMaxRequest    = 4096
	miciMaxResponse   = 4096
	miciIOTimeout     = 350 * time.Millisecond
	miciMaxClients    = 4
)

type miciStatus struct {
	Schema             int                       `json:"schema"`
	OK                 bool                      `json:"ok"`
	Enabled            bool                      `json:"enabled"`
	ServiceReady       bool                      `json:"service_ready"`
	PublisherConnected bool                      `json:"publisher_connected"`
	ActiveViewers      int                       `json:"active_viewers"`
	Interface          string                    `json:"interface"`
	BindAddress        string                    `json:"bind_address"`
	FeedIngress        []miciFeedIngress         `json:"feed_ingress"`
	LastError          string                    `json:"last_error"`
	PairingActive      bool                      `json:"pairing_active"`
	PairingTarget      string                    `json:"pairing_target"`
	Devices            []webrtcmirror.DeviceInfo `json:"devices"`
	PairCode           string                    `json:"pair_code"`
	PairExpiresSeconds int                       `json:"pair_expires_seconds"`
}

type miciFeedIngress struct {
	// These are broker-ingress AUs per source profile, not decode/render FPS.
	Feed                string   `json:"feed"`
	PrimaryIngressFPS   *float64 `json:"primary_ingress_fps"`
	PrimaryFrameAgeMS   *int64   `json:"primary_frame_age_ms"`
	SecondaryIngressFPS *float64 `json:"secondary_ingress_fps"`
	SecondaryFrameAgeMS *int64   `json:"secondary_frame_age_ms"`
}

type miciRequest struct {
	Schema           int     `json:"schema"`
	Action           string  `json:"action"`
	Enabled          *bool   `json:"enabled,omitempty"`
	DeviceID         string  `json:"device_id,omitempty"`
	Label            string  `json:"label,omitempty"`
	ExpectedScope    string  `json:"expected_scope,omitempty"`
	ExpectedRevision *uint64 `json:"expected_revision,omitempty"`
	Scope            string  `json:"scope,omitempty"`
	Target           string  `json:"target,omitempty"`
}

type miciEnabledFile struct {
	Schema  int  `json:"schema"`
	Enabled bool `json:"enabled"`
}

func loadMediaEnabledState(path string) (bool, error) {
	if !filepath.IsAbs(path) || len(path) > 200 {
		return false, errors.New("invalid media state path")
	}
	dir, err := os.Lstat(filepath.Dir(path))
	if err != nil || !dir.IsDir() || dir.Mode()&os.ModeSymlink != 0 || !ownedPrivateDir(dir, os.Geteuid()) {
		return false, errors.New("media state directory is not private")
	}
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return false, nil
	}
	if err != nil || !info.Mode().IsRegular() || info.Mode()&os.ModeSymlink != 0 || info.Mode().Perm() != 0600 || !ownedByUID(info, os.Geteuid()) {
		return false, errors.New("media state file is unsafe")
	}
	f, err := os.Open(path)
	if err != nil {
		return false, errors.New("media state file could not be read")
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, 129))
	if err != nil || len(data) > 128 {
		return false, errors.New("media state file is invalid")
	}
	var state miciEnabledFile
	dec := json.NewDecoder(strings.NewReader(string(data)))
	dec.DisallowUnknownFields()
	if dec.Decode(&state) != nil || state.Schema != miciEnabledSchema {
		return false, errors.New("media state file is invalid")
	}
	var extra any
	if err := dec.Decode(&extra); !errors.Is(err, io.EOF) {
		return false, errors.New("media state file is invalid")
	}
	return state.Enabled, nil
}

func writeMediaEnabledState(path string, enabled bool) error {
	if !filepath.IsAbs(path) || len(path) > 200 {
		return errors.New("invalid media state path")
	}
	dirPath := filepath.Dir(path)
	dir, err := os.Lstat(dirPath)
	if err != nil || !dir.IsDir() || dir.Mode()&os.ModeSymlink != 0 || !ownedPrivateDir(dir, os.Geteuid()) {
		return errors.New("media state directory is not private")
	}
	if old, err := os.Lstat(path); err == nil {
		if !old.Mode().IsRegular() || old.Mode()&os.ModeSymlink != 0 || old.Mode().Perm() != 0600 || !ownedByUID(old, os.Geteuid()) {
			return errors.New("media state file is unsafe")
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return errors.New("media state file could not be checked")
	}
	tmp, err := os.CreateTemp(dirPath, ".mici-enabled-*")
	if err != nil {
		return errors.New("media state file could not be created")
	}
	tmpPath := tmp.Name()
	defer os.Remove(tmpPath)
	if err := tmp.Chmod(0600); err != nil {
		_ = tmp.Close()
		return errors.New("media state file could not be secured")
	}
	data, _ := json.Marshal(miciEnabledFile{Schema: miciEnabledSchema, Enabled: enabled})
	data = append(data, '\n')
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return errors.New("media state file could not be written")
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return errors.New("media state file could not be synced")
	}
	if err := tmp.Close(); err != nil {
		return errors.New("media state file could not be closed")
	}
	if err := os.Rename(tmpPath, path); err != nil {
		return errors.New("media state file could not be installed")
	}
	d, err := os.Open(dirPath)
	if err != nil {
		return errors.New("media state directory could not be synced")
	}
	defer d.Close()
	if err := d.Sync(); err != nil {
		return errors.New("media state directory could not be synced")
	}
	return nil
}

type miciController interface {
	Enabled() bool
	SetEnabled(bool) error
	Status() miciStatus
	IssuePairing(string) (string, int, error)
	RevokePairing()
	RevokeDevice(string) error
	SetDeviceLabel(string, string) error
	SetDeviceScope(string, string, uint64, string) error
}

// mediaAdmission is deliberately separate from service lifecycle and hardware
// authorization. It controls only whether an already-approved sender admits
// media. The shared WebRTC server gate closes active peers when disabled.
type mediaAdmission struct {
	mu        sync.RWMutex
	enabled   bool
	server    mediaSessionGate
	state     *readinessState
	statePath string
	devices   *webrtcmirror.DeviceRegistry
	pairing   *webrtcmirror.PairingManager
}

type mediaSessionGate interface {
	SetMediaEnabled(bool)
	ActiveViewers() int
	CloseDevicePeers(string)
	CloseDeviceFeeds(string, []string)
}

func newMediaAdmission(server mediaSessionGate, state *readinessState, initial bool, statePath string) *mediaAdmission {
	if server != nil && !initial {
		server.SetMediaEnabled(false)
	}
	return &mediaAdmission{enabled: initial, server: server, state: state, statePath: statePath}
}

func (m *mediaAdmission) Enabled() bool {
	m.mu.RLock()
	defer m.mu.RUnlock()
	return m.enabled
}

func (m *mediaAdmission) SetEnabled(enabled bool) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.statePath != "" {
		if err := writeMediaEnabledState(m.statePath, enabled); err != nil {
			return err
		}
	}
	changed := m.enabled != enabled
	m.enabled = enabled
	if changed && m.server != nil {
		m.server.SetMediaEnabled(enabled)
	}
	return nil
}

func (m *mediaAdmission) Status() miciStatus {
	status := miciStatus{
		Schema: miciSchema, OK: true, Enabled: m.Enabled(), Devices: []webrtcmirror.DeviceInfo{},
		FeedIngress: emptyMICIIngress(),
	}
	if m.server != nil {
		status.ActiveViewers = m.server.ActiveViewers()
	}
	if m.devices != nil {
		status.Devices = m.devices.List()
	}
	if m.pairing != nil {
		status.PairingActive, status.PairingTarget = m.pairing.Status()
	}
	if m.state != nil {
		observed := m.state.miciSnapshot()
		status.ServiceReady = observed.ready
		status.PublisherConnected = observed.publisherConnected
		status.Interface = observed.interfaceName
		status.BindAddress = observed.bindAddress
		status.FeedIngress = observed.feedIngress
		status.LastError = observed.lastError
	}
	return status
}

func (m *mediaAdmission) IssuePairing(target string) (string, int, error) {
	if m.pairing == nil || m.devices == nil {
		return "", 0, errors.New("pairing is not configured")
	}
	return m.pairing.Issue(target)
}

func (m *mediaAdmission) RevokePairing() {
	if m.pairing != nil {
		m.pairing.Revoke()
	}
}

func (m *mediaAdmission) RevokeDevice(id string) error {
	if m.devices == nil {
		return errors.New("device registry is unavailable")
	}
	revoked, err := m.devices.Revoke(id)
	if err != nil {
		return err
	}
	if revoked && m.server != nil {
		m.server.CloseDevicePeers(id)
	}
	return nil
}

func (m *mediaAdmission) SetDeviceLabel(id, label string) error {
	if m.devices == nil {
		return errors.New("device registry is unavailable")
	}
	return m.devices.SetLabel(id, label)
}

func (m *mediaAdmission) SetDeviceScope(id, expectedScope string, expectedRevision uint64, scope string) error {
	if m.devices == nil {
		return errors.New("device registry is unavailable")
	}
	if err := m.devices.CompareAndSetScope(id, expectedScope, expectedRevision, scope); err != nil {
		return err
	}
	if expectedScope == "road" && scope == "ui" && m.server != nil {
		m.server.CloseDeviceFeeds(id, []string{"wide", "narrow"})
	}
	return nil
}

type miciObserved struct {
	ready              bool
	publisherConnected bool
	interfaceName      string
	bindAddress        string
	feedIngress        []miciFeedIngress
	lastError          string
}

func emptyMICIIngress() []miciFeedIngress {
	return []miciFeedIngress{
		{Feed: "ui"},
		{Feed: "wide"},
		{Feed: "narrow"},
	}
}

// miciControlServer serves only a tiny local control protocol. The directory
// must already be an owner-only directory; it never creates/chowns a parent.
type miciControlServer struct {
	path       string
	controller miciController
	allowedUID uint32
	peerUID    func(*net.UnixConn) (uint32, error)
	listener   *net.UnixListener
	identity   os.FileInfo
	sem        chan struct{}
	closeOnce  sync.Once
}

func listenMICISocket(path string, controller miciController) (*miciControlServer, error) {
	if controller == nil || !filepath.IsAbs(path) || strings.IndexByte(path, 0) >= 0 || len(path) > 100 {
		return nil, errors.New("invalid Mici control socket configuration")
	}
	dir, err := os.Lstat(filepath.Dir(path))
	if err != nil || !dir.IsDir() || dir.Mode()&os.ModeSymlink != 0 || !ownedPrivateDir(dir, os.Geteuid()) {
		return nil, errors.New("Mici control directory must be owner-owned and private")
	}
	if err := removeOwnedStaleSocket(path); err != nil {
		return nil, err
	}
	addr := &net.UnixAddr{Name: path, Net: "unix"}
	listener, err := net.ListenUnix("unix", addr)
	if err != nil {
		return nil, fmt.Errorf("could not bind Mici control socket: %w", err)
	}
	listener.SetUnlinkOnClose(false)
	info, err := os.Lstat(path)
	if err != nil || info.Mode()&os.ModeSocket == 0 || !ownedByUID(info, os.Geteuid()) {
		_ = listener.Close()
		return nil, errors.New("could not verify Mici control socket ownership")
	}
	if err := os.Chmod(path, 0600); err != nil {
		_ = listener.Close()
		removeSocketIfSame(path, info)
		return nil, errors.New("could not secure Mici control socket")
	}
	securedInfo, err := os.Lstat(path)
	if err != nil || !os.SameFile(info, securedInfo) || securedInfo.Mode()&os.ModeSocket == 0 || !ownedByUID(securedInfo, os.Geteuid()) || securedInfo.Mode().Perm() != 0600 {
		_ = listener.Close()
		removeSocketIfSame(path, info)
		return nil, errors.New("Mici control socket ownership or mode check failed")
	}
	return &miciControlServer{path: path, controller: controller, allowedUID: uint32(os.Geteuid()), peerUID: peerUID, listener: listener, identity: securedInfo, sem: make(chan struct{}, miciMaxClients)}, nil
}

func removeSocketIfSame(path string, identity os.FileInfo) {
	current, err := os.Lstat(path)
	if err == nil && os.SameFile(identity, current) && current.Mode()&os.ModeSocket != 0 && ownedByUID(current, os.Geteuid()) {
		_ = os.Remove(path)
	}
}

func ownedPrivateDir(info os.FileInfo, uid int) bool {
	return ownedByUID(info, uid) && info.Mode().Perm()&0077 == 0
}

func ownedByUID(info os.FileInfo, uid int) bool {
	return fileOwnerUID(info) == uid
}

func removeOwnedStaleSocket(path string) error {
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil || info.Mode()&os.ModeSocket == 0 || !ownedByUID(info, os.Geteuid()) || info.Mode().Perm()&0077 != 0 {
		return errors.New("refusing to replace unowned or unsafe Mici socket path")
	}
	conn, dialErr := net.DialTimeout("unix", path, 100*time.Millisecond)
	if dialErr == nil {
		_ = conn.Close()
		return errors.New("Mici control socket is already active")
	}
	current, err := os.Lstat(path)
	if err != nil || !os.SameFile(info, current) {
		return errors.New("Mici socket changed during stale check")
	}
	return os.Remove(path)
}

func (s *miciControlServer) Serve(done <-chan struct{}) error {
	stopped := make(chan struct{})
	defer close(stopped)
	// Accept can return as soon as Close stops the listener, before its
	// socket unlink finishes. Join Close before reporting Serve has stopped.
	defer s.Close()
	go func() {
		select {
		case <-done:
			_ = s.Close()
		case <-stopped:
		}
	}()
	for {
		conn, err := s.listener.AcceptUnix()
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				return nil
			}
			return errors.New("Mici control accept failed")
		}
		select {
		case s.sem <- struct{}{}:
			go func() {
				defer func() { <-s.sem }()
				s.handle(conn)
			}()
		default:
			_ = conn.Close()
		}
	}
}

func (s *miciControlServer) handle(conn *net.UnixConn) {
	defer conn.Close()
	_ = conn.SetReadDeadline(time.Now().Add(miciIOTimeout))
	uid, err := s.peerUID(conn)
	if err != nil || uid != s.allowedUID {
		s.writeResponse(conn, miciStatus{Schema: miciSchema, OK: false, LastError: "request_rejected"})
		return
	}
	request, err := readMICIRequest(conn)
	if err != nil {
		s.writeResponse(conn, miciStatus{Schema: miciSchema, OK: false, LastError: "request_rejected"})
		return
	}
	switch request.Action {
	case "status":
		if request.Enabled != nil {
			s.writeResponse(conn, miciStatus{Schema: miciSchema, OK: false, LastError: "request_rejected"})
			return
		}
		s.writeResponse(conn, s.controller.Status())
	case "set_enabled":
		if request.Enabled == nil || request.DeviceID != "" {
			s.writeResponse(conn, miciStatus{Schema: miciSchema, OK: false, LastError: "request_rejected"})
			return
		}
		if err := s.controller.SetEnabled(*request.Enabled); err != nil {
			status := s.controller.Status()
			status.OK = false
			status.LastError = "state_write_failed"
			s.writeResponse(conn, status)
			return
		}
		s.writeResponse(conn, s.controller.Status())
	case "issue_pairing":
		if request.Enabled != nil || request.DeviceID != "" || !webrtcmirror.ValidPairingTarget(request.Target) {
			s.writeResponse(conn, miciStatus{Schema: miciSchema, OK: false, LastError: "request_rejected"})
			return
		}
		code, ttl, err := s.controller.IssuePairing(request.Target)
		status := s.controller.Status()
		if err != nil {
			status.OK = false
			status.LastError = "pairing_unavailable"
		} else {
			status.PairCode = code
			status.PairExpiresSeconds = ttl
			status.PairingTarget = request.Target
		}
		s.writeResponse(conn, status)
	case "revoke_pairing":
		if request.Enabled != nil || request.DeviceID != "" {
			s.writeResponse(conn, miciStatus{Schema: miciSchema, OK: false, LastError: "request_rejected"})
			return
		}
		s.controller.RevokePairing()
		s.writeResponse(conn, s.controller.Status())
	case "revoke_device":
		if request.Enabled != nil || request.DeviceID == "" {
			s.writeResponse(conn, miciStatus{Schema: miciSchema, OK: false, LastError: "request_rejected"})
			return
		}
		if err := s.controller.RevokeDevice(request.DeviceID); err != nil {
			status := s.controller.Status()
			status.OK = false
			status.LastError = "device_revoke_failed"
			s.writeResponse(conn, status)
			return
		}
		s.writeResponse(conn, s.controller.Status())
	case "set_device_label":
		if request.Enabled != nil || request.DeviceID == "" || request.Label == "" {
			s.writeResponse(conn, miciStatus{Schema: miciSchema, OK: false, LastError: "request_rejected"})
			return
		}
		if err := s.controller.SetDeviceLabel(request.DeviceID, request.Label); err != nil {
			status := s.controller.Status()
			status.OK = false
			status.LastError = "device_label_failed"
			s.writeResponse(conn, status)
			return
		}
		s.writeResponse(conn, s.controller.Status())
	case "set_device_scope":
		if request.Enabled != nil || request.DeviceID == "" || request.ExpectedScope == "" || request.ExpectedRevision == nil || request.Scope == "" {
			s.writeResponse(conn, miciStatus{Schema: miciSchema, OK: false, LastError: "request_rejected"})
			return
		}
		if err := s.controller.SetDeviceScope(request.DeviceID, request.ExpectedScope, *request.ExpectedRevision, request.Scope); err != nil {
			status := s.controller.Status()
			status.OK = false
			status.LastError = "device_scope_changed_or_failed"
			s.writeResponse(conn, status)
			return
		}
		s.writeResponse(conn, s.controller.Status())
	default:
		s.writeResponse(conn, miciStatus{Schema: miciSchema, OK: false, LastError: "request_rejected"})
	}
}

func readMICIRequest(conn io.Reader) (miciRequest, error) {
	var request miciRequest
	reader := bufio.NewReaderSize(conn, miciMaxRequest+1)
	line, err := reader.ReadSlice('\n')
	if err != nil || len(line) > miciMaxRequest || reader.Buffered() != 0 {
		return request, errors.New("invalid Mici request framing")
	}
	decoder := json.NewDecoder(strings.NewReader(string(line[:len(line)-1])))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&request); err != nil || request.Schema != miciSchema ||
		(request.Action != "status" && request.Action != "set_enabled" && request.Action != "issue_pairing" && request.Action != "revoke_pairing" && request.Action != "revoke_device" && request.Action != "set_device_label" && request.Action != "set_device_scope") {
		return miciRequest{}, errors.New("invalid Mici request")
	}
	if (request.Action == "status" && (request.Enabled != nil || request.DeviceID != "" || request.Target != "")) ||
		(request.Action == "set_enabled" && (request.Enabled == nil || request.DeviceID != "")) ||
		(request.Action == "revoke_device" && request.DeviceID == "") ||
		(request.Action != "revoke_device" && request.Action != "set_device_label" && request.Action != "set_device_scope" && request.DeviceID != "") ||
		(request.Action == "set_device_label" && (len(request.Label) > 24 || request.Scope != "" || request.ExpectedScope != "" || request.ExpectedRevision != nil)) ||
		(request.Action == "set_device_scope" && (request.Label != "" || (request.Scope != "ui" && request.Scope != "road") || (request.ExpectedScope != "ui" && request.ExpectedScope != "road") || request.ExpectedRevision == nil)) ||
		(request.Action != "set_device_label" && request.Action != "set_device_scope" && (request.Label != "" || request.Scope != "" || request.ExpectedScope != "" || request.ExpectedRevision != nil)) ||
		(request.Action == "issue_pairing" && (request.Enabled != nil || !webrtcmirror.ValidPairingTarget(request.Target))) ||
		(request.Action == "revoke_pairing" && (request.Enabled != nil || request.Target != "")) ||
		(request.Action != "issue_pairing" && request.Action != "revoke_pairing" && request.Target != "") {
		return miciRequest{}, errors.New("invalid Mici request fields")
	}
	var extra any
	if err := decoder.Decode(&extra); !errors.Is(err, io.EOF) {
		return miciRequest{}, errors.New("trailing Mici request data")
	}
	return request, nil
}

func (s *miciControlServer) writeResponse(conn *net.UnixConn, response miciStatus) {
	_ = conn.SetWriteDeadline(time.Now().Add(miciIOTimeout))
	if response.Devices == nil {
		response.Devices = []webrtcmirror.DeviceInfo{}
	}
	if response.FeedIngress == nil {
		response.FeedIngress = emptyMICIIngress()
	}
	data, err := json.Marshal(response)
	if err != nil || len(data)+1 > miciMaxResponse {
		fallback := miciStatus{
			Schema: miciSchema, OK: false, LastError: "response_error",
			Devices: []webrtcmirror.DeviceInfo{}, FeedIngress: emptyMICIIngress(),
		}
		data, _ = json.Marshal(fallback)
	}
	data = append(data, '\n')
	_, _ = conn.Write(data)
}

func (s *miciControlServer) Close() error {
	var closeErr error
	s.closeOnce.Do(func() {
		_ = s.listener.Close()
		current, err := os.Lstat(s.path)
		if err == nil && os.SameFile(s.identity, current) && current.Mode()&os.ModeSocket != 0 && ownedByUID(current, os.Geteuid()) {
			closeErr = os.Remove(s.path)
		} else if err != nil && !errors.Is(err, os.ErrNotExist) {
			closeErr = err
		}
	})
	return closeErr
}
