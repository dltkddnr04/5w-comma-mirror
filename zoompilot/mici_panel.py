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
    self._enabled = BigButton("mirroring", "Sender unavailable")
    self._enabled.set_click_callback(self._request_toggle)
    self._connection = BigButton("connection", "--")
    self._network = BigButton("network", "--")
    self._viewers = BigButton("viewers", "--")
    self._performance = BigButton("performance", "--")
    self._scroller.add_widgets([self._enabled, self._connection, self._network,
                                self._viewers, self._performance])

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
    self._connection.set_value("Publisher connected" if connected is True else
                               "Publisher waiting" if ready else "Service unavailable")
    interface = state.get("interface") or "--"
    address = state.get("bind_address") or "--"
    self._network.set_value("{}  {}".format(interface, address))
    viewers = state.get("active_viewers")
    self._viewers.set_value(str(viewers) if isinstance(viewers, int) else "--")
    fps = state.get("receive_fps")
    age = state.get("last_frame_age_ms")
    fps_text = "--" if fps is None else "{:.1f} fps".format(fps)
    age_text = "--" if age is None else "{} ms".format(age)
    self._performance.set_value("{} / {}".format(fps_text, age_text))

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
