import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import capture_hook_transaction as transaction
from zoompilot import install_capture


class CaptureHookTransactionTests(unittest.TestCase):
    BINDINGS = {
        "bundle_manifest_sha256": "a" * 64,
        "target_evidence_sha256": "b" * 64,
    }

    def setUp(self):
        self._settings_pristine = (
            "from openpilot.common.params import Params\n"
            "from openpilot.system.ui.lib.application import gui_app, FontWeight\n"
            "class SettingsLayout:\n"
            "    self._scroller.add_widgets([\n"
            "      driving_btn,\n      network_btn,\n      self._device_button,\n"
            "      software_btn,\n      firehose_btn,\n      developer_btn,\n    ])\n"
        ).encode()
        patcher = patch.object(install_capture, "SETTINGS_UPSTREAM_BLOB",
                              install_capture.blob_sha(self._settings_pristine))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _root(self, base):
        root = Path(base)
        renderer = root / install_capture.RENDERER_RELATIVE
        settings = root / install_capture.SETTINGS_RELATIVE
        renderer.parent.mkdir(parents=True)
        settings.parent.mkdir(parents=True)
        pristine = ("import raylib_nb as rl\n"
                    "class Gui:\n  def draw(self):\n"
                    "        rl.end_drawing()\n").encode()
        renderer.write_bytes(pristine)
        settings.write_bytes(self._settings_pristine)
        return root, renderer, pristine

    def test_reviewed_install_is_idempotent_and_exact_remove_restores_renderer(self):
        with tempfile.TemporaryDirectory(prefix="hook-transaction-") as directory:
            root, renderer, pristine = self._root(directory)
            upstream_sha = install_capture.blob_sha(pristine)
            with patch.object(install_capture, "UPSTREAM_BLOB", upstream_sha):
                plan, approval = transaction.make_plan(root, "install", **self.BINDINGS)
                self.assertEqual(plan["operation"], "install-exact-pinned-hook")
                self.assertEqual(plan["bundle_manifest_sha256"], self.BINDINGS["bundle_manifest_sha256"])
                self.assertEqual(plan["target_evidence_sha256"], self.BINDINGS["target_evidence_sha256"])
                with self.assertRaisesRegex(transaction.sender.InstallError, "approval digest"):
                    transaction.apply(root, "install", "0" * 64, **self.BINDINGS)
                self.assertEqual(renderer.read_bytes(), pristine)
                self.assertEqual(transaction.apply(root, "install", approval, **self.BINDINGS), "installed")
                installed, same_install_sha = transaction.make_plan(root, "install", **self.BINDINGS)
                self.assertEqual(installed["operation"], "no-op")
                self.assertEqual(transaction.apply(root, "install", same_install_sha,
                                                   **self.BINDINGS), "already-installed")
                remove_plan, remove_sha = transaction.make_plan(root, "remove", **self.BINDINGS)
                self.assertEqual(remove_plan["operation"], "remove-exact-pinned-hook")
                raw_helper = root / install_capture.RAW_IPC_RELATIVE
                settings = root / install_capture.SETTINGS_RELATIVE
                original_unlink = Path.unlink
                injected = {"done": False}

                def fail_one_helper_unlink(path, *args, **kwargs):
                    if path == raw_helper and not injected["done"]:
                        injected["done"] = True
                        raise OSError("synthetic unlink interruption")
                    return original_unlink(path, *args, **kwargs)

                with patch.object(Path, "unlink", new=fail_one_helper_unlink):
                    with self.assertRaisesRegex(transaction.sender.InstallError, "prior installed state was restored"):
                        transaction.apply(root, "remove", remove_sha, **self.BINDINGS)
                self.assertEqual(renderer.read_bytes(), install_capture.modified_source(pristine))
                self.assertEqual(settings.read_bytes(), install_capture.modified_settings_source(self._settings_pristine))
                self.assertTrue(all((root / relative).is_file()
                                    for relative, _ in install_capture.managed_helpers()))
                self.assertEqual(transaction.apply(root, "remove", remove_sha, **self.BINDINGS), "absent")
                self.assertEqual(renderer.read_bytes(), pristine)
                self.assertEqual(settings.read_bytes(), self._settings_pristine)
                self.assertTrue(all(not (root / relative).exists()
                                    for relative, _ in install_capture.managed_helpers()))

    def test_changed_renderer_or_helper_fails_closed_without_mutation(self):
        with tempfile.TemporaryDirectory(prefix="hook-transaction-tamper-") as directory:
            root, renderer, pristine = self._root(directory)
            upstream_sha = install_capture.blob_sha(pristine)
            with patch.object(install_capture, "UPSTREAM_BLOB", upstream_sha):
                plan, approval = transaction.make_plan(root, "install", **self.BINDINGS)
                self.assertEqual(plan["state"], "absent")
                changed_binding = {**self.BINDINGS, "target_evidence_sha256": "c" * 64}
                with self.assertRaisesRegex(transaction.sender.InstallError, "approval digest"):
                    transaction.apply(root, "install", approval, **changed_binding)
                self.assertEqual(renderer.read_bytes(), pristine)
                renderer.write_bytes(pristine + b"# concurrent edit\n")
                changed = renderer.read_bytes()
                with self.assertRaisesRegex(transaction.sender.InstallError, "pinned upstream"):
                    transaction.apply(root, "install", approval, **self.BINDINGS)
                self.assertEqual(renderer.read_bytes(), changed)

                renderer.write_bytes(pristine)
                self.assertEqual(transaction.apply(root, "install", approval, **self.BINDINGS), "installed")
                helper = root / install_capture.HOOK_RELATIVE
                helper.write_bytes(helper.read_bytes() + b"# edit\n")
                changed_renderer = renderer.read_bytes()
                with self.assertRaisesRegex(transaction.sender.InstallError, "changed"):
                    transaction.make_plan(root, "remove", **self.BINDINGS)
                self.assertEqual(renderer.read_bytes(), changed_renderer)


if __name__ == "__main__":
    unittest.main()
