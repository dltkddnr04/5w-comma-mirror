"""The one-command parked deploy keeps the exact plan approval boundary."""

from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from scripts import parked_sender_flow as flow
from scripts import install_webrtc_sender as sender


class InteractiveParkedDeployTests(unittest.TestCase):
    def invoke(self, *, interactive, confirmation="a" * 64):
        installer = object()
        bundle = Path("/synthetic/bundle")
        evidence = {"synthetic": True}
        enrollment = Path("/synthetic/enrollment")
        output = []
        read = Mock(return_value=confirmation)
        plan = {"operation": "fresh-install-and-start", "private_enrollment": "digest-only"}
        with patch.object(flow, "plan_deploy", return_value=(plan, "a" * 64, {})) as plan_fn, \
                patch.object(flow, "run_deploy", return_value={"result": "active-manual-only"}) as run_fn:
            try:
                result = flow.interactive_deploy(
                    installer, bundle, "b" * 64, evidence, "c" * 64, 1, enrollment,
                    interface="wlan0", bind="192.168.25.43", scope="192.168.25.0/24",
                    input_fn=read, output_fn=output.append, interactive=interactive,
                )
            except Exception as exc:
                result = exc
        return result, output, read, plan_fn, run_fn

    def test_noninteractive_call_refuses_before_plan_or_enrollment_creation(self):
        result, output, read, plan_fn, run_fn = self.invoke(interactive=False)
        self.assertIsInstance(result, sender.InstallError)
        self.assertIn("interactive terminal", str(result))
        self.assertEqual(output, [])
        read.assert_not_called()
        plan_fn.assert_not_called()
        run_fn.assert_not_called()

    def test_exact_plan_digest_runs_the_existing_transaction(self):
        result, output, read, plan_fn, run_fn = self.invoke(interactive=True)
        self.assertEqual(result, {"result": "active-manual-only"})
        self.assertEqual(len(output), 1)
        self.assertIn('"approval_sha256": "' + "a" * 64 + '"', output[0])
        read.assert_called_once()
        plan_fn.assert_called_once()
        run_fn.assert_called_once()
        self.assertEqual(run_fn.call_args.args[-1], "a" * 64)

    def test_wrong_digest_cancels_without_running_install(self):
        result, output, read, plan_fn, run_fn = self.invoke(interactive=True, confirmation="yes")
        self.assertIsInstance(result, sender.InstallError)
        self.assertIn("deployment was not run", str(result))
        self.assertIn("enrollment is retained", str(result))
        self.assertEqual(len(output), 1)
        plan_fn.assert_called_once()
        run_fn.assert_not_called()

    def test_digest_with_extra_whitespace_is_not_exact_approval(self):
        result, _output, _read, _plan_fn, run_fn = self.invoke(
            interactive=True, confirmation=" " + "a" * 64)
        self.assertIsInstance(result, sender.InstallError)
        run_fn.assert_not_called()

    def test_eof_is_a_safe_cancel(self):
        installer = object()
        with patch.object(flow, "plan_deploy", return_value=({"operation": "plan"}, "d" * 64, {})), \
                patch.object(flow, "run_deploy") as run_fn:
            with self.assertRaisesRegex(sender.InstallError, "approval input ended"):
                flow.interactive_deploy(
                    installer, Path("/bundle"), "b" * 64, {}, "c" * 64, 1,
                    Path("/enrollment"), interface=None, bind=None, scope=None,
                    input_fn=lambda _prompt: (_ for _ in ()).throw(EOFError()),
                    output_fn=lambda _value: None, interactive=True,
                )
        run_fn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
