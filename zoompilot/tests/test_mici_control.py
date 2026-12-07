import importlib.util
from pathlib import Path
import sys
import socket
import struct
import threading
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from zoompilot import mici_control


def feed_ingress(ui=None, wide=None, narrow=None):
    def row(feed, values):
        values = values or {}
        return {
            "feed": feed,
            "primary_ingress_fps": values.get("primary_ingress_fps"),
            "primary_frame_age_ms": values.get("primary_frame_age_ms"),
            "secondary_ingress_fps": values.get("secondary_ingress_fps"),
            "secondary_frame_age_ms": values.get("secondary_frame_age_ms"),
        }
    return [row("ui", ui), row("wide", wide), row("narrow", narrow)]


def response(**overrides):
    value = {
        "schema": 2, "ok": True, "enabled": False, "service_ready": True,
        "publisher_connected": False, "active_viewers": 0,
        "interface": None, "bind_address": None, "feed_ingress": feed_ingress(),
        "last_error": None,
        "pairing_active": False, "pairing_target": "", "devices": [], "pair_code": "",
        "pair_expires_seconds": 0,
    }
    value.update(overrides)
    return value


class MiciControlTests(unittest.TestCase):
    def test_strict_response_schema_and_unmeasured_values(self):
        self.assertEqual(mici_control._validate_response(response()), response())
        invalid_rates = feed_ingress(ui={"primary_ingress_fps": float("nan"), "primary_frame_age_ms": 1})
        invalid_ages = feed_ingress(wide={"secondary_ingress_fps": 1.0, "secondary_frame_age_ms": True})
        wrong_order = feed_ingress()
        wrong_order[0], wrong_order[1] = wrong_order[1], wrong_order[0]
        for value in (response(extra="x"), response(schema=1), response(feed_ingress=invalid_rates),
                      response(feed_ingress=wrong_order),
                      response(active_viewers=-1), response(feed_ingress=invalid_ages),
                      response(feed_ingress=feed_ingress(wide={"primary_frame_age_ms": -1})),
                      response(feed_ingress=feed_ingress(narrow={"secondary_ingress_fps": 1.0})),
                      response(interface="bad\nvalue"),
                      response(pair_code="12-345678", pair_expires_seconds=60),
                      response(devices=[{"id": "x" * 22, "created_at": True, "label": "bad", "scope": "ui", "policy_revision": 0, "client_type": "browser"}]),
                      response(devices=[{"id": "A" * 22, "created_at": 1, "label": "bad\nname", "scope": "ui", "policy_revision": 0, "client_type": "browser"}]),
                      response(devices=[{"id": "A" * 22, "created_at": 1, "label": "Viewer", "scope": "driver", "policy_revision": 0, "client_type": "browser"}]),
                      response(pairing_active=False, pairing_target="browser"),
                      response(pairing_target="gen5w")):
            with self.subTest(value=value), self.assertRaises(mici_control.ControlError):
                mici_control._validate_response(value)
        old_age = (1 << 63) - 1
        self.assertEqual(mici_control._validate_response(response(
            feed_ingress=feed_ingress(ui={"primary_frame_age_ms": old_age}))),
            response(feed_ingress=feed_ingress(ui={"primary_frame_age_ms": old_age})))

    def test_async_toggle_only_changes_applied_state_after_sender_ack(self):
        toggle_started = threading.Event()
        release_toggle = threading.Event()

        def exchange(action, enabled=None, device_id=None, target=None, *, path):
            if action == "status":
                return response()
            toggle_started.set()
            if not release_toggle.wait(1.0):
                raise TimeoutError("test response timed out")
            return response(enabled=enabled)

        client = mici_control.MiciControlClient(path="unused", clock=lambda: 10.0)
        try:
            with patch.object(mici_control, "_exchange", side_effect=exchange):
                self.assertIsNone(client.poll())
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline and client.state is None:
                    client.poll()
                    time.sleep(0.005)
                self.assertEqual(client.state["enabled"], False)
                self.assertTrue(client.set_enabled(True))
                self.assertTrue(toggle_started.wait(1.0))
                self.assertTrue(client.pending)
                self.assertFalse(client.state["enabled"])
                release_toggle.set()
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline and client.pending:
                    client.poll()
                    time.sleep(0.005)
                client.poll()
                self.assertFalse(client.pending)
                self.assertTrue(client.state["enabled"])
        finally:
            release_toggle.set()
            client.close()

    def test_pair_code_is_one_time_ui_state_and_expires_without_logging(self):
        now = [0.0]
        block_pair = threading.Event()
        release_pair = threading.Event()
        actions = []

        def exchange(action, enabled=None, device_id=None, target=None, *, path):
            actions.append((action, enabled, device_id, target))
            if action == "issue_pairing":
                block_pair.set()
                if not release_pair.wait(1.0):
                    raise TimeoutError("test pairing response timed out")
                return response(pairing_active=True, pairing_target=target, pair_code="48279163",
                                pair_expires_seconds=120)
            return response()

        client = mici_control.MiciControlClient(path="unused", clock=lambda: now[0])
        try:
            with patch.object(mici_control, "_exchange", side_effect=exchange):
                client.poll()
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline and client.state is None:
                    client.poll()
                    time.sleep(0.005)
                started = time.monotonic()
                self.assertTrue(client.issue_pairing("gen5w"))
                self.assertLess(time.monotonic() - started, 0.1)
                self.assertTrue(block_pair.wait(1.0))
                release_pair.set()
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline and client.busy:
                    client.poll()
                    time.sleep(0.005)
                client.poll()
                self.assertEqual(client.pair_code, "48279163")
                self.assertEqual(client.pair_expires_seconds, 120)
                # The code is intentionally exposed only via the MICI UI property;
                # no logger or diagnostic string is produced by the client.
                self.assertIsNone(client.error)
                self.assertEqual(actions[-1], ("issue_pairing", None, None, "gen5w"))
                now[0] = 120.0
                self.assertIsNone(client.pair_code)
                self.assertEqual(client.pair_expires_seconds, 0)
        finally:
            release_pair.set()
            client.close()

    def test_revoke_device_sends_only_selected_identifier(self):
        captured = []

        def exchange(action, enabled=None, device_id=None, target=None, *, path):
            captured.append((action, device_id))
            if action == "status":
                return response()
            return response(devices=[])

        client = mici_control.MiciControlClient(path="unused", clock=lambda: 0.0)
        try:
            with patch.object(mici_control, "_exchange", side_effect=exchange):
                client.poll()
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline and client.state is None:
                    client.poll()
                    time.sleep(0.005)
                device_id = "A" * 22
                self.assertTrue(client.revoke_device(device_id))
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline and client.busy:
                    client.poll()
                    time.sleep(0.005)
                client.poll()
            self.assertIn(("revoke_device", device_id), captured)
        finally:
            client.close()

    def test_device_field_updates_are_bounded_and_scope_uses_compare_and_set(self):
        captured = []

        def exchange(action, enabled=None, device_id=None, label=None, scope=None, expected_scope=None,
                     expected_revision=None, target=None, *, path):
            captured.append((action, device_id, label, scope, expected_scope, expected_revision))
            return response()

        client = mici_control.MiciControlClient(path="unused", clock=lambda: 0.0)
        try:
            with patch.object(mici_control, "_exchange", side_effect=exchange):
                client.poll()
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline and client.state is None:
                    client.poll()
                    time.sleep(0.005)
                self.assertFalse(client.set_device_label("A" * 22, "bad\nlabel"))
                self.assertTrue(client.set_device_label("A" * 22, "Front tablet"))
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline and client.busy:
                    client.poll()
                    time.sleep(0.005)
                self.assertIn(("set_device_label", "A" * 22, "Front tablet", None, None, None), captured)
                self.assertTrue(client.set_device_scope("A" * 22, "ui", 7, "road"))
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline and client.busy:
                    client.poll()
                    time.sleep(0.005)
                self.assertIn(("set_device_scope", "A" * 22, None, "road", "ui", 7), captured)
        finally:
            client.close()

    def test_unready_sender_rejects_toggle_and_operations_are_serialized(self):
        block = threading.Event()
        calls = []

        def exchange(action, enabled=None, device_id=None, target=None, *, path):
            calls.append(action)
            if action == "status":
                block.wait(1.0)
                return response(service_ready=False)
            return response(enabled=enabled)

        client = mici_control.MiciControlClient(path="unused", clock=lambda: 0.0)
        try:
            with patch.object(mici_control, "_exchange", side_effect=exchange):
                client.poll()
                for _ in range(5):
                    client.poll()
                self.assertEqual(calls, ["status"])
                self.assertFalse(client.set_enabled(True))
                block.set()
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline and client.pending:
                    client.poll()
                    time.sleep(0.005)
                client.poll()
                self.assertFalse(client.set_enabled(True))
                self.assertEqual(calls, ["status"])
        finally:
            block.set()
            client.close()

    def test_peer_credentials_are_checked_on_local_socket(self):
        class FakeConnection:
            def getsockopt(self, _level, _option, _size):
                return struct.pack("3i", 123, mici_control.os.getuid(), 456)

        with patch.object(mici_control.socket, "SO_PEERCRED", 123, create=True):
            self.assertEqual(mici_control._peer_uid(FakeConnection()), mici_control.os.getuid())

    def test_native_panel_displays_only_sender_applied_state(self):
        class NavScroller:
            def __init__(self):
                self._scroller = SimpleNamespace(add_widgets=lambda _items: None)

            def _update_state(self):
                pass

            def show_event(self):
                pass

            def hide_event(self):
                pass

        class BigButton:
            def __init__(self, text, value="", *_args, **_kwargs):
                self.text, self.value, self.enabled = text, value, True
                self.callback = None

            def set_click_callback(self, callback): self.callback = callback
            def set_text(self, value): self.text = value
            def set_value(self, value): self.value = value
            def set_enabled(self, value): self.enabled = value

        class FakeClient:
            def __init__(self):
                self.applied = response(enabled=False)
                self.pending = False
                self.requested = []
                self.pair_code_value = None
                self.pair_ttl = 0
                self.devices = []
                self.revoked = []
                self.pairing_revoked = False
                self.policies = []

            @property
            def state(self): return self.applied

            @property
            def busy(self): return self.pending

            def poll(self): return self.applied

            def set_enabled(self, value):
                self.requested.append(value)
                self.pending = True
                return True

            def issue_pairing(self, target):
                self.pair_code_value = "48279163"
                self.pair_ttl = 120
                self.applied.update(pairing_active=True, devices=self.devices,
                                    pairing_target=target,
                                    pair_code=self.pair_code_value,
                                    pair_expires_seconds=self.pair_ttl)
                return True
            def revoke_pairing(self):
                self.pairing_revoked = True
                self.pair_code_value = None
                self.applied.update(pairing_active=False, pairing_target="", pair_code="", pair_expires_seconds=0)
                return True
            def revoke_device(self, device_id):
                self.revoked.append(device_id)
                self.devices = [item for item in self.devices if item["id"] != device_id]
                self.applied["devices"] = self.devices
                return True
            def set_device_label(self, device_id, label):
                self.policies.append(("label", device_id, label))
                for item in self.devices:
                    if item["id"] == device_id:
                        item["label"] = label
                        item["policy_revision"] += 1
                self.applied["devices"] = self.devices
                return True
            def set_device_scope(self, device_id, expected_scope, expected_revision, scope):
                self.policies.append(("scope", device_id, expected_scope, expected_revision, scope))
                for item in self.devices:
                    if (item["id"] == device_id and item["scope"] == expected_scope
                            and item["policy_revision"] == expected_revision):
                        item["scope"] = scope
                        item["policy_revision"] += 1
                        return True
                return False
            @property
            def pair_code(self): return self.pair_code_value
            @property
            def pair_expires_seconds(self): return self.pair_ttl

            def close(self): pass

        class BigInputDialog:
            def __init__(self, hint, default_text="", **kwargs):
                self.hint, self.default_text, self.kwargs = hint, default_text, kwargs

        class BigConfirmationDialog:
            def __init__(self, title, icon, **kwargs):
                self.title, self.icon, self.kwargs = title, icon, kwargs

        fake_modules = {}
        for name in (
            "openpilot", "openpilot.system", "openpilot.system.ui",
            "openpilot.system.ui.widgets", "openpilot.selfdrive",
            "openpilot.selfdrive.ui", "openpilot.selfdrive.ui.mici",
            "openpilot.selfdrive.ui.mici.widgets",
        ):
            fake_modules[name] = ModuleType(name)
            fake_modules[name].__path__ = []
        scroller = ModuleType("openpilot.system.ui.widgets.scroller")
        scroller.NavScroller = NavScroller
        button = ModuleType("openpilot.selfdrive.ui.mici.widgets.button")
        button.BigButton = BigButton
        application = ModuleType("openpilot.system.ui.lib.application")
        dialogs = []
        application.gui_app = SimpleNamespace(push_widget=dialogs.append, texture=lambda *_args: object())
        dialog_module = ModuleType("openpilot.selfdrive.ui.mici.widgets.dialog")
        dialog_module.BigInputDialog = BigInputDialog
        dialog_module.BigConfirmationDialog = BigConfirmationDialog
        control = ModuleType("openpilot.system.ui.lib.zoompilot_mici_control")
        control.MiciControlClient = FakeClient
        fake_modules.update({scroller.__name__: scroller, button.__name__: button,
                             application.__name__: application, control.__name__: control,
                             dialog_module.__name__: dialog_module,
                             "openpilot.system.ui.lib": ModuleType("openpilot.system.ui.lib")})
        fake_modules["openpilot.system.ui.lib"].__path__ = []
        module_name = "mici_panel_under_test"
        module_spec = importlib.util.spec_from_file_location(
            module_name, Path(__file__).resolve().parents[1] / "mici_panel.py")
        module = importlib.util.module_from_spec(module_spec)
        with patch.dict(sys.modules, fake_modules):
            module_spec.loader.exec_module(module)
            panel = module.CommaMirrorLayout()
            panel._open_client()
            panel._update_state()
            self.assertEqual(panel._enabled.value, "Disabled")
            self.assertEqual(panel._connection.value, "Bridge waiting")
            self.assertTrue(panel._enabled.enabled)
            panel._request_toggle()
            self.assertEqual(panel._client.requested, [True])
            panel._update_state()
            self.assertEqual(panel._enabled.value, "Requesting change")
            panel._client.pending = False
            panel._client.applied = response(enabled=True)
            panel._update_state()
            self.assertEqual(panel._enabled.value, "Enabled")
            panel._client.applied = response(enabled=True, publisher_connected=True,
                                             feed_ingress=feed_ingress(ui={
                                                 "primary_ingress_fps": 7.5,
                                                 "primary_frame_age_ms": 18,
                                             }))
            panel._update_state()
            self.assertEqual(panel._performance.value, "UI 7.5/-- · Wide --/-- · Narrow --/--")
            self.assertEqual(panel._connection.value, "Bridge ready · per-feed status below")
            self.assertEqual(panel._enabled.value, "Enabled")
            panel._client.applied = response(enabled=True, publisher_connected=True, feed_ingress=feed_ingress(
                ui={"primary_ingress_fps": 10.0, "primary_frame_age_ms": 30},
                wide={"primary_frame_age_ms": 2501},
                narrow={"secondary_frame_age_ms": 200},
            ))
            panel._update_state()
            self.assertEqual(panel._performance.value, "UI 10.0/-- · Wide stale/-- · Narrow --/sampling")
            panel._client.applied = response(enabled=False, publisher_connected=True,
                                             feed_ingress=feed_ingress(ui={
                                                 "primary_ingress_fps": 7.5,
                                                 "primary_frame_age_ms": 18,
                                             }))
            panel._update_state()
            self.assertEqual(panel._connection.value, "Bridge ready · mirroring off")
            self.assertEqual(panel._enabled.value, "Disabled")
            panel._client.applied = response(service_ready=False, publisher_connected=False)
            panel._update_state()
            self.assertEqual(panel._connection.value, "Service unavailable")
            panel._client.applied = response(enabled=True, publisher_connected=True,
                                             feed_ingress=feed_ingress(ui={
                                                 "primary_ingress_fps": 7.5,
                                                 "primary_frame_age_ms": 18,
                                             }))
            panel._update_state()
            self.assertEqual(panel._network.value, "LAN listener unavailable")
            self.assertFalse(panel._pairing_gen5w.enabled)
            panel._request_pairing("gen5w")
            self.assertIsNone(panel._client.pair_code)
            panel._client.applied = response(enabled=True, publisher_connected=True,
                                             interface="wlan0", bind_address="192.168.25.43",
                                             feed_ingress=feed_ingress(ui={
                                                 "primary_ingress_fps": 7.5,
                                                 "primary_frame_age_ms": 18,
                                             }))
            panel._update_state()
            panel._request_pairing("gen5w")
            panel._update_state()
            self.assertEqual(panel._pairing_gen5w.value, "48279163   120s · tap to cancel")
            self.assertEqual(panel._pairing_browser.value, "Replace with Browser PIN")
            first, second = "A" * 22, "B" * 22
            panel._client.devices = [{"id": first, "created_at": 1, "label": "Front tablet", "scope": "ui", "policy_revision": 0, "client_type": "gen5w"},
                                     {"id": second, "created_at": 2, "label": "Phone", "scope": "road", "policy_revision": 0, "client_type": "browser"}]
            panel._client.applied["devices"] = panel._client.devices
            panel._update_state()
            self.assertEqual(panel._devices.value, "2 registered; tap to select")
            self.assertEqual(panel._device_label.value, "gen5w · Front tablet")
            self.assertEqual(panel._permission.value, "UI only; viewing")
            self.assertTrue(panel._revoke.enabled)
            self.assertEqual(panel._selected_device, first)
            panel._rename_selected()
            self.assertEqual(len(dialogs), 1)
            self.assertEqual(dialogs[0].default_text, "Front tablet")
            panel._select_device()
            dialogs[0].kwargs["confirm_callback"]("Dash tablet")
            self.assertEqual(panel._client.policies[-1], ("label", first, "Dash tablet"))
            panel._update_state()
            self.assertEqual(panel._device_label.value, "browser · Phone")
            panel._select_device()
            panel._update_state()
            self.assertEqual(panel._device_label.value, "gen5w · Dash tablet")
            panel._toggle_scope()
            self.assertEqual(len(dialogs), 2)
            self.assertIn("read-only", dialogs[1].title)
            self.assertIn("Dash tablet", dialogs[1].title)
            self.assertEqual(len(panel._client.policies), 1)
            panel._select_device()
            dialogs[1].kwargs["confirm_callback"]()
            self.assertEqual(panel._client.policies[-1], ("scope", first, "ui", 1, "road"))
            panel._select_device()
            self.assertEqual(panel._selected_device, first)
            panel._update_state()
            self.assertEqual(panel._permission.value, "UI + Wide/Narrow; read-only")
            # A stale grant confirmation cannot survive a scope change away and back (ABA).
            panel._client.set_device_scope(first, "road", 2, "ui")
            panel._update_state()
            panel._toggle_scope()
            stale_confirmation = dialogs[2]
            panel._client.set_device_scope(first, "ui", 3, "road")
            panel._client.set_device_scope(first, "road", 4, "ui")
            actions_before_stale = len(panel._client.policies)
            stale_confirmation.kwargs["confirm_callback"]()
            self.assertEqual(len(panel._client.policies), actions_before_stale + 1)
            self.assertEqual(panel._client.policies[-1], ("scope", first, "ui", 3, "road"))
            self.assertEqual(panel._client.devices[0]["scope"], "ui")
            panel._select_device()
            panel._revoke_selected()
            self.assertEqual(panel._client.revoked, [second])
            panel.hide_event()

            # A new panel client cannot recover a one-time PIN retained only
            # by the previous process-local client. Keep its active/cancel
            # action truthful and do not expose the PIN again.
            panel.show_event()
            panel._client.applied = response(pairing_active=True, pairing_target="gen5w")
            panel._update_state()
            self.assertEqual(panel._pairing_gen5w.value,
                             "Gen5W pairing active · PIN hidden · tap to cancel")
            self.assertIsNone(panel._client.pair_code)
            self.assertTrue(panel._pairing_gen5w.enabled)
            self.assertFalse(panel._pairing_browser.enabled)
            panel._pairing_gen5w.callback()
            self.assertTrue(panel._client.pairing_revoked)
            panel.hide_event()


if __name__ == "__main__":
    unittest.main()
