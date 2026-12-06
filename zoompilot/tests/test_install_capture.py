import importlib.util
import importlib
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parents[1] / "install_capture.py"
SPEC = importlib.util.spec_from_file_location("install_capture", MODULE_PATH)
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)


class InstallerTests(unittest.TestCase):
  def setUp(self):
    self.pristine = (
      "import raylib_nb as rl\n"
      "class Gui:\n"
      "  def render(self):\n"
      "    def draw():\n"
      "        rl.end_drawing()\n"
    ).encode()
    self.settings_pristine = (
      "from openpilot.common.params import Params\n"
      "from openpilot.system.ui.lib.application import gui_app, FontWeight\n"
      "class SettingsLayout:\n"
      "    self._scroller.add_widgets([\n"
      "      driving_btn,\n      network_btn,\n      self._device_button,\n"
      "      software_btn,\n      firehose_btn,\n      developer_btn,\n    ])\n"
    ).encode()
    self._renderer_hash = patch.object(installer, "UPSTREAM_BLOB", installer.blob_sha(self.pristine))
    self._renderer_hash.start()
    self.addCleanup(self._renderer_hash.stop)
    self._settings_hash = patch.object(installer, "SETTINGS_UPSTREAM_BLOB",
                                       installer.blob_sha(self.settings_pristine))
    self._settings_hash.start()
    self.addCleanup(self._settings_hash.stop)

  def _root(self, root):
    renderer = root / installer.RENDERER_RELATIVE
    settings = root / installer.SETTINGS_RELATIVE
    renderer.parent.mkdir(parents=True, exist_ok=True)
    settings.parent.mkdir(parents=True, exist_ok=True)
    renderer.write_bytes(self.pristine)
    settings.write_bytes(self.settings_pristine)
    return renderer, settings

  def test_hook_is_reversible(self):
    updated = installer.modified_source(self.pristine)
    self.assertIn(installer.CALL.encode(), updated)
    restored = updated.decode().replace(installer.CALL, "").replace(installer.IMPORT, "").encode()
    self.assertEqual(restored, self.pristine)
    self.assertEqual(installer.blob_sha(restored), installer.UPSTREAM_BLOB)

  def test_settings_tile_patch_is_reversible_and_optional(self):
    updated = installer.modified_settings_source(self.settings_pristine)
    compile(updated, "pinned-mici-settings-fixture.py", "exec")
    self.assertEqual(updated.count(installer.SETTINGS_TILE.encode()), 1)
    self.assertIn(b"except Exception:\n  _CommaMirrorLayout = None", updated)
    restored = updated.replace(installer.SETTINGS_TILE.encode(), b"\n", 1).replace(
      installer.SETTINGS_IMPORT.encode(), b"", 1)
    self.assertEqual(restored, self.settings_pristine)
    self.assertEqual(installer.blob_sha(restored), installer.SETTINGS_UPSTREAM_BLOB)

  def test_install_and_uninstall_preserve_pinned_source(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      renderer, settings = self._root(root)
      renderer.chmod(0o640)
      settings.chmod(0o640)
      owner = (renderer.stat().st_uid, renderer.stat().st_gid)
      installer.install(root)
      helpers = [root / relative for relative, _ in installer.managed_helpers()]
      for path, (_, source_path) in zip(helpers, installer.managed_helpers()):
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), source_path.read_bytes())
      for path in (renderer, settings, *helpers):
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        self.assertEqual((path.stat().st_uid, path.stat().st_gid), owner)
      installed = renderer.read_bytes()
      installer.install(root)
      self.assertEqual(renderer.read_bytes(), installed)
      installer.uninstall(root)
      installer.uninstall(root)
      self.assertEqual(renderer.read_bytes(), self.pristine)
      self.assertEqual(settings.read_bytes(), self.settings_pristine)
      self.assertEqual(renderer.stat().st_mode & 0o777, 0o640)
      self.assertTrue(all(not path.exists() for path in helpers))

  def test_failed_renderer_replace_rolls_back_all_owned_helpers(self):
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      renderer, settings = self._root(root)
      with patch.object(installer, "replace_if_unchanged", side_effect=OSError("simulated replace failure")):
        with self.assertRaisesRegex(OSError, "replace failure"):
          installer.install(root)
      self.assertEqual(renderer.read_bytes(), self.pristine)
      self.assertEqual(settings.read_bytes(), self.settings_pristine)
      self.assertTrue(all(not (root / relative).exists()
                          for relative, _ in installer.managed_helpers()))

  def test_partial_helper_write_never_publishes_or_leaves_staging_file(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      renderer, settings = self._root(root)

      original_write = installer.write_helper_content
      helper_paths = [root / relative for relative, _ in installer.managed_helpers()]

      def partial_write_then_fail(output, content):
        if not helper_paths[0].exists():
          return original_write(output, content)
        self.assertFalse(helper_paths[1].exists())
        output.write(content[:max(1, len(content) // 3)])
        raise OSError("simulated interrupted helper write")

      with patch.object(installer, "write_helper_content", side_effect=partial_write_then_fail):
        with self.assertRaisesRegex(OSError, "interrupted helper write"):
          installer.install(root)
      self.assertEqual(renderer.read_bytes(), self.pristine)
      self.assertEqual(settings.read_bytes(), self.settings_pristine)
      self.assertTrue(all(not (root / relative).exists()
                          for relative, _ in installer.managed_helpers()))
      actual_files = sorted(path.relative_to(root).as_posix()
                            for path in root.rglob("*") if path.is_file())
      self.assertEqual(actual_files, sorted((renderer.relative_to(root).as_posix(),
                                             settings.relative_to(root).as_posix())))
      installer.install(root)
      installer.uninstall(root)
      self.assertEqual(renderer.read_bytes(), self.pristine)
      self.assertEqual(settings.read_bytes(), self.settings_pristine)

  def test_settings_replace_failure_restores_renderer_and_owned_helpers(self):
    from unittest.mock import patch
    original = installer.replace_if_unchanged

    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      renderer, settings = self._root(root)

      def fail_settings(path, expected, updated):
        if path == settings:
          raise OSError("simulated Settings replace failure")
        return original(path, expected, updated)

      with patch.object(installer, "replace_if_unchanged", side_effect=fail_settings):
        with self.assertRaisesRegex(OSError, "Settings replace failure"):
          installer.install(root)
      self.assertEqual(renderer.read_bytes(), self.pristine)
      self.assertEqual(settings.read_bytes(), self.settings_pristine)
      self.assertTrue(all(not (root / relative).exists()
                          for relative, _ in installer.managed_helpers()))

  def test_install_value_error_preserves_operator_edit_and_still_cleans_helpers(self):
    original = installer.replace_if_unchanged

    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      renderer, settings = self._root(root)
      operator_edit = self.pristine + b"# operator edit during rollback\n"

      def edit_renderer_then_fail_settings(path, expected, updated):
        if path == settings:
          renderer.write_bytes(operator_edit)
          raise ValueError("Settings changed during operation")
        return original(path, expected, updated)

      with patch.object(installer, "replace_if_unchanged", side_effect=edit_renderer_then_fail_settings):
        with self.assertRaisesRegex(ValueError, "renderer rollback was refused"):
          installer.install(root)
      self.assertEqual(renderer.read_bytes(), operator_edit)
      self.assertEqual(settings.read_bytes(), self.settings_pristine)
      self.assertTrue(all(not (root / relative).exists()
                          for relative, _ in installer.managed_helpers()))

  def test_uninstall_value_error_preserves_concurrent_settings_edit(self):
    original = installer.replace_if_unchanged

    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      renderer, settings = self._root(root)
      installer.install(root)
      installed_renderer = renderer.read_bytes()
      operator_edit = b"# operator Settings edit during rollback\n"

      def edit_settings_then_fail_renderer(path, expected, updated):
        if path == renderer:
          settings.write_bytes(operator_edit)
          raise ValueError("renderer changed during operation")
        return original(path, expected, updated)

      with patch.object(installer, "replace_if_unchanged", side_effect=edit_settings_then_fail_renderer):
        with self.assertRaisesRegex(ValueError, "Settings rollback was refused"):
          installer.uninstall(root)
      self.assertEqual(renderer.read_bytes(), installed_renderer)
      self.assertEqual(settings.read_bytes(), operator_edit)
      self.assertTrue(all((root / relative).is_file()
                          for relative, _ in installer.managed_helpers()))

  def test_installed_renamed_helpers_import_without_repository_packages(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      renderer, settings = self._root(root)
      installer.install(root)
      module_dir = renderer.parent

      saved_path = list(sys.path)
      blocked_modules = {name: value for name, value in list(sys.modules.items())
                         if name == "comma" or name.startswith("comma.")}
      for name in blocked_modules:
        sys.modules.pop(name, None)
      sys.path.insert(0, str(module_dir))
      try:
        raw_module = importlib.import_module("zoompilot_raw_ipc")
        self.assertTrue(hasattr(raw_module, "UiFrameSourceAdapter"))
        self.assertTrue(hasattr(raw_module, "UnixFrameReceiver"))
        control_module = importlib.import_module("zoompilot_mici_control")
        self.assertTrue(hasattr(control_module, "MiciControlClient"))
      finally:
        sys.path[:] = saved_path
        sys.modules.pop("zoompilot_raw_ipc", None)
        for name in [name for name in sys.modules
                     if name == "zoompilot_media_contract"]:
          sys.modules.pop(name, None)
        sys.modules.update(blocked_modules)

  def test_install_refuses_modified_source(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      renderer, settings = self._root(root)
      renderer.write_bytes(self.pristine + b"# local edit\n")
      with self.assertRaisesRegex(ValueError, "not pinned upstream blob"):
        installer.install(root)
      self.assertFalse((root / installer.HOOK_RELATIVE).exists())


if __name__ == "__main__":
  unittest.main()
