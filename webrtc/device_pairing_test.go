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
	code, ttl, err := manager.Issue(PairingBrowser)
	if err != nil || !validPIN(code) || ttl != 120 {
		t.Fatalf("issue code: %q %d %v", code, ttl, err)
	}
	peer := netip.MustParseAddr("192.168.1.24")
	if _, _, err := manager.Pair("00000000", peer, registry, PairingBrowser); err == nil {
		t.Fatal("wrong PIN accepted")
	}
	device, credential, err := manager.Pair(code, peer, registry, PairingBrowser)
	if err != nil {
		t.Fatal(err)
	}
	decoded, err := base64.RawURLEncoding.Strict().DecodeString(credential)
	if err != nil || len(decoded) != 32 || !validDeviceID(device.ID) {
		t.Fatal("invalid enrolled credential or device id")
	}
	if _, _, err := manager.Pair(code, peer, registry, PairingBrowser); err == nil {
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
	code, _, err := manager.Issue(PairingBrowser)
	if err != nil {
		t.Fatal(err)
	}
	first := netip.MustParseAddr("192.168.1.20")
	for i := 0; i < maxPinPeerTries; i++ {
		if _, _, err := manager.Pair("99999999", first, registry, PairingBrowser); err == nil {
			t.Fatal("wrong PIN accepted")
		}
	}
	if _, _, err := manager.Pair(code, first, registry, PairingBrowser); err == nil {
		t.Fatal("peer exceeded attempt limit")
	}
	second := netip.MustParseAddr("192.168.1.21")
	for i := maxPinPeerTries; i < maxPinTries; i++ {
		if _, _, err := manager.Pair("99999999", second, registry, PairingBrowser); err == nil {
			t.Fatal("wrong PIN accepted")
		}
	}
	if _, _, err := manager.Pair(code, second, registry, PairingBrowser); err == nil {
		t.Fatal("global attempt limit not enforced")
	}
	manager.Revoke()
	code, _, err = manager.Issue(PairingBrowser)
	if err != nil {
		t.Fatal(err)
	}
	manager.clock = func() time.Time { return time.Now().Add(pinLifetime + time.Second) }
	if _, _, err := manager.Pair(code, second, registry, PairingBrowser); err == nil {
		t.Fatal("expired PIN accepted")
	}
}

func TestMiciPINBindsDistinctGen5WAndBrowserEnrollments(t *testing.T) {
	registry := newTestDeviceRegistry(t)
	manager := NewPairingManager()
	peer := netip.MustParseAddr("192.168.25.43")
	gen5wPIN, _, err := manager.Issue(PairingGen5W)
	if err != nil || manager.ActiveTarget() != PairingGen5W {
		t.Fatalf("issue Gen5W PIN: target=%q err=%v", manager.ActiveTarget(), err)
	}
	if _, _, err := manager.Pair(gen5wPIN, peer, registry, PairingBrowser); err == nil {
		t.Fatal("Gen5W PIN enrolled a browser identity")
	}
	if !manager.Active() || manager.ActiveTarget() != PairingGen5W {
		t.Fatal("wrong-client attempt consumed or retargeted the owner-issued PIN")
	}
	gen5w, gen5wCredential, err := manager.Pair(gen5wPIN, peer, registry, PairingGen5W)
	if err != nil || gen5w.ClientType != PairingGen5W || gen5w.Scope != "ui" {
		t.Fatalf("Gen5W enrollment did not retain its client type and UI-only default: %+v %v", gen5w, err)
	}
	browserPIN, _, err := manager.Issue(PairingBrowser)
	if err != nil || manager.ActiveTarget() != PairingBrowser {
		t.Fatalf("issue browser PIN: target=%q err=%v", manager.ActiveTarget(), err)
	}
	if _, _, err := manager.Pair(browserPIN, peer, registry, PairingGen5W); err == nil {
		t.Fatal("browser PIN enrolled a Gen5W identity")
	}
	browser, browserCredential, err := manager.Pair(browserPIN, peer, registry, PairingBrowser)
	if err != nil || browser.ClientType != PairingBrowser || browser.Scope != "ui" {
		t.Fatalf("browser enrollment did not retain its client type and UI-only default: %+v %v", browser, err)
	}
	if browser.ID == gen5w.ID || browserCredential == gen5wCredential {
		t.Fatal("separate local enrollments reused identity material")
	}
	if revoked, err := registry.Revoke(gen5w.ID); err != nil || !revoked {
		t.Fatalf("Gen5W revoke failed: %v %v", revoked, err)
	}
	if _, ok := registry.Authenticate(gen5wCredential); ok {
		t.Fatal("revoked Gen5W credential still authenticates")
	}
	if id, ok := registry.Authenticate(browserCredential); !ok || id != browser.ID {
		t.Fatal("Gen5W revocation affected the independent browser identity")
	}
}

func TestDeviceRevokeFencesAuthenticationAndRejectsUnsafeRegistry(t *testing.T) {
	registry := newTestDeviceRegistry(t)
	device, credential, err := registry.Pair(PairingBrowser)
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
	first, _, err := registry.Pair(PairingBrowser)
	if err != nil {
		t.Fatal(err)
	}
	second, _, err := registry.Pair(PairingBrowser)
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

func TestDeviceFeedSendsAreConcurrentAndRevokeFencesThem(t *testing.T) {
	registry := newTestDeviceRegistry(t)
	device, _, err := registry.Pair(PairingGen5W)
	if err != nil {
		t.Fatal(err)
	}
	if err := registry.CompareAndSetScope(device.ID, "ui", 0, "road"); err != nil {
		t.Fatal(err)
	}

	wideEntered := make(chan struct{})
	releaseWide := make(chan struct{})
	wideDone := make(chan error, 1)
	go func() {
		active, writeErr := registry.WithActiveFeed(device.ID, "wide", func() error {
			close(wideEntered)
			<-releaseWide
			return nil
		})
		if !active && writeErr == nil {
			writeErr = errors.New("Wide feed was denied")
		}
		wideDone <- writeErr
	}()
	<-wideEntered

	// A blocked Wide track must not serialize the other tracks belonging to
	// the same paired receiver. The road scope is explicit and still excludes
	// the synthetic Driver path.
	for _, feed := range []string{"ui", "narrow"} {
		feed := feed
		done := make(chan error, 1)
		go func() {
			active, writeErr := registry.WithActiveFeed(device.ID, feed, func() error { return nil })
			if !active && writeErr == nil {
				writeErr = errors.New("feed was denied")
			}
			done <- writeErr
		}()
		select {
		case err := <-done:
			if err != nil {
				t.Fatalf("%s send failed: %v", feed, err)
			}
		case <-time.After(time.Second):
			t.Fatalf("slow Wide send blocked independent %s track", feed)
		}
	}
	if active, err := registry.WithActiveFeed(device.ID, "driver", func() error { return nil }); active || err == nil {
		t.Fatal("road permission admitted the synthetic Driver feed")
	}

	revokeDone := make(chan error, 1)
	go func() {
		revoked, revokeErr := registry.Revoke(device.ID)
		if revokeErr == nil && !revoked {
			revokeErr = errors.New("target device was not revoked")
		}
		revokeDone <- revokeErr
	}()
	select {
	case err := <-revokeDone:
		t.Fatalf("revoke crossed an in-flight Wide send: %v", err)
	case <-time.After(25 * time.Millisecond):
	}
	close(releaseWide)
	if err := <-wideDone; err != nil {
		t.Fatal(err)
	}
	if err := <-revokeDone; err != nil {
		t.Fatal(err)
	}
	for _, feed := range []string{"ui", "wide", "narrow"} {
		if active, err := registry.WithActiveFeed(device.ID, feed, func() error { return nil }); active || err == nil {
			t.Fatalf("revoked %s feed crossed the send boundary", feed)
		}
	}
}

func TestDevicePolicyDefaultsPairsToUIAndOwnerCanTightenWithoutAffectingOtherViewer(t *testing.T) {
	registry := newTestDeviceRegistry(t)
	first, _, err := registry.Pair(PairingBrowser)
	if err != nil {
		t.Fatal(err)
	}
	second, _, err := registry.Pair(PairingBrowser)
	if err != nil {
		t.Fatal(err)
	}
	if first.Scope != "ui" || !strings.HasPrefix(first.Label, "Viewer ") {
		t.Fatalf("unsafe or surprising new-device defaults: %+v", first)
	}
	if registry.AllowsFeeds(first.ID, []string{"ui", "wide", "narrow"}) {
		t.Fatal("new viewer unexpectedly received road-feed permission")
	}
	if !registry.AllowsFeeds(first.ID, []string{"ui"}) {
		t.Fatal("UI scope denied the UI feed")
	}
	if err := registry.CompareAndSetScope(first.ID, "ui", 0, "road"); err != nil {
		t.Fatal(err)
	}
	if !registry.AllowsFeeds(first.ID, []string{"ui", "wide", "narrow"}) {
		t.Fatal("owner road scope was not applied")
	}
	if registry.AllowsFeeds(first.ID, []string{"ui", "driver"}) {
		t.Fatal("Driver feed must never be grantable")
	}
	if err := registry.SetLabel(first.ID, "Head Unit"); err != nil {
		t.Fatal(err)
	}
	if err := registry.CompareAndSetScope(first.ID, "road", 2, "ui"); err != nil {
		t.Fatal(err)
	}
	if err := registry.CompareAndSetScope(first.ID, "road", 2, "road"); err == nil {
		t.Fatal("stale scope update unexpectedly succeeded after the scope changed")
	}
	if err := registry.CompareAndSetScope(first.ID, "ui", 0, "road"); err == nil {
		t.Fatal("ABA stale grant confirmation unexpectedly succeeded")
	}
	if registry.AllowsFeeds(first.ID, []string{"ui", "wide"}) {
		t.Fatal("tightened viewer scope still allows road feed")
	}
	if active, err := registry.WithActiveFeed(first.ID, "wide", func() error { return nil }); active || err == nil {
		t.Fatal("tightened scope crossed the active send boundary")
	}
	if !registry.AllowsFeeds(second.ID, []string{"ui"}) {
		t.Fatal("policy change affected unrelated viewer")
	}
	if err := registry.SetLabel(first.ID, "bad\nlabel"); err == nil {
		t.Fatal("control character label accepted")
	}
	if err := registry.CompareAndSetScope(first.ID, "ui", 3, "driver"); err == nil {
		t.Fatal("unsupported scope accepted")
	}
	listed := registry.List()
	found := false
	for _, item := range listed {
		if item.ID == first.ID {
			found = item.Label == "Head Unit" && item.Scope == "ui" && item.PolicyRevision == 3
		}
	}
	if !found {
		t.Fatalf("updated owner policy not visible: %+v", listed)
	}
}

func TestLegacyRegistryWithoutPolicyRetainsEffectivePermissionsWithoutRewrite(t *testing.T) {
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, "devices.json")
	legacy := []byte("{\"schema\":1,\"devices\":[{\"id\":\"AAAAAAAAAAAAAAAAAAAAAA\",\"sha256\":\"" + strings.Repeat("0", 64) + "\",\"created_at\":1}]}\n")
	if err := os.WriteFile(path, legacy, 0600); err != nil {
		t.Fatal(err)
	}
	registry, err := OpenDeviceRegistry(path)
	if err != nil {
		t.Fatal(err)
	}
	listed := registry.List()
	if len(listed) != 1 || listed[0].Scope != "road" || listed[0].Label != "Viewer AAAAAA" {
		t.Fatalf("legacy registration behavior changed: %+v", listed)
	}
	if !registry.AllowsFeeds(listed[0].ID, []string{"ui", "wide", "narrow"}) {
		t.Fatal("legacy registration was silently tightened without migration")
	}
	after, err := os.ReadFile(path)
	if err != nil || string(after) != string(legacy) {
		t.Fatal("opening legacy policy rewrote registry")
	}
}
