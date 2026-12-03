import importlib.util
import importlib
import sys
import tempfile
import unittest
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
    installer.UPSTREAM_BLOB = installer.blob_sha(self.pristine)

  def test_hook_is_reversible(self):
    updated = installer.modified_source(self.pristine)
    self.assertIn(installer.CALL.encode(), updated)
    restored = updated.decode().replace(installer.CALL, "").replace(installer.IMPORT, "").encode()
    self.assertEqual(restored, self.pristine)
    self.assertEqual(installer.blob_sha(restored), installer.UPSTREAM_BLOB)

  def test_install_and_uninstall_preserve_pinned_source(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      renderer = root / installer.RENDERER_RELATIVE
      renderer.parent.mkdir(parents=True)
      renderer.write_bytes(self.pristine)
      renderer.chmod(0o640)
      owner = (renderer.stat().st_uid, renderer.stat().st_gid)
      installer.install(root)
      helpers = [root / relative for relative, _ in installer.managed_helpers()]
      for path, (_, source_path) in zip(helpers, installer.managed_helpers()):
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), source_path.read_bytes())
      for path in (renderer, *helpers):
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        self.assertEqual((path.stat().st_uid, path.stat().st_gid), owner)
      installed = renderer.read_bytes()
      installer.install(root)
      self.assertEqual(renderer.read_bytes(), installed)
      installer.uninstall(root)
      installer.uninstall(root)
      self.assertEqual(renderer.read_bytes(), self.pristine)
      self.assertEqual(renderer.stat().st_mode & 0o777, 0o640)
      self.assertTrue(all(not path.exists() for path in helpers))

  def test_failed_renderer_replace_rolls_back_all_owned_helpers(self):
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      renderer = root / installer.RENDERER_RELATIVE
      renderer.parent.mkdir(parents=True)
      renderer.write_bytes(self.pristine)
      with patch.object(installer, "replace_if_unchanged", side_effect=OSError("simulated replace failure")):
        with self.assertRaisesRegex(OSError, "replace failure"):
          installer.install(root)
      self.assertEqual(renderer.read_bytes(), self.pristine)
      self.assertTrue(all(not (root / relative).exists()
                          for relative, _ in installer.managed_helpers()))

  def test_installed_renamed_helpers_import_without_repository_packages(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      renderer = root / installer.RENDERER_RELATIVE
      renderer.parent.mkdir(parents=True)
      renderer.write_bytes(self.pristine)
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
      renderer = root / installer.RENDERER_RELATIVE
      renderer.parent.mkdir(parents=True)
      renderer.write_bytes(self.pristine + b"# local edit\n")
      with self.assertRaisesRegex(ValueError, "not pinned upstream blob"):
        installer.install(root)
      self.assertFalse((root / installer.HOOK_RELATIVE).exists())


if __name__ == "__main__":
  unittest.main()
