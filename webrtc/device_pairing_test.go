package webrtcmirror

import (
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func newTestDeviceRegistry(t *testing.T) *DeviceRegistry {
	t.Helper()
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	registry, err := OpenDeviceRegistry(filepath.Join(dir, "mici.devices"))
	if err != nil {
		t.Fatal(err)
	}
	return registry
}

func TestPairingIssuesSingleUseShortLivedPINAndHashOnlyCredential(t *testing.T) {
	registry := newTestDeviceRegistry(t)
	manager := NewPairingManager()
	code, ttl, err := manager.Issue()
	if err != nil || !validPIN(code) || ttl != 120 {
		t.Fatalf("issue code: %q %d %v", code, ttl, err)
	}
	peer := netip.MustParseAddr("192.168.1.24")
	if _, _, err := manager.Pair("00000000", peer, registry); err == nil {
		t.Fatal("wrong PIN accepted")
	}
	device, credential, err := manager.Pair(code, peer, registry)
	if err != nil {
		t.Fatal(err)
	}
	decoded, err := base64.RawURLEncoding.Strict().DecodeString(credential)
	if err != nil || len(decoded) != 32 || !validDeviceID(device.ID) {
		t.Fatal("invalid enrolled credential or device id")
	}
	if _, _, err := manager.Pair(code, peer, registry); err == nil {
		t.Fatal("PIN was reusable")
	}
	if id, ok := registry.Authenticate(credential); !ok || id != device.ID {
		t.Fatal("new credential did not authenticate")
	}
	data, err := os.ReadFile(registry.path)
	if err != nil {
		t.Fatal(err)
	}
	digest := sha256.Sum256(decoded)
	if strings.Contains(string(data), credential) || !strings.Contains(string(data), hex.EncodeToString(digest[:])) {
		t.Fatal("registry must persist only the credential hash")
	}
	mode, err := os.Stat(registry.path)
	if err != nil || mode.Mode().Perm() != 0600 {
		t.Fatal("registry file mode is not 0600")
	}
	reloaded, err := OpenDeviceRegistry(registry.path)
	if err != nil {
		t.Fatal(err)
	}
	if id, ok := reloaded.Authenticate(credential); !ok || id != device.ID {
		t.Fatal("credential did not survive a reload")
	}
}

func TestPairingBoundsPeerAndGlobalAttemptsAndExpires(t *testing.T) {
	registry := newTestDeviceRegistry(t)
	manager := NewPairingManager()
	code, _, err := manager.Issue()
	if err != nil {
		t.Fatal(err)
	}
	first := netip.MustParseAddr("192.168.1.20")
	for i := 0; i < maxPinPeerTries; i++ {
		if _, _, err := manager.Pair("99999999", first, registry); err == nil {
			t.Fatal("wrong PIN accepted")
		}
	}
	if _, _, err := manager.Pair(code, first, registry); err == nil {
		t.Fatal("peer exceeded attempt limit")
	}
	second := netip.MustParseAddr("192.168.1.21")
	for i := maxPinPeerTries; i < maxPinTries; i++ {
		if _, _, err := manager.Pair("99999999", second, registry); err == nil {
			t.Fatal("wrong PIN accepted")
		}
	}
	if _, _, err := manager.Pair(code, second, registry); err == nil {
		t.Fatal("global attempt limit not enforced")
	}
	manager.Revoke()
	code, _, err = manager.Issue()
	if err != nil {
		t.Fatal(err)
	}
	manager.clock = func() time.Time { return time.Now().Add(pinLifetime + time.Second) }
	if _, _, err := manager.Pair(code, second, registry); err == nil {
		t.Fatal("expired PIN accepted")
	}
}

func TestDeviceRevokeFencesAuthenticationAndRejectsUnsafeRegistry(t *testing.T) {
	registry := newTestDeviceRegistry(t)
	device, credential, err := registry.Pair()
	if err != nil {
		t.Fatal(err)
	}
	var writes int
	active, err := registry.WithActive(device.ID, func() error { writes++; return nil })
	if err != nil || !active || writes != 1 {
		t.Fatal("active device send boundary failed")
	}
	revoked, err := registry.Revoke(device.ID)
	if err != nil || !revoked {
		t.Fatal("device revoke failed")
	}
	if _, ok := registry.Authenticate(credential); ok {
		t.Fatal("revoked credential still authenticates")
	}
	active, err = registry.WithActive(device.ID, func() error { writes++; return nil })
	if active || err == nil || writes != 1 {
		t.Fatal("revoked device crossed send boundary")
	}
	if again, err := registry.Revoke(device.ID); err != nil || again {
		t.Fatal("revoke should be idempotent")
	}

	path := filepath.Join(filepath.Dir(registry.path), "unsafe.json")
	if err := os.WriteFile(path, []byte(`{"schema":1,"devices":[]}`), 0644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(path, 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := OpenDeviceRegistry(path); err == nil {
		t.Fatal("unsafe registry permissions accepted")
	}
}

func TestDeviceSendLockIsPerViewerAndRevokeDrainsOnlyTargetViewer(t *testing.T) {
	registry := newTestDeviceRegistry(t)
	first, _, err := registry.Pair()
	if err != nil {
		t.Fatal(err)
	}
	second, _, err := registry.Pair()
	if err != nil {
		t.Fatal(err)
	}
	entered, release := make(chan struct{}), make(chan struct{})
	writeDone := make(chan error, 1)
	go func() {
		_, writeErr := registry.WithActive(first.ID, func() error {
			close(entered)
			<-release
			return nil
		})
		writeDone <- writeErr
	}()
	<-entered
	otherDone := make(chan error, 1)
	go func() {
		active, writeErr := registry.WithActive(second.ID, func() error { return nil })
		if !active && writeErr == nil {
			writeErr = errors.New("unrelated viewer was denied")
		}
		otherDone <- writeErr
	}()
	select {
	case err := <-otherDone:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("one viewer's send blocked another viewer")
	}
	revokeDone := make(chan error, 1)
	go func() {
		revoked, revokeErr := registry.Revoke(first.ID)
		if revokeErr == nil && !revoked {
			revokeErr = errors.New("target viewer was not revoked")
		}
		revokeDone <- revokeErr
	}()
	select {
	case err := <-revokeDone:
		t.Fatalf("revoke returned during an in-flight target send: %v", err)
	case <-time.After(25 * time.Millisecond):
	}
	close(release)
	if err := <-writeDone; err != nil {
		t.Fatal(err)
	}
	if err := <-revokeDone; err != nil {
		t.Fatal(err)
	}
	if active, err := registry.WithActive(first.ID, func() error { return nil }); active || err == nil {
		t.Fatal("revoked viewer crossed the send boundary")
	}
	if active, err := registry.WithActive(second.ID, func() error { return nil }); !active || err != nil {
		t.Fatal("revocation affected an unrelated viewer")
	}
}
