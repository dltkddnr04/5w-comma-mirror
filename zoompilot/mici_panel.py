"""Native MICI settings panel for the already-running Comma Mirror sender."""

from __future__ import annotations

from openpilot.system.ui.widgets.scroller import NavScroller
from openpilot.selfdrive.ui.mici.widgets.button import BigButton
from openpilot.system.ui.lib.application import gui_app

try:
  from openpilot.system.ui.lib.zoompilot_mici_control import MiciControlClient
except Exception:
  # The optional integration must never prevent stock Settings from loading.
  MiciControlClient = None


class CommaMirrorLayout(NavScroller):
  """Read live state and request media gating; never manages service approval."""

  def __init__(self):
    super().__init__()
    self._client = None
    self._enabled: BigButton | None = None
    self._connection: BigButton | None = None
    self._network: BigButton | None = None
    self._viewers: BigButton | None = None
    self._performance: BigButton | None = None
    self._pairing_gen5w: BigButton | None = None
    self._pairing_browser: BigButton | None = None
    self._devices: BigButton | None = None
    self._device_label: BigButton | None = None
    self._permission: BigButton | None = None
    self._revoke: BigButton | None = None
    self._selected_device: str | None = None
    self._enabled = BigButton("mirroring", "Sender unavailable")
    self._enabled.set_click_callback(self._request_toggle)
    self._connection = BigButton("sender bridge", "--")
    self._network = BigButton("network", "--")
    self._viewers = BigButton("viewers", "--")
    self._performance = BigButton("CMIP ingress fps · P/S", "--")
    self._pairing_gen5w = BigButton("Gen5W enrollment PIN", "Generate one-time PIN")
    self._pairing_gen5w.set_click_callback(lambda: self._request_pairing("gen5w"))
    self._pairing_browser = BigButton("Browser enrollment PIN", "Generate one-time PIN")
    self._pairing_browser.set_click_callback(lambda: self._request_pairing("browser"))
    self._devices = BigButton("registered viewers", "0")
    self._devices.set_click_callback(self._select_device)
    self._device_label = BigButton("viewer name", "Select a viewer")
    self._device_label.set_click_callback(self._rename_selected)
    self._permission = BigButton("viewer permission", "Select a viewer")
    self._permission.set_click_callback(self._toggle_scope)
    self._revoke = BigButton("revoke viewer", "Select a viewer")
    self._revoke.set_click_callback(self._revoke_selected)
    self._revoke.set_enabled(False)
    self._scroller.add_widgets([self._enabled, self._connection, self._network,
                                self._viewers, self._performance, self._pairing_gen5w,
                                self._pairing_browser,
                                self._devices, self._device_label, self._permission, self._revoke])

  def _open_client(self):
    if MiciControlClient is None:
      self._client = None
      return
    try:
      self._client = MiciControlClient()
    except Exception:
      self._client = None

  def _request_toggle(self):
    if self._client is None or self._client.busy:
      return
    state = self._client.state
    if not state or state.get("ok") is not True or state.get("service_ready") is not True:
      return
    target = not bool(state.get("enabled"))
    # The button never mutates its displayed state; only a later Sender response does.
    self._client.set_enabled(target)

  def _request_pairing(self, target):
    if self._client is not None and not self._client.busy:
      state = self._client.state or {}
      if state.get("pairing_active") and state.get("pairing_target") == target:
        self._client.revoke_pairing()
      elif self._lan_listener_ready(state):
        self._client.issue_pairing(target)

  @staticmethod
  def _lan_listener_ready(state):
    return bool(state.get("interface")) and bool(state.get("bind_address"))

  @staticmethod
  def _feed_ingress_value(fps, age_ms):
    if age_ms is None:
      return "--"
    if age_ms > 2000:
      return "stale"
    if fps is None:
      return "sampling"
    return "{:.1f}".format(fps)

  def _select_device(self):
    state = self._client.state if self._client is not None else None
    devices = state.get("devices", []) if state else []
    if not devices:
      self._selected_device = None
      return
    ids = [item["id"] for item in devices]
    try:
      index = ids.index(self._selected_device) + 1
    except ValueError:
      index = 0
    self._selected_device = ids[index % len(ids)]

  def _revoke_selected(self):
    if self._client is not None and self._selected_device is not None and not self._client.busy:
      self._client.revoke_device(self._selected_device)

  def _selected_record(self):
    state = self._client.state if self._client is not None else None
    if not state:
      return None
    return next((device for device in state.get("devices", [])
                 if device.get("id") == self._selected_device), None)

  def _save_label(self, device_id, label):
    state = self._client.state if self._client is not None else None
    if (device_id is not None and state is not None and not self._client.busy
        and state.get("ok") is True):
      # Displayed values update only after the Sender acknowledges the mutation.
      self._client.set_device_label(device_id, label)

  def _save_scope(self, device_id, expected_scope, expected_revision, new_scope):
    state = self._client.state if self._client is not None else None
    if (device_id is not None and state is not None and not self._client.busy
        and state.get("ok") is True):
      # Compare-and-set prevents a delayed confirmation from restoring stale permissions.
      self._client.set_device_scope(device_id, expected_scope, expected_revision, new_scope)

  def _rename_selected(self):
    device = self._selected_record()
    if device is None or self._client is None or self._client.busy:
      return
    device_id = device["id"]
    try:
      from openpilot.selfdrive.ui.mici.widgets.dialog import BigInputDialog
      dialog = BigInputDialog(
        "Use 1–24 letters, numbers, spaces, dots, dashes, or underscores",
        default_text=device["label"],
        text_validator=lambda value: (1 <= len(value) <= 24 and value.isascii()
                                      and value.strip() == value
                                      and all(char.isalnum() or char in " ._-" for char in value)),
        confirm_callback=lambda value: self._save_label(device_id, value),
      )
      gui_app.push_widget(dialog)
    except Exception:
      # A missing optional dialog must not disturb the stock Settings UI.
      return

  def _toggle_scope(self):
    device = self._selected_record()
    if device is None:
      return
    scope = "road" if device["scope"] == "ui" else "ui"
    if scope == "ui":
      self._save_scope(device["id"], device["scope"], device["policy_revision"], scope)
      return
    device_id = device["id"]
    expected_scope = device["scope"]
    expected_revision = device["policy_revision"]
    try:
      from openpilot.selfdrive.ui.mici.widgets.dialog import BigConfirmationDialog
      icon = gui_app.texture("icons_mici/setup/green_info.png", 64, 64)
      gui_app.push_widget(BigConfirmationDialog(
        f"Allow {device['label']} read-only access to UI, Wide and Narrow?",
        icon,
        confirm_callback=lambda: self._save_scope(device_id, expected_scope, expected_revision, scope),
      ))
    except Exception:
      # Increasing a device's scope requires the native confirmation control.
      return

  def _update_state(self):
    super()._update_state()
    state = self._client.poll() if self._client is not None else None
    if not state or state.get("ok") is not True:
      self._enabled.set_text("mirroring")
      self._enabled.set_value("Sender unavailable")
      self._enabled.set_enabled(False)
      self._connection.set_value("--")
      self._network.set_value("--")
      self._viewers.set_value("--")
      self._performance.set_value("--")
      self._devices.set_value("--")
      self._device_label.set_value("--")
      self._permission.set_value("--")
      self._revoke.set_value("Sender unavailable")
      self._revoke.set_enabled(False)
      self._device_label.set_enabled(False)
      self._permission.set_enabled(False)
      self._pairing_gen5w.set_value("Sender unavailable")
      self._pairing_browser.set_value("Sender unavailable")
      self._pairing_gen5w.set_enabled(False)
      self._pairing_browser.set_enabled(False)
      return

    applied = state.get("enabled")
    ready = state.get("service_ready") is True
    if self._client.pending:
      self._enabled.set_value("Requesting change")
      self._enabled.set_enabled(False)
    else:
      self._enabled.set_value("Enabled" if applied is True else "Disabled" if applied is False else "--")
      self._enabled.set_enabled(ready and applied is not None and not self._client.busy)

    connected = state.get("publisher_connected")
    if not ready:
      connection_text = "Service unavailable"
    elif connected is not True:
      connection_text = "Bridge waiting"
    elif applied is False:
      connection_text = "Bridge ready · mirroring off"
    else:
      connection_text = "Bridge ready · per-feed status below"
    self._connection.set_value(connection_text)
    interface = state.get("interface") or "--"
    address = state.get("bind_address") or "--"
    self._network.set_value("{}  {}".format(interface, address)
                            if self._lan_listener_ready(state) else "LAN listener unavailable")
    viewers = state.get("active_viewers")
    self._viewers.set_value(str(viewers) if isinstance(viewers, int) else "--")
    ingress = {row["feed"]: row for row in state.get("feed_ingress", [])}
    feed_values = []
    for feed, label in (("ui", "UI"), ("wide", "Wide"), ("narrow", "Narrow")):
      row = ingress.get(feed, {})
      primary = self._feed_ingress_value(row.get("primary_ingress_fps"), row.get("primary_frame_age_ms"))
      secondary = self._feed_ingress_value(row.get("secondary_ingress_fps"), row.get("secondary_frame_age_ms"))
      feed_values.append("{} {}/{}".format(label, primary, secondary))
    self._performance.set_value(" · ".join(feed_values))
    devices = state.get("devices", [])
    identifiers = [item["id"] for item in devices]
    if self._selected_device not in identifiers:
      self._selected_device = identifiers[0] if identifiers else None
    self._devices.set_value("{} registered; tap to select".format(len(devices)))
    selected = self._selected_record()
    self._device_label.set_value("{} · {}".format(selected["client_type"], selected["label"])
                                 if selected else "No registered viewer")
    scope = selected["scope"] if selected else None
    self._permission.set_value("UI only; viewing" if scope == "ui" else
                               "UI + Wide/Narrow; read-only" if scope == "road" else
                               "No registered viewer")
    editable = selected is not None and not self._client.busy
    self._device_label.set_enabled(editable)
    self._permission.set_enabled(editable)
    self._revoke.set_value("Revoke {}".format(selected["label"])
                           if selected else "No registered viewers")
    self._revoke.set_enabled(editable)
    active_target = state.get("pairing_target", "")
    active_code = self._client.pair_code
    for target, button, label in (("gen5w", self._pairing_gen5w, "Gen5W"),
                                  ("browser", self._pairing_browser, "Browser")):
      if active_target == target and active_code:
        button.set_value("{}   {}s · tap to cancel".format(active_code,
                                                            self._client.pair_expires_seconds))
      elif active_target == target:
        button.set_value("{} pairing active · PIN hidden · tap to cancel".format(label))
      elif not self._lan_listener_ready(state):
        button.set_value("LAN listener unavailable")
      elif active_target:
        button.set_value("Replace with {} PIN".format(label))
      else:
        button.set_value("Generate one-time PIN")
      # Cancellation is local and must remain available during a LAN outage.
      button.set_enabled(not self._client.busy and
                         (active_target == target or self._lan_listener_ready(state)))

  def show_event(self):
    super().show_event()
    if self._client is None:
      self._open_client()

  def hide_event(self):
    super().hide_event()
    client, self._client = self._client, None
    if client is not None:
      try:
        client.close()
      except Exception:
        pass
