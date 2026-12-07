package webrtcmirror

import (
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/big"
	"net/netip"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	maxPairedDevices = 16
	maxPairPeers     = 128
	maxPinPeerTries  = 5
	maxPinTries      = 20
	pinLifetime      = 120 * time.Second
	maxRegistryBytes = 16 * 1024
)

// A MICI-issued PIN is bound to exactly one client class.
const (
	PairingBrowser = "browser"
	PairingGen5W   = "gen5w"
	PairingLegacy  = "unclassified"
)

type pairedDevice struct {
	ID         string `json:"id"`
	Hash       string `json:"sha256"`
	CreatedAt  int64  `json:"created_at"`
	Label      string `json:"label,omitempty"`
	Scope      string `json:"scope,omitempty"`
	Revision   uint64 `json:"policy_revision,omitempty"`
	ClientType string `json:"client_type,omitempty"`
}

type deviceRegistryDocument struct {
	Schema  int            `json:"schema"`
	Devices []pairedDevice `json:"devices"`
}

type DeviceInfo struct {
	ID             string `json:"id"`
	CreatedAt      int64  `json:"created_at"`
	Label          string `json:"label"`
	Scope          string `json:"scope"`
	PolicyRevision uint64 `json:"policy_revision"`
	ClientType     string `json:"client_type"`
}

// DeviceRegistry stores only SHA-256 hashes of random 256-bit bearer secrets.
// Its parent must be an already-existing service-private directory.
type DeviceRegistry struct {
	mu      sync.Mutex
	path    string
	devices map[string]pairedDevice
	auth    map[string]*deviceAuthorization
}

type deviceAuthorization struct {
	// Sends on separate feed tracks for one paired viewer are independent.
	// A read lock preserves the revoke/scope-change fence while allowing those
	// writes to proceed concurrently; a Mutex here serialized every track.
	mu     sync.RWMutex
	active bool
	scope  string
}

func OpenDeviceRegistry(path string) (*DeviceRegistry, error) {
	if !filepath.IsAbs(path) || len(path) > 200 {
		return nil, errors.New("invalid device registry path")
	}
	parent, err := os.Lstat(filepath.Dir(path))
	if err != nil || !parent.IsDir() || parent.Mode()&os.ModeSymlink != 0 ||
		parent.Mode().Perm()&0077 != 0 || !ownedByCurrentUser(parent) {
		return nil, errors.New("device registry directory is not owner-private")
	}
	r := &DeviceRegistry{path: path, devices: make(map[string]pairedDevice), auth: make(map[string]*deviceAuthorization)}
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return r, nil
	}
	if err != nil || !info.Mode().IsRegular() || info.Mode()&os.ModeSymlink != 0 ||
		info.Mode().Perm() != 0600 || !ownedByCurrentUser(info) {
		return nil, errors.New("device registry file is unsafe")
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, errors.New("device registry could not be opened")
	}
	defer file.Close()
	opened, err := file.Stat()
	if err != nil || !os.SameFile(info, opened) || opened.Size() > maxRegistryBytes {
		return nil, errors.New("device registry file is unsafe")
	}
	data, err := io.ReadAll(io.LimitReader(file, maxRegistryBytes+1))
	if err != nil || len(data) > maxRegistryBytes || len(data) == 0 || data[len(data)-1] != '\n' {
		return nil, errors.New("device registry file is invalid")
	}
	var document deviceRegistryDocument
	decoder := json.NewDecoder(strings.NewReader(string(data)))
	decoder.DisallowUnknownFields()
	if decoder.Decode(&document) != nil || document.Schema != 1 || len(document.Devices) > maxPairedDevices {
		return nil, errors.New("device registry schema is invalid")
	}
	var extra any
	if err := decoder.Decode(&extra); !errors.Is(err, io.EOF) {
		return nil, errors.New("device registry has trailing data")
	}
	canonical, _ := json.Marshal(document)
	canonical = append(canonical, '\n')
	if subtle.ConstantTimeCompare(canonical, data) != 1 {
		return nil, errors.New("device registry encoding is not canonical")
	}
	for _, device := range document.Devices {
		if !validDeviceID(device.ID) || !validDigestHex(device.Hash) || device.CreatedAt <= 0 {
			return nil, errors.New("device registry entry is invalid")
		}
		if _, exists := r.devices[device.ID]; exists {
			return nil, errors.New("device registry contains duplicate ids")
		}
		if device.Label != "" && !validDeviceLabel(device.Label) {
			return nil, errors.New("device registry label is invalid")
		}
		if device.Scope != "" && !validDeviceScope(device.Scope) {
			return nil, errors.New("device registry scope is invalid")
		}
		if device.ClientType != "" && !validPairingTarget(device.ClientType) {
			return nil, errors.New("device registry client type is invalid")
		}
		r.devices[device.ID] = device
		r.auth[device.ID] = &deviceAuthorization{active: true, scope: effectiveDeviceScope(device.Scope)}
	}
	return r, nil
}

func ownedByCurrentUser(info os.FileInfo) bool {
	stat, ok := info.Sys().(*syscall.Stat_t)
	return ok && int(stat.Uid) == os.Geteuid()
}

func validDeviceID(id string) bool {
	decoded, err := base64.RawURLEncoding.Strict().DecodeString(id)
	return err == nil && len(decoded) == 16 && base64.RawURLEncoding.EncodeToString(decoded) == id
}

func validDigestHex(value string) bool {
	decoded, err := hex.DecodeString(value)
	return err == nil && len(decoded) == sha256.Size && hex.EncodeToString(decoded) == value
}

// Device labels are intentionally small and plain: MICI renders them as text,
// while restricted characters keep terminal/control escapes out of diagnostics.
func validDeviceLabel(value string) bool {
	if len(value) < 1 || len(value) > 24 || strings.TrimSpace(value) != value {
		return false
	}
	for _, r := range value {
		if !(r >= 'A' && r <= 'Z' || r >= 'a' && r <= 'z' || r >= '0' && r <= '9' ||
			r == ' ' || r == '-' || r == '_' || r == '.') {
			return false
		}
	}
	return true
}

func validDeviceScope(scope string) bool { return scope == "ui" || scope == "road" }

func validPairingTarget(target string) bool {
	return target == PairingBrowser || target == PairingGen5W
}

// ValidPairingTarget accepts only client classes backed by a local MICI PIN.
func ValidPairingTarget(target string) bool { return validPairingTarget(target) }

// Registrations created before per-device scopes could receive road views.
// Preserve their effective permission without rewriting the registry.
func effectiveDeviceScope(scope string) string {
	if scope == "" {
		return "road"
	}
	return scope
}

func defaultDeviceLabel(id string) string {
	if len(id) > 6 {
		id = id[:6]
	}
	return "Viewer " + id
}

func deviceInfo(device pairedDevice) DeviceInfo {
	label := device.Label
	if label == "" {
		label = defaultDeviceLabel(device.ID)
	}
	clientType := device.ClientType
	if clientType == "" {
		clientType = PairingLegacy
	}
	return DeviceInfo{ID: device.ID, CreatedAt: device.CreatedAt, Label: label,
		Scope: effectiveDeviceScope(device.Scope), PolicyRevision: device.Revision, ClientType: clientType}
}

func (r *DeviceRegistry) persistLocked(next map[string]pairedDevice) error {
	devices := make([]pairedDevice, 0, len(next))
	for _, device := range next {
		devices = append(devices, device)
	}
	sort.Slice(devices, func(i, j int) bool { return devices[i].ID < devices[j].ID })
	data, err := json.Marshal(deviceRegistryDocument{Schema: 1, Devices: devices})
	if err != nil || len(data)+1 > maxRegistryBytes {
		return errors.New("device registry exceeds its limit")
	}
	data = append(data, '\n')
	dir := filepath.Dir(r.path)
	tmp, err := os.CreateTemp(dir, ".devices-*")
	if err != nil {
		return errors.New("device registry temporary file could not be created")
	}
	tmpPath := tmp.Name()
	defer os.Remove(tmpPath)
	if err := tmp.Chmod(0600); err != nil {
		_ = tmp.Close()
		return errors.New("device registry temporary file could not be secured")
	}
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return errors.New("device registry could not be written")
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return errors.New("device registry could not be synced")
	}
	if err := tmp.Close(); err != nil {
		return errors.New("device registry could not be closed")
	}
	if err := os.Rename(tmpPath, r.path); err != nil {
		return errors.New("device registry could not be installed")
	}
	directory, err := os.Open(dir)
	if err != nil {
		return errors.New("device registry directory could not be synced")
	}
	defer directory.Close()
	if err := directory.Sync(); err != nil {
		return errors.New("device registry directory could not be synced")
	}
	r.devices = next
	return nil
}

func (r *DeviceRegistry) Pair(clientType string) (DeviceInfo, string, error) {
	if !validPairingTarget(clientType) {
		return DeviceInfo{}, "", errors.New("pairing target is invalid")
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if len(r.devices) >= maxPairedDevices {
		return DeviceInfo{}, "", errors.New("device registry is full")
	}
	secret := make([]byte, 32)
	if _, err := rand.Read(secret); err != nil {
		return DeviceInfo{}, "", errors.New("device credential generation failed")
	}
	idBytes := make([]byte, 16)
	if _, err := rand.Read(idBytes); err != nil {
		return DeviceInfo{}, "", errors.New("device id generation failed")
	}
	id := base64.RawURLEncoding.EncodeToString(idBytes)
	digest := sha256.Sum256(secret)
	device := pairedDevice{ID: id, Hash: hex.EncodeToString(digest[:]), CreatedAt: time.Now().Unix(), Scope: "ui", ClientType: clientType}
	next := make(map[string]pairedDevice, len(r.devices)+1)
	for key, value := range r.devices {
		next[key] = value
	}
	next[id] = device
	if err := r.persistLocked(next); err != nil {
		return DeviceInfo{}, "", err
	}
	r.auth[id] = &deviceAuthorization{active: true, scope: "ui"}
	return deviceInfo(device), base64.RawURLEncoding.EncodeToString(secret), nil
}

func (r *DeviceRegistry) Authenticate(token string) (string, bool) {
	decoded, err := base64.RawURLEncoding.Strict().DecodeString(token)
	if err != nil || len(decoded) != sha256.Size || base64.RawURLEncoding.EncodeToString(decoded) != token {
		return "", false
	}
	digest := sha256.Sum256(decoded)
	encoded := hex.EncodeToString(digest[:])
	r.mu.Lock()
	defer r.mu.Unlock()
	for id, device := range r.devices {
		if subtle.ConstantTimeCompare([]byte(encoded), []byte(device.Hash)) == 1 {
			return id, true
		}
	}
	return "", false
}

func (r *DeviceRegistry) Has(id string) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	_, exists := r.devices[id]
	return exists
}

// WithActive serializes only this device's media-send boundary with revoke.
// Unrelated viewers never wait on a global registry lock during RTP writes.
func (r *DeviceRegistry) WithActive(id string, fn func() error) (bool, error) {
	return r.WithActiveFeed(id, "ui", fn)
}

// WithActiveFeed rechecks the revocable device policy at the actual send
// boundary. Road scope includes only the two public forward camera feeds.
func (r *DeviceRegistry) WithActiveFeed(id, feed string, fn func() error) (bool, error) {
	r.mu.Lock()
	authorization := r.auth[id]
	_, exists := r.devices[id]
	r.mu.Unlock()
	if !exists || authorization == nil {
		return false, errors.New("device authorization revoked")
	}
	authorization.mu.RLock()
	defer authorization.mu.RUnlock()
	if !authorization.active {
		return false, errors.New("device authorization revoked")
	}
	if !deviceScopeAllows(authorization.scope, feed) {
		return false, errors.New("device feed permission denied")
	}
	return true, fn()
}

func deviceScopeAllows(scope, feed string) bool {
	if feed == "ui" {
		return true
	}
	return scope == "road" && (feed == "wide" || feed == "narrow")
}

// AllowsFeeds is the offer-admission policy check. Scope can only be changed
// through the owner-local MICI control socket, never through an offer field.
func (r *DeviceRegistry) AllowsFeeds(id string, feeds []string) bool {
	r.mu.Lock()
	authorization := r.auth[id]
	_, exists := r.devices[id]
	r.mu.Unlock()
	if !exists || authorization == nil {
		return false
	}
	authorization.mu.RLock()
	defer authorization.mu.RUnlock()
	if !authorization.active {
		return false
	}
	for _, feed := range feeds {
		if !deviceScopeAllows(authorization.scope, feed) {
			return false
		}
	}
	return true
}

func (r *DeviceRegistry) updateOwnerField(id string, update func(*pairedDevice) error) error {
	if !validDeviceID(id) {
		return errors.New("invalid device id")
	}
	r.mu.Lock()
	authorization := r.auth[id]
	device, exists := r.devices[id]
	r.mu.Unlock()
	if !exists || authorization == nil {
		return errors.New("device is not registered")
	}
	authorization.mu.Lock()
	defer authorization.mu.Unlock()
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.auth[id] != authorization || !authorization.active {
		return errors.New("device is not registered")
	}
	device = r.devices[id]
	if err := update(&device); err != nil {
		return err
	}
	if device.Revision == ^uint64(0) {
		return errors.New("device policy revision exhausted")
	}
	device.Revision++
	next := make(map[string]pairedDevice, len(r.devices))
	for key, value := range r.devices {
		next[key] = value
	}
	next[id] = device
	if err := r.persistLocked(next); err != nil {
		return err
	}
	authorization.scope = effectiveDeviceScope(device.Scope)
	return nil
}

// SetLabel changes only the display label, so delayed label dialogs cannot
// restore an old access scope.
func (r *DeviceRegistry) SetLabel(id, label string) error {
	if !validDeviceLabel(label) {
		return errors.New("invalid device label")
	}
	return r.updateOwnerField(id, func(device *pairedDevice) error { device.Label = label; return nil })
}

// CompareAndSetScope applies an owner-selected permission transition only if
// the current effective scope still matches the dialog's observed value.
func (r *DeviceRegistry) CompareAndSetScope(id, expectedScope string, expectedRevision uint64, newScope string) error {
	if !validDeviceScope(expectedScope) || !validDeviceScope(newScope) {
		return errors.New("invalid device scope")
	}
	return r.updateOwnerField(id, func(device *pairedDevice) error {
		current := effectiveDeviceScope(device.Scope)
		if current != expectedScope || device.Revision != expectedRevision {
			return errors.New("device scope changed; refresh MICI state")
		}
		device.Scope = newScope
		return nil
	})
}

func (r *DeviceRegistry) List() []DeviceInfo {
	r.mu.Lock()
	defer r.mu.Unlock()
	result := make([]DeviceInfo, 0, len(r.devices))
	for _, device := range r.devices {
		result = append(result, deviceInfo(device))
	}
	sort.Slice(result, func(i, j int) bool { return result[i].ID < result[j].ID })
	return result
}

func (r *DeviceRegistry) Revoke(id string) (bool, error) {
	if !validDeviceID(id) {
		return false, errors.New("invalid device id")
	}
	r.mu.Lock()
	authorization := r.auth[id]
	_, exists := r.devices[id]
	r.mu.Unlock()
	if !exists || authorization == nil {
		return false, nil
	}
	authorization.mu.Lock()
	defer authorization.mu.Unlock()
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.auth[id] != authorization {
		return false, nil
	}
	if _, exists := r.devices[id]; !exists {
		return false, nil
	}
	next := make(map[string]pairedDevice, len(r.devices)-1)
	for key, value := range r.devices {
		if key != id {
			next[key] = value
		}
	}
	if err := r.persistLocked(next); err != nil {
		return false, err
	}
	authorization.active = false
	delete(r.auth, id)
	return true, nil
}

type pinLease struct {
	code      string
	target    string
	expires   time.Time
	attempts  int
	peerTries map[string]int
}

type PairingManager struct {
	mu     sync.Mutex
	code   *pinLease
	clock  func() time.Time
	peers  map[string]int
	closed bool
}

func NewPairingManager() *PairingManager {
	return &PairingManager{clock: time.Now, peers: make(map[string]int)}
}

func (p *PairingManager) Issue(target string) (string, int, error) {
	if !validPairingTarget(target) {
		return "", 0, errors.New("pairing target is invalid")
	}
	limit := big.NewInt(100000000)
	n, err := rand.Int(rand.Reader, limit)
	if err != nil {
		return "", 0, errors.New("pairing code generation failed")
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closed {
		return "", 0, errors.New("pairing is unavailable")
	}
	code := fmt.Sprintf("%08d", n.Int64())
	p.code = &pinLease{code: code, target: target, expires: p.clock().Add(pinLifetime), peerTries: make(map[string]int)}
	p.peers = make(map[string]int)
	return code, int(pinLifetime / time.Second), nil
}

func (p *PairingManager) Revoke() {
	p.mu.Lock()
	p.code = nil
	p.peers = make(map[string]int)
	p.mu.Unlock()
}

func (p *PairingManager) Active() bool {
	active, _ := p.Status()
	return active
}

// Status returns an internally consistent active state and target for MICI.
func (p *PairingManager) Status() (bool, string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	active := p.code != nil && p.clock().Before(p.code.expires) && p.code.attempts < maxPinTries
	if !active {
		return false, ""
	}
	return true, p.code.target
}

func (p *PairingManager) ActiveTarget() string {
	_, target := p.Status()
	return target
}

func (p *PairingManager) Pair(code string, peer netip.Addr, registry *DeviceRegistry, target string) (DeviceInfo, string, error) {
	if registry == nil || !peer.IsValid() || !peer.Is4() || !validPIN(code) || !validPairingTarget(target) {
		return DeviceInfo{}, "", errors.New("pairing rejected")
	}
	peerKey := peer.String()
	p.mu.Lock()
	lease := p.code
	if p.closed || lease == nil || !p.clock().Before(lease.expires) || lease.attempts >= maxPinTries ||
		len(p.peers) >= maxPairPeers && p.peers[peerKey] == 0 || p.peers[peerKey] >= maxPinPeerTries {
		p.mu.Unlock()
		return DeviceInfo{}, "", errors.New("pairing rejected")
	}
	lease.attempts++
	lease.peerTries[peerKey]++
	p.peers[peerKey]++
	if subtle.ConstantTimeCompare([]byte(code), []byte(lease.code)) != 1 || lease.target != target {
		p.mu.Unlock()
		return DeviceInfo{}, "", errors.New("pairing rejected")
	}
	p.code = nil // A successful code is consumed before registry work.
	p.mu.Unlock()
	device, credential, err := registry.Pair(target)
	if err != nil {
		return DeviceInfo{}, "", errors.New("pairing rejected")
	}
	return device, credential, nil
}

func validPIN(value string) bool {
	if len(value) != 8 {
		return false
	}
	for _, char := range value {
		if char < '0' || char > '9' {
			return false
		}
	}
	return true
}
