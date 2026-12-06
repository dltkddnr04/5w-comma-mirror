from pathlib import Path
import re
import os
from tempfile import TemporaryDirectory
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
JNI_WORKFLOW = ROOT / ".github/workflows/webrtc-jni-validation.yml"
RELEASE_WORKFLOW = ROOT / ".github/workflows/webrtc-candidate.yml"


class WebRtcCiRepairTests(unittest.TestCase):
    def test_android_sdk_setup_precedes_all_sdk_consumers_and_is_pinned(self):
        workflow = JNI_WORKFLOW.read_text(encoding="utf-8")
        setup = "android-actions/setup-android@be39fa834029ff78f1a44aa3bb0819b8fc2bd8fd"
        self.assertEqual(workflow.count(setup), 4)
        self.assertEqual(workflow.count("          packages: 'platforms;android-35 build-tools;35.0.0"), 3)
        self.assertIn("build-tools;35.0.0 ndk;25.2.9519653'", workflow)
        for job_name in ("diagnostic", "host-acceptance", "product-ui-smoke", "product-candidate"):
            start = workflow.index(f"  {job_name}:")
            end_match = re.search(r"(?m)^  [a-z][a-z-]+:", workflow[start + 1:])
            end = start + 1 + end_match.start() if end_match else len(workflow)
            block = workflow[start:end]
            if "sdkmanager" in block or "apkanalyzer" in block:
                self.assertIn(setup, block)
                self.assertIn("packages:", block)
        self.assertIn("ndk;25.2.9519653", workflow)
        self.assertIn('--apkanalyzer "$(command -v apkanalyzer)"', workflow)

    def test_linux_uses_bash_for_bash_only_discovery_rehearsal(self):
        workflow = JNI_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("run: bash android/host-tests/run-discovery-test.sh", workflow)
        self.assertNotIn("run: sh android/host-tests/run-discovery-test.sh", workflow)
        self.assertIn("JNI SDK preflight:", workflow)

    def test_jni_script_parses_both_valid_abis_before_toolchain_preflight(self):
        script = ROOT / "scripts/ci_build_webrtc_jni_validation.sh"
        with TemporaryDirectory() as directory:
            env = {**os.environ, "ANDROID_SDK_ROOT": directory}
            for abi in ("x86", "armeabi-v7a"):
                result = subprocess.run(
                    ["bash", str(script), abi, f"{directory}/work", f"{directory}/out"],
                    capture_output=True, text=True, env=env, check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("Unsupported JNI validation ABI", result.stderr)
                self.assertTrue(
                    "Linux x86_64 runner required" in result.stderr
                    or "Expected Android NDK revision" in result.stderr,
                    result.stderr,
                )

    def test_api19_compile_jar_is_from_versioned_aosp_and_sha256_pinned(self):
        workflow = JNI_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("platform/prebuilts/sdk/+/refs/tags/android-14.0.0_r1/19/public/android.jar?format=TEXT", workflow)
        self.assertIn("4032a201eeb1d0430c7d9f1075151dd280427de5ca9e36f734f464ab605cb690", workflow)
        self.assertIn("base64 --decode", workflow)
        self.assertNotIn("platform-19_r04.zip", workflow)

    def test_lan_smoke_uses_only_root_owned_network_namespace(self):
        smoke = (ROOT / "webrtc/lan-smoke.sh").read_text(encoding="utf-8")
        self.assertIn("unshare --net", smoke)
        self.assertIn("sudo --preserve-env=COMMA_LAN_SMOKE_DIR -n unshare --net", smoke)
        self.assertNotIn("--user", smoke)
        self.assertIn('setpriv --reuid="$1" --regid="$2" --clear-groups --no-new-privs', smoke)
        release = RELEASE_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("run: bash lan-smoke.sh --discovery", release)
        self.assertNotIn("continue-on-error: true", release)

    def test_browser_fixture_has_privileged_deadline_but_runs_chrome_unprivileged(self):
        harness = (ROOT / "webrtc/lan-browser-smoke.sh").read_text(encoding="utf-8")
        self.assertIn("sudo -n timeout --signal=TERM --kill-after=12s 165s unshare --net --mount", harness)
        self.assertIn('setpriv --reuid="$uid" --regid="$gid" --clear-groups', harness)
        self.assertIn('XDG_CONFIG_HOME="$user_home/.config"', harness)
        self.assertIn('XDG_DATA_HOME="$user_home/.local/share" "$@" </dev/null', harness)
        self.assertIn('mount --bind "$stage/isolation-home" "$user_home"', harness)
        self.assertNotIn("sudo -n -u", harness)
        self.assertNotIn("--no-sandbox", harness)
        self.assertIn("as_browser_background untrusted", harness)
        self.assertIn("as_browser_background trusted", harness)

    def test_nss_enrollment_helper_survives_home_bind_mount_and_uses_physical_stage_path(self):
        harness = (ROOT / "webrtc/lan-browser-smoke.sh").read_text(encoding="utf-8")
        staged_helper = 'cp scripts/enroll_lan_browser_ca.sh "$stage/enroll_lan_browser_ca.sh"'
        home_mount = 'mount --bind "$stage/isolation-home" "$user_home"'
        invoke_helper = (
            'bash "$stage/enroll_lan_browser_ca.sh" "$stage/isolation-home" '
            '"$stage" "$stage/root.pem" "$uid" "$gid"'
        )
        self.assertIn(staged_helper, harness)
        self.assertIn(home_mount, harness)
        self.assertIn(invoke_helper, harness)
        # The helper must be copied before HOME is over-mounted, then invoked
        # from the still-visible stage and passed the physical in-stage home.
        self.assertLess(harness.index(staged_helper), harness.index(home_mount))
        self.assertLess(harness.index(home_mount), harness.index(invoke_helper))
        self.assertNotIn('bash "$PWD/scripts/enroll_lan_browser_ca.sh"', harness)

    def test_private_browser_smoke_records_non_sensitive_subphases_in_job_summary(self):
        harness = (ROOT / "webrtc/lan-browser-smoke.sh").read_text(encoding="utf-8")
        browser = (ROOT / "scripts/webrtc_browser_smoke.js").read_text(encoding="utf-8")
        workflow = RELEASE_WORKFLOW.read_text(encoding="utf-8")
        setup_phases = (
            "lanPhase('wait for Chrome DevTools endpoint')",
            "lanPhase('read Chrome page target')",
            "lanPhase('enable Chrome DevTools commands')",
            "lanPhase('install browser observation hooks')",
        )
        for phase in setup_phases:
            self.assertIn(phase, browser)
        test_phases = (
            "? 'navigate untrusted HTTPS origin' : 'navigate trusted HTTPS origin'",
            "LAN_BROWSER_PHASE reject incorrect one-time PIN",
            "LAN_BROWSER_PHASE pair with valid PIN and receive primary pixels",
            "LAN_BROWSER_PHASE authenticated UI offer accepted",
            "LAN_BROWSER_PHASE deny road thumbnails for the default UI-only device",
            "LAN_BROWSER_PHASE wait for owner-local road-scope compare-and-set",
            "LAN_BROWSER_PHASE receive road thumbnails after explicit owner grant",
            "keep UI primary when previews are clicked",
            "LAN_BROWSER_PHASE blank stale feed",
            "LAN_BROWSER_PHASE recover fresh feed",
            "LAN_BROWSER_PHASE disconnect and clear viewer state",
        )
        positions = [browser.index(phase) for phase in test_phases]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("LAN_BROWSER_PHASE create disposable TLS identity", harness)
        self.assertIn("LAN_BROWSER_PHASE start sender and wait for HTTPS readiness", harness)
        self.assertIn("^LAN_BROWSER_DIAGNOSTIC ui_playback ", workflow)
        self.assertIn("^LAN_BROWSER_DIAGNOSTIC sender_readiness (unavailable|ready=", workflow)
        self.assertIn("LAN_BROWSER_PHASE collect sanitized sender readiness after browser failure", harness)
        self.assertIn("LAN_BROWSER_DIAGNOSTIC sender_readiness ready=%s publisher_connected=%s", harness)
        self.assertIn("http://127.0.0.1:8767/local/v1/readiness", harness)
        self.assertIn("--max-time 2", harness)
        self.assertIn("LAN_BROWSER_DIAGNOSTIC ui_playback", browser)
        playback_diagnostic = browser[browser.index("async function lanPlaybackSnapshot()"):
                                      browser.index("async function testLANViewer()")]
        for field in (
            "sameOrigin", "connectionState", "iceConnectionState", "answerVideo",
            "direction", "msid", "trackEvents", "expectedTransceiver", "expectedReceiver",
            "receiverTrack", "trackIdMatchesFeed", "inboundVideo", "packetsReceived",
            "framesReceived", "framesDecoded", "videoWidth", "totalVideoFrames",
            "pairRequests", "lastPairStatus", "pairingState", "connectEnabled", "pinCleared",
        ):
            self.assertIn(field, playback_diagnostic)
        self.assertIn("await until('window.__lanPairs.length >= 2'", browser)
        self.assertIn("window.__lanPairs[1] === 200", browser)
        self.assertIn("valid PIN was rejected before media negotiation", browser)
        self.assertNotIn("pair_pin", playback_diagnostic)
        self.assertNotIn("credential", playback_diagnostic)
        self.assertNotIn("Authorization", playback_diagnostic)
        self.assertNotIn("localDescription", playback_diagnostic)
        self.assertNotIn("192.168.", playback_diagnostic)
        observation_hooks = browser[browser.index("lanPhase('install browser observation hooks')"):
                                    browser.index("if (lan) {", browser.index("lanPhase('install browser observation hooks')"))]
        for field in (
            "item.localDescription?.sdp === request.offer?.sdp", "pc.__mirrorExpectedTransceiver",
            "event.receiver === expected?.receiver", "event.track === expected?.receiver?.track",
            "event.track.id === pc.__mirrorRequestFeed",
        ):
            self.assertIn(field, observation_hooks)
        self.assertGreater(browser.index("LAN_BROWSER_RTP_PIXELS_AUTH_PASS"),
                           browser.index("LAN_BROWSER_PHASE disconnect and clear viewer state"))
        nss_receipt_pattern = r"^LAN_BROWSER_NSS_FAILURE [a-z_]+ ([a-z_]+|timeout|exit_[0-9]+)$"
        self.assertIn(nss_receipt_pattern, workflow)
        for label in (
            "LAN_BROWSER_NSS_FAILURE preflight isolated_home",
            "LAN_BROWSER_NSS_FAILURE preflight tool_missing",
            "LAN_BROWSER_NSS_FAILURE certificate_import timeout",
            "LAN_BROWSER_NSS_FAILURE certificate_import exit_7",
        ):
            self.assertRegex(label, nss_receipt_pattern)
        self.assertIn("grep -E '^LAN_BROWSER_PHASE [a-zA-Z0-9 -]+$", workflow)
        self.assertIn("name: lan-browser-phase-receipt", workflow)
        self.assertIn("path: ${{ runner.temp }}/lan-browser-receipt.txt", workflow)
        self.assertNotIn("path: ${{ runner.temp }}/lan-browser-phases.log", workflow)
        self.assertNotRegex(browser + harness, r"(?i)LAN_BROWSER_PHASE .*?(?:token|192[.]168[.])")

    def test_lan_smoke_routes_discovery_over_a_separate_client_veth(self):
        harness = (ROOT / "webrtc/lan-smoke.sh").read_text(encoding="utf-8")
        move = harness.index('ip link set smoke1 netns "$client_ns_pid"')
        server_address = harness.index("ip addr add 192.168.240.2/24 brd + dev smoke0")
        client_address = harness.index("ip addr add 192.168.240.3/24 brd + dev smoke1")
        self.assertLess(move, server_address)
        self.assertLess(move, client_address)
        self.assertIn("broadcast 192.168.240.255 from 192.168.240.3 dev smoke1", harness)
        self.assertIn("192.168.240.3 from 192.168.240.2 dev smoke0", harness)
        self.assertIn('grep -Fx LAN_LOOPBACK_PUBLISHER_PASS publisher.log', harness)
        wire = (ROOT / "webrtc/cmd/mirror-integration/lan_smoke_test.go").read_text(encoding="utf-8")
        self.assertIn("info.IfIndex != iface.Index", wire)
        self.assertIn("!info.Dst.Equal(clientIP)", wire)
        self.assertIn("legacy version was answered", wire)
        self.assertIn("LAN_DIRECTED_DISCOVERY_PASS", wire)

    def test_web_rtc_product_uses_only_secure_discovery(self):
        discovery = (ROOT / "android/webrtc-product/java/com/nemesis/viewer/Discovery.java").read_text(encoding="utf-8")
        product = (ROOT / "android/webrtc-product/java/com/nemesis/viewer/diagnostic/ProductViewerActivity.java").read_text(encoding="utf-8")
        self.assertNotIn("LEGACY_", discovery)
        self.assertNotIn("discoverLegacy", discovery)
        self.assertIn("Discovery.discover(route, attempt.cancellation)", product)
        self.assertIn("HTTPS_UDP_PORT = 8770", discovery)
        self.assertIn("SECURE_HTTPS_PORT = 8769", discovery)
        self.assertFalse((ROOT / "android/app").exists())
        self.assertFalse((ROOT / ".github/workflows/build.yml").exists())


if __name__ == "__main__":
    unittest.main()
