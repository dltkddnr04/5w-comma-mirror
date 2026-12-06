import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager, redirect_stderr
from io import StringIO
from unittest.mock import Mock, patch
import ipaddress

from zoompilot import feed_dispatcher
from zoompilot.lan_supervisor import (APPROVAL_PRODUCT, LANAddressLost, LANConfigurationError,
                                      LANEnrollment, owns_lan_listener, supervise_lan,
                                      validate_approval_marker)


class FakeTime:
    def __init__(self, cancel_at=None):
        self.now = 0
        self.cancel_at = cancel_at

    def monotonic(self):
        return self.now

    def is_set(self):
        return self.cancel_at is not None and self.now >= self.cancel_at

    def wait(self, seconds):
        self.now += seconds
        return self.is_set()


def enrolled(root):
    config = root / "lan.json"
    approval = root / "approved"
    approval.write_text(json.dumps({
        "schema": 1, "product": APPROVAL_PRODUCT,
        "activation_plan_sha256": "a" * 64,
        "target_evidence_sha256": "b" * 64,
        "unit_sha256": "c" * 64,
        "boot_enable": False,
    }, sort_keys=True, separators=(",", ":")) + "\n")
    approval.chmod(0o600)
    (root / "cert.pem").write_bytes(b"synthetic certificate placeholder")
    (root / "key.pem").write_bytes(b"synthetic key placeholder")
    config.write_text(json.dumps({
        "bind": "192.168.10.2:8769", "scope": "192.168.10.0/24", "interface": "wlan0",
        "certificate": "cert.pem", "private_key": "key.pem",
    }))
    return LANEnrollment.load(config, root, approval)


class LANSupervisorTests(unittest.TestCase):
    def test_approval_marker_is_canonical_owner_only_and_bound_for_lifetime(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            item = enrolled(root)
            digest = validate_approval_marker(item.approval)
            self.assertEqual(item.approval_digest, digest)
            changed = json.loads(item.approval.read_text())
            changed["activation_plan_sha256"] = "d" * 64
            item.approval.write_text(json.dumps(changed, sort_keys=True, separators=(",", ":")) + "\n")
            item.approval.chmod(0o600)
            with self.assertRaisesRegex(LANConfigurationError, "approval changed"):
                item.check_approval()

    def test_approval_marker_rejects_permissions_symlink_and_unknown_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            item = enrolled(root)
            item.approval.chmod(0o640)
            with self.assertRaisesRegex(LANConfigurationError, "unsafe"):
                validate_approval_marker(item.approval)
            item.approval.chmod(0o600)
            payload = json.loads(item.approval.read_text())
            payload["extra"] = "not allowed"
            item.approval.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n")
            item.approval.chmod(0o600)
            with self.assertRaisesRegex(LANConfigurationError, "invalid"):
                validate_approval_marker(item.approval)
            item.approval.unlink()
            item.approval.symlink_to(root / "lan.json")
            with self.assertRaisesRegex(LANConfigurationError, "unsafe"):
                validate_approval_marker(item.approval)

    def test_exact_address_subnet_approval_and_required_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            item = enrolled(Path(directory))
            def response(address=None, prefix=24):
                addresses = [] if address is None else [{"family": "inet", "local": address, "prefixlen": prefix}]
                return Mock(return_value=Mock(returncode=0, stdout=json.dumps([{
                    "ifname": "wlan0", "flags": ["UP"], "addr_info": addresses,
                }]).encode()))

            with patch("zoompilot.lan_supervisor._certificate_ip_addresses",
                       return_value=frozenset({ipaddress.IPv4Address("192.168.10.2")})):
                self.assertIn("waiting", item.address_status(response()))
                with self.assertRaisesRegex(LANConfigurationError, "not covered"):
                    item.address_status(response("192.168.10.3"))
                self.assertIn("waiting", item.address_status(response("192.168.10.2", 25)))
                self.assertIn("waiting", item.address_status(response("8.8.8.8")))
                probe = response("192.168.10.2")
                self.assertIsNone(item.address_status(probe))
                self.assertEqual(probe.call_args.args[0], ["ip", "-j", "-4", "address", "show", "dev", "wlan0"])
            with self.assertRaisesRegex(LANConfigurationError, "unavailable"):
                item.address_status(Mock(side_effect=FileNotFoundError))
            item.approval.unlink()
            with self.assertRaisesRegex(LANConfigurationError, "approval"):
                item.address_status(probe)

    def test_changed_dhcp_ip_requires_same_scope_and_existing_certificate_san(self):
        with tempfile.TemporaryDirectory() as directory:
            item = enrolled(Path(directory))

            def response(address, prefix=24, item_flags=None, link_flags=None):
                return Mock(return_value=Mock(returncode=0, stdout=json.dumps([{
                    "ifname": "wlan0", "flags": link_flags or ["UP"],
                    "addr_info": [{"family": "inet", "local": address, "prefixlen": prefix,
                                   "flags": item_flags or []}],
                }]).encode()))

            permitted = frozenset({ipaddress.IPv4Address("192.168.10.2"),
                                   ipaddress.IPv4Address("192.168.10.3")})
            with patch("zoompilot.lan_supervisor._certificate_ip_addresses", return_value=permitted):
                self.assertEqual(item.current_address(response("192.168.10.3")), "192.168.10.3")
                self.assertIsNone(item.address_status(response("192.168.10.3")))
                self.assertIn("address changed", item.address_status(
                    response("192.168.10.3"), expected_address="192.168.10.2"))
                self.assertEqual(item.current_address(response("192.168.10.2")), "192.168.10.2")

                # An out-of-scope, a tentative, or an interface that is down
                # never becomes a dynamic bind candidate.
                self.assertIsNone(item.current_address(response("192.168.11.3")))
                self.assertIsNone(item.current_address(response("192.168.10.3", item_flags=["tentative"])))
                self.assertIsNone(item.current_address(response("192.168.10.3", link_flags=["DOWN"])))

            # Legacy leaf certs with only the original IP SAN do not silently
            # follow a new DHCP address.
            with patch("zoompilot.lan_supervisor._certificate_ip_addresses",
                       return_value=frozenset({ipaddress.IPv4Address("192.168.10.2")})):
                self.assertIsNone(item.current_address(response("192.168.10.3")))
                with self.assertRaisesRegex(LANConfigurationError, "not covered"):
                    item.address_status(response("192.168.10.3"))

    def test_multiple_same_scope_addresses_are_rejected_as_ambiguous(self):
        with tempfile.TemporaryDirectory() as directory:
            item = enrolled(Path(directory))
            for addresses in (
                [
                    {"family": "inet", "local": "192.168.10.2", "prefixlen": 24, "flags": []},
                    {"family": "inet", "local": "192.168.10.3", "prefixlen": 24, "flags": []},
                ],
                [
                    {"family": "inet", "local": "192.168.10.2", "prefixlen": 24, "flags": []},
                    {"family": "inet", "local": "192.168.10.2", "prefixlen": 24, "flags": []},
                ],
            ):
                output = [{"ifname": "wlan0", "flags": ["UP"], "addr_info": addresses}]
                run = Mock(return_value=Mock(returncode=0, stdout=json.dumps(output).encode()))
                with self.assertRaisesRegex(LANConfigurationError, "multiple IPv4"):
                    item.current_address(run)

    def test_wifi_absent_then_same_approved_ip_returns_without_reenrollment(self):
        with tempfile.TemporaryDirectory() as directory:
            item = enrolled(Path(directory))
            empty = Mock(return_value=Mock(returncode=0, stdout=b'[{"ifname":"wlan0","flags":["UP"],"addr_info":[]}]'))
            present = Mock(return_value=Mock(returncode=0, stdout=json.dumps([{
                "ifname": "wlan0", "flags": ["UP"], "addr_info": [{
                    "family": "inet", "local": "192.168.10.2", "prefixlen": 24,
                }],
            }]).encode()))
            clock = FakeTime()
            calls = iter((empty, empty, present))
            statuses = []

            def status():
                result = item.address_status(next(calls))
                statuses.append(result)
                return result

            launches = []
            self.assertEqual(supervise_lan(status, lambda: launches.append(clock.now) or 0,
                                           clock, lambda _message: None,
                                           monotonic=clock.monotonic, poll_seconds=1), 0)
            self.assertEqual(launches, [2])
            self.assertTrue(all("waiting" in issue for issue in statuses[:2]))
            self.assertIsNone(statuses[-1])

    @unittest.skipUnless(hasattr(os, "memfd_create"), "sealed descriptor requires Linux")
    def test_dynamic_bind_override_is_sealed_and_does_not_change_enrollment(self):
        with tempfile.TemporaryDirectory() as directory:
            item = enrolled(Path(directory))
            original = item.config.read_bytes()
            with patch("zoompilot.lan_supervisor._certificate_ip_addresses",
                       return_value=frozenset({ipaddress.IPv4Address("192.168.10.2"),
                                               ipaddress.IPv4Address("192.168.10.3")})):
                with item.startup_config("192.168.10.3") as fd:
                    runtime = json.loads(Path(f"/proc/self/fd/{fd}").read_bytes())
                    self.assertEqual(runtime["bind"], "192.168.10.3:8769")
                    with self.assertRaises(OSError):
                        os.write(fd, b"changed")
                self.assertEqual(item.config.read_bytes(), original)
            self.assertNotEqual(runtime["bind"], "192.168.10.2:8769")

    @unittest.skipUnless(hasattr(os, "memfd_create"), "sealed descriptor requires Linux")
    def test_dynamic_bind_refuses_out_of_scope_or_uncovered_addresses(self):
        with tempfile.TemporaryDirectory() as directory:
            item = enrolled(Path(directory))
            with patch("zoompilot.lan_supervisor._certificate_ip_addresses",
                       return_value=frozenset({ipaddress.IPv4Address("192.168.10.2")})):
                for address in ("192.168.11.3", "192.168.10.3"):
                    with self.subTest(address=address), self.assertRaises(LANConfigurationError):
                        with item.startup_config(address):
                            self.fail("unapproved bind override must not be sealed")

    def test_config_error_redacts_token_and_rejects_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            item = enrolled(root)
            config = json.loads(item.config.read_text())
            config["bind"] = "8.8.8.8:8769"
            item.config.write_text(json.dumps(config))
            with self.assertRaisesRegex(LANConfigurationError, "enrollment is missing or invalid") as invalid:
                LANEnrollment.load(item.config, root)
            self.assertNotIn("token", str(invalid.exception))
            with self.assertRaisesRegex(LANConfigurationError, "enrollment.*changed"):
                item.address_status(Mock(side_effect=AssertionError("must not query an updated config")))
            item = enrolled(root)
            item.certificate.write_bytes(b"a newly supplied certificate")
            with self.assertRaisesRegex(LANConfigurationError, "certificate changed"):
                item.address_status(Mock())
            item = enrolled(root)
            item.certificate.unlink()
            with self.assertRaisesRegex(LANConfigurationError, "certificate or key is missing"):
                LANEnrollment.load(item.config, root)

    def test_rejects_go_json_case_alias_and_duplicate_bind(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            item = enrolled(root)
            raw = item.config.read_text()
            for name in ("Bind", "bind"):
                item.config.write_text(raw[:-1] + f', "{name}": "192.168.10.9:8769"' + "}")
                with self.assertRaisesRegex(LANConfigurationError, "invalid"):
                    LANEnrollment.load(item.config, root)

    @unittest.skipUnless(hasattr(os, "memfd_create"), "sealed descriptor requires Linux")
    def test_launch_config_is_sealed_and_not_reopened_from_a_changed_path(self):
        with tempfile.TemporaryDirectory() as directory:
            item = enrolled(Path(directory))
            approved = item.config.read_bytes()
            with item.startup_config() as fd:
                item.config.write_bytes(b"{}")
                self.assertEqual(Path(f"/proc/self/fd/{fd}").read_bytes(), approved)
                with self.assertRaises(OSError):
                    os.write(fd, b"modified")
            self.assertFalse(Path(f"/proc/self/fd/{fd}").exists())
            with self.assertRaisesRegex(LANConfigurationError, "changed"):
                with item.startup_config():
                    self.fail("changed configuration must not launch")

    def test_cli_cannot_extend_lan_deadlines_or_bypass_approval_config(self):
        argv = ["--lan-config", "/fixture/lan.json"]
        for extra in (["--ready-timeout", "inf"], ["--ready-timeout", "31"], ["--poll-interval", "2"]):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                feed_dispatcher._parse_args(argv + extra)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            feed_dispatcher._parse_args(["--approval-marker", "/fixture/approved"])

    def test_proc_readiness_requires_enrolled_tcp_address_and_child_inode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            item = enrolled(root)
            for directory in ("42/fd", "42/net"):
                (root / directory).mkdir(parents=True)
            table = root / "42/net/tcp"
            row = "0: {} 00000000:0000 {} 0:0 0:0 0 0 0 {}"
            (root / "42/fd/5").symlink_to("socket:[123]")
            rows = [
                row.format("020AA8C0:2241", "0A", 456),  # another PID
                row.format("030AA8C0:2241", "0A", 123),  # different DHCP IP
                row.format("020AA8C0:2241", "01", 123),  # not listening
            ]
            table.write_text("\n".join(rows))
            self.assertFalse(owns_lan_listener(42, item, root))
            table.write_text("\n".join(rows + [row.format("020AA8C0:2241", "0A", 123)]))
            self.assertTrue(owns_lan_listener(42, item, root))

    def test_delayed_start_then_loss_closes_generation_before_same_address_recovery(self):
        clock = FakeTime()
        log = []
        def status():
            return "waiting" if clock.now < 3 or 5 <= clock.now < 8 else None

        def run():
            log.append(("start", clock.now))
            try:
                if clock.now == 3:
                    clock.now = 5
                    raise LANAddressLost(status())
                return 0
            finally:
                log.append(("reaped", clock.now))

        self.assertEqual(supervise_lan(status, run, clock, lambda msg: log.append(msg),
                                       monotonic=clock.monotonic), 0)
        self.assertEqual([event for event in log if isinstance(event, tuple)],
                         [("start", 3), ("reaped", 5), ("start", 8), ("reaped", 8)])

    def test_dhcp_rebind_reaps_old_generation_before_new_bind_start(self):
        clock = FakeTime()
        events = []

        class Enrollment:
            config = Path("/fixture/lan.json")
            def __init__(self):
                self.addresses = iter(("192.168.10.2", "192.168.10.3"))
            def current_address(self):
                return next(self.addresses)
            def address_status(self, expected_address=None):
                return None

        class Integration:
            def __init__(self, **_kwargs):
                self.process = None
                self.index = len([event for event in events if event[0] == "start"])
            def start(self, _stop, _health, _enrollment, bind_address):
                events.append(("start", bind_address))
                if self.index == 0:
                    raise LANAddressLost("approved DHCP address changed")
                raise feed_dispatcher.DispatchError("fixture complete")
            def stop(self):
                events.append(("reaped", self.index))

        enrollment = Enrollment()
        args = feed_dispatcher._parse_args([
            "--lan-config", "/fixture/lan.json", "--go-binary", "/fixture/sender",
            "--encoder-backend", "native-v4l2", "--encoder-binary", "/fixture/v4l2-helper",
            "--approval-marker", str(feed_dispatcher.APPROVAL_MARKER_PATH),
        ])
        args.approval_marker = feed_dispatcher.APPROVAL_MARKER_PATH
        generation = lambda: feed_dispatcher._run_generation(args, threading.Event(), enrollment)
        with patch.object(feed_dispatcher, "validate_approval_marker", return_value=b"approved"), \
                patch.object(feed_dispatcher, "MirrorIntegrationProcess", Integration):
            result = supervise_lan(lambda: None, generation, clock, lambda _message: None,
                                   monotonic=clock.monotonic, max_recoveries=1)
        self.assertEqual(result, 2)
        self.assertEqual(events, [("start", "192.168.10.2"), ("reaped", 0),
                                  ("start", "192.168.10.3"), ("reaped", 1)])

    def test_bounded_wait_finite_restarts_cancellation_and_permanent_failure(self):
        clock = FakeTime()
        launch = Mock(side_effect=AssertionError("must not launch on different address"))
        sink = Mock()
        self.assertEqual(supervise_lan(lambda: "different IPv4", launch, clock, sink,
                                       monotonic=clock.monotonic, wait_seconds=3), 75)
        self.assertEqual(clock.now, 3)
        launch.assert_not_called()
        self.assertIn("deadline", sink.call_args.args[0])
        clock = FakeTime(cancel_at=2)
        self.assertEqual(supervise_lan(lambda: "waiting", launch, clock, sink,
                                       monotonic=clock.monotonic), 0)
        clock = FakeTime()
        failed = Mock(side_effect=LANAddressLost("fixture loss"))
        self.assertEqual(supervise_lan(lambda: None, failed, clock, sink,
                                       monotonic=clock.monotonic, max_recoveries=2), 75)
        self.assertEqual(failed.call_count, 3)
        permanent = Mock(return_value=2)
        self.assertEqual(supervise_lan(lambda: None, permanent, clock, sink,
                                       monotonic=clock.monotonic), 2)
        permanent.assert_called_once()

    def test_uncovered_dhcp_identity_is_terminal_instead_of_retried(self):
        clock = FakeTime()
        launch = Mock(side_effect=AssertionError("must not launch on an uncertified address"))
        report = Mock()
        result = supervise_lan(
            lambda: (_ for _ in ()).throw(LANConfigurationError("certificate SAN does not cover address")),
            launch, clock, report, monotonic=clock.monotonic, wait_seconds=45)
        self.assertEqual(result, 2)
        self.assertEqual(clock.now, 0)
        launch.assert_not_called()
        report.assert_called_once_with("certificate SAN does not cover address")

    def test_integration_readiness_cannot_use_loopback_ready_without_owned_lan_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            item = enrolled(Path(directory))
            child = Mock(pid=42)
            child.poll.return_value = None
            @contextmanager
            def fixture_config(_self, _bind_address=None):
                yield 7
            launch = Mock(return_value=child)
            process = feed_dispatcher.MirrorIntegrationProcess(
                go_binary="/fixture/sender", lan_config=item.config, popen=launch)
            local_ready = {"ready": True, "publisher_address": "127.0.0.1:8768"}
            with patch.object(LANEnrollment, "startup_config", fixture_config),                     patch.object(feed_dispatcher, "_http_json", return_value=local_ready),                     patch.object(feed_dispatcher, "owns_lan_listener", side_effect=[False, True]) as owns:
                self.assertEqual(process.start(threading.Event(), lambda: None, item), ("127.0.0.1", 8768))
                self.assertEqual(owns.call_count, 2)
            self.assertEqual(launch.call_args.args[0][-1], "/proc/self/fd/7")
            self.assertEqual(launch.call_args.kwargs["pass_fds"], (7,))

    def test_generation_readiness_checks_the_selected_runtime_bind_address(self):
        with tempfile.TemporaryDirectory() as directory:
            item = enrolled(Path(directory))
            child = Mock(pid=42)
            child.poll.return_value = None
            @contextmanager
            def fixture_config(_self, _bind_address=None):
                self.assertEqual(_bind_address, "192.168.10.3")
                yield 7
            launch = Mock(return_value=child)
            process = feed_dispatcher.MirrorIntegrationProcess(
                go_binary="/fixture/sender", lan_config=item.config, popen=launch)
            with patch.object(LANEnrollment, "startup_config", fixture_config), \
                    patch.object(feed_dispatcher, "_http_json", return_value={
                        "ready": True, "publisher_address": "127.0.0.1:8768",
                    }), \
                    patch.object(feed_dispatcher, "owns_lan_listener", return_value=True) as owns:
                self.assertEqual(process.start(threading.Event(), lambda: None, item,
                                               "192.168.10.3"), ("127.0.0.1", 8768))
            owns.assert_called_once_with(42, item, bind_address="192.168.10.3")

    def test_immediate_go_configuration_failure_is_not_retried(self):
        with tempfile.TemporaryDirectory() as directory:
            item = enrolled(Path(directory))
            child = Mock(pid=42, returncode=1)
            child.poll.return_value = 1
            launch = Mock(return_value=child)
            clock = FakeTime()
            @contextmanager
            def fixture_config(_self, _bind_address=None):
                yield 7
            def run_generation():
                process = feed_dispatcher.MirrorIntegrationProcess(
                    go_binary="/fixture/sender", lan_config=item.config, popen=launch)
                try:
                    process.start(threading.Event(), lambda: None, item)
                except feed_dispatcher.DispatchError as exc:
                    self.assertIn("exited with status 1", str(exc))
                    return 2
                finally:
                    process.stop()
                self.fail("configuration error became ready")
            with patch.object(LANEnrollment, "startup_config", fixture_config):
                self.assertEqual(supervise_lan(lambda: None, run_generation, clock, Mock(),
                                               monotonic=clock.monotonic), 2)
            launch.assert_called_once()

    def test_generation_uses_real_process_reap_without_source_or_service_manager(self):
        class FakeIntegration(feed_dispatcher.MirrorIntegrationProcess):
            child = None

            def start(self, *args):
                self.process = self.child = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    start_new_session=True)
                FakeIntegration.child = self.child
                return "127.0.0.1", 8768

        stop = threading.Event()
        enrollment = Mock()
        enrollment.address_status.return_value = "different registered address"
        args = feed_dispatcher._parse_args([
            "--lan-config", "/fixture/lan.json", "--go-binary", "/fixture/sender",
            "--encoder-backend", "native-v4l2", "--encoder-binary",
            "/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper",
            "--approval-marker", "/data/5w-comma-mirror-webrtc/private/approved",
        ])
        publisher = Mock()
        dispatcher = Mock()
        dispatcher.wait_for_encoder_shutdown.return_value = True
        with patch.object(feed_dispatcher, "validate_approval_marker", return_value=b"a" * 32), \
                patch.object(feed_dispatcher, "MirrorIntegrationProcess", FakeIntegration), \
                patch.object(feed_dispatcher, "VisionIpcRoadSource", return_value=Mock()), \
                patch.object(feed_dispatcher, "UnixFrameReceiver", return_value=Mock()), \
                patch.object(feed_dispatcher, "CMIPPublisher", return_value=publisher), \
                patch.object(feed_dispatcher, "FeedDispatcher", return_value=dispatcher), \
                redirect_stderr(StringIO()):
            with self.assertRaisesRegex(LANAddressLost, "different registered address"):
                feed_dispatcher._run_generation(args, stop, enrollment)
        self.assertIsNotNone(FakeIntegration.child.poll())
        dispatcher.close.assert_called_once()
        publisher.close.assert_called_once()

    def test_encoder_shutdown_deadline_prevents_new_lan_generation(self):
        clock = FakeTime()
        enrollment = Mock()
        enrollment.address_status.return_value = "registered address lost"
        args = feed_dispatcher._parse_args([
            "--lan-config", "/fixture/lan.json", "--encoder-backend", "native-v4l2",
            "--encoder-binary", "/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper",
            "--approval-marker", "/data/5w-comma-mirror-webrtc/private/approved",
        ])
        integration = Mock()
        integration.start.return_value = ("127.0.0.1", 8768)
        media = Mock()
        media.wait_for_encoder_shutdown.return_value = False
        with (patch.object(feed_dispatcher, "validate_approval_marker", return_value=b"a" * 32),
              patch.object(feed_dispatcher, "MirrorIntegrationProcess", return_value=integration) as make,
              patch.object(feed_dispatcher, "VisionIpcRoadSource", return_value=Mock()),
              patch.object(feed_dispatcher, "UnixFrameReceiver", return_value=Mock()),
              patch.object(feed_dispatcher, "CMIPPublisher", return_value=Mock()),
              patch.object(feed_dispatcher, "FeedDispatcher", return_value=media),
              redirect_stderr(StringIO())):
            report = Mock()
            result = supervise_lan(lambda: None,
                                   lambda: feed_dispatcher._run_generation(args, clock, enrollment),
                                   clock, report, monotonic=clock.monotonic)
        self.assertEqual(result, 2)
        make.assert_called_once()
        integration.stop.assert_called_once()
        media.close.assert_called_once()
        report.assert_called_with("encoder shutdown could not be verified; LAN recovery stopped")

if __name__ == "__main__":
    unittest.main()
