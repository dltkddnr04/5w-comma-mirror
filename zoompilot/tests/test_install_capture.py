import importlib.util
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
      installer.install(root)
      helper = root / installer.HOOK_RELATIVE
      self.assertTrue(helper.exists())
      installed = renderer.read_bytes()
      installer.install(root)
      self.assertEqual(renderer.read_bytes(), installed)
      installer.uninstall(root)
      installer.uninstall(root)
      self.assertEqual(renderer.read_bytes(), self.pristine)
      self.assertFalse(helper.exists())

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
