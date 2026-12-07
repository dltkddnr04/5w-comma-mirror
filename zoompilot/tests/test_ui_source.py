from __future__ import annotations

import socket
import struct
import threading
import time
import unittest
import os
import stat
import tempfile
from pathlib import Path

from comma.media_contract import (
    MAX_IPC_PAYLOAD, CapturedFrame, ClockDomain, encode_ipc_message,
)
from zoompilot.ui_source import (
    UiFrameIpcWorker, UiFrameSourceAdapter, UnixFrameSink,
    UnixFrameReceiver, _CaptureCadence, _FrameMailbox, receive_ui_frame,
)


class FakeScreen:
    def __init__(self, width=2, height=1, pixels=b"\x01\x02\x03\xff" * 2,
                 dtype="uint8"):
        self.shape = (height, width, 4)
        self.dtype = dtype
        self.pixels = pixels
        self.copy_count = 0

    def tobytes(self, order="C"):
        self.copy_count += 1
        if order != "C":
            raise AssertionError("UI source only accepts the original contiguous order")
        return bytes(self.pixels)


class UiMailboxTests(unittest.TestCase):
    def setUp(self):
        self.now = [1_000_000_000]
        self.mailbox = _FrameMailbox(max_age_ns=100_000_000,
                                     clock_ns=lambda: self.now[0])

    def test_only_owned_final_rgba_bytes_enter_the_latest_slot(self):
        mutable = bytearray(b"\x01\x02\x03\xff")
        self.assertTrue(self.mailbox.offer_rgba(mutable, width=1, height=1))
        mutable[:] = b"\xff\xff\xff\xff"
        frame = self.mailbox.take_latest()
        self.assertEqual(frame.feed_id, "ui")
        self.assertEqual(frame.clock_domain, ClockDomain.MONOTONIC_NS)
        self.assertEqual(frame.payload, b"\x01\x02\x03\xff")
        self.assertEqual((frame.width, frame.height), (1, 1))

    def test_screen_capture_copies_once_and_does_not_transform_or_retain_renderer_buffer(self):
        screen = FakeScreen()
        self.assertTrue(self.mailbox.offer_screen(screen))
        self.assertEqual(screen.copy_count, 1)
        screen.pixels = b"\x00" * 8
        frame = self.mailbox.take_latest()
        self.assertEqual(frame.payload, b"\x01\x02\x03\xff" * 2)

    def test_single_slot_replaces_old_frame_with_latest_and_counts_drop(self):
        self.assertTrue(self.mailbox.offer_rgba(b"a" * 4, width=1, height=1))
        self.assertTrue(self.mailbox.offer_rgba(b"b" * 4, width=1, height=1))
        frame = self.mailbox.take_latest()
        self.assertEqual(frame.sequence, 2)
        self.assertEqual(frame.payload, b"b" * 4)
        self.assertEqual(self.mailbox.stats().overwritten, 1)

    def test_offer_does_not_wait_when_mailbox_lock_is_busy(self):
        self.mailbox._lock.acquire()
        try:
            started = time.monotonic()
            accepted = self.mailbox.offer_rgba(b"x" * 4, width=1, height=1)
            elapsed = time.monotonic() - started
        finally:
            self.mailbox._lock.release()
        self.assertFalse(accepted)
        self.assertLess(elapsed, 0.05)

    def test_stale_or_future_capture_timestamp_is_discarded(self):
        self.assertTrue(self.mailbox.offer_rgba(b"x" * 4, width=1, height=1,
                                                captured_at_ns=self.now[0]))
        self.now[0] += 100_000_001
        self.assertIsNone(self.mailbox.take_latest())
        self.assertEqual(self.mailbox.stats().stale, 1)
        self.assertTrue(self.mailbox.offer_rgba(b"y" * 4, width=1, height=1,
                                                captured_at_ns=self.now[0] + 1))
        self.assertIsNone(self.mailbox.take_latest())

    def test_shape_dtype_and_payload_caps_reject_without_frame(self):
        self.assertFalse(self.mailbox.offer_screen(FakeScreen(dtype="float32")))
        self.assertFalse(self.mailbox.offer_screen(FakeScreen(width=1, height=1, pixels=b"short")))
        self.assertFalse(self.mailbox.offer_rgba(b"", width=2049, height=1025))
        self.assertGreaterEqual(self.mailbox.stats().rejected, 3)
        self.assertIsNone(self.mailbox.take_latest())
        self.assertEqual(MAX_IPC_PAYLOAD, 8 * 1024 * 1024)

    def test_disconnect_purges_queued_frame_and_reconnect_starts_empty(self):
        self.assertTrue(self.mailbox.offer_rgba(b"old!", width=1, height=1))
        self.mailbox.set_active(False)
        self.assertIsNone(self.mailbox.take_latest())
        self.mailbox.set_active(True)
        self.assertIsNone(self.mailbox.take_latest())


class CaptureCadenceTests(unittest.TestCase):
    def test_twenty_fps_uses_uniform_50ms_slots_and_skips_missed_slots(self):
        now = [1_000_000_000]
        cadence = _CaptureCadence(lambda: now[0])
        self.assertTrue(cadence.claim())
        now[0] += 49_999_999
        self.assertFalse(cadence.claim())
        now[0] += 1
        self.assertTrue(cadence.claim())
        now[0] += 230_000_000
        self.assertTrue(cadence.claim())
        self.assertFalse(cadence.claim())
        now[0] += 19_999_999
        self.assertFalse(cadence.claim())
        now[0] += 1
        self.assertTrue(cadence.claim())

    def test_disabled_capture_adapter_never_reads_screen_without_receiver(self):
        reader_calls = []
        adapter = UiFrameSourceAdapter("unused", sink_factory=lambda: None)
        self.assertFalse(adapter.active)
        self.assertFalse(adapter.capture_if_active(lambda: reader_calls.append("read")))
        self.assertEqual(reader_calls, [])

    def test_capture_helper_reads_only_when_connected_and_rate_slot_is_due(self):
        now = [1_000_000_000]
        adapter = UiFrameSourceAdapter("unused", clock_ns=lambda: now[0],
                                       sink_factory=lambda: None)
        screen = FakeScreen()
        calls = []
        reader = lambda: (calls.append(now[0]), screen)[1]
        adapter._set_connection_state(True)
        self.assertTrue(adapter.active)
        self.assertTrue(adapter.capture_if_active(reader))
        now[0] += 49_000_000
        self.assertFalse(adapter.capture_if_active(reader))
        self.assertEqual(len(calls), 1)
        now[0] += 1_000_000
        self.assertTrue(adapter.capture_if_active(reader))
        self.assertEqual(len(calls), 2)
        adapter._set_connection_state(False)
        self.assertFalse(adapter.active)
        now[0] += 1_000_000_000
        self.assertFalse(adapter.capture_if_active(reader))
        self.assertEqual(len(calls), 2)
        adapter._set_connection_state(True)
        self.assertTrue(adapter.capture_if_active(reader))
        self.assertEqual(len(calls), 3)


class ConnectionStateTests(unittest.TestCase):
    def test_worker_clears_active_on_peer_close_and_sets_again_after_reconnect(self):
        mailbox = _FrameMailbox(max_age_ns=1_000_000_000,
                                clock_ns=time.monotonic_ns,
                                initially_active=False)
        stop = threading.Event()
        first = type("MonitorSink", (), {})()
        first.alive = True
        first.connection_alive = lambda: first.alive
        first.send_frame = lambda frame: None
        first.close = lambda: None
        second = type("MonitorSink", (), {})()
        second.alive = True
        second.connection_alive = lambda: second.alive
        second.send_frame = lambda frame: None
        second.close = lambda: None
        first_created = threading.Event()
        reconnect_allowed = threading.Event()
        second_created = threading.Event()
        factory_count = [0]

        def factory():
            factory_count[0] += 1
            if factory_count[0] == 1:
                first_created.set()
                return first
            if not reconnect_allowed.is_set():
                raise OSError("receiver is restarting")
            second_created.set()
            return second

        worker = UiFrameIpcWorker(
            mailbox, factory, retry_seconds=0.001, idle_wait_seconds=0.001,
            on_connection_state=mailbox.set_active,
        )
        thread = threading.Thread(target=worker.run, args=(stop,), daemon=True)
        thread.start()
        self.assertTrue(first_created.wait(1))
        deadline = time.monotonic() + 1
        while not mailbox._active and time.monotonic() < deadline:
            time.sleep(0.001)
        self.assertTrue(mailbox._active)
        self.assertTrue(mailbox.offer_rgba(b"old!", width=1, height=1))
        first.alive = False
        deadline = time.monotonic() + 1
        while mailbox._active and time.monotonic() < deadline:
            time.sleep(0.001)
        self.assertFalse(mailbox._active)
        self.assertIsNone(mailbox.take_latest())
        reconnect_allowed.set()
        self.assertTrue(second_created.wait(1))
        deadline = time.monotonic() + 1
        while not mailbox._active and time.monotonic() < deadline:
            time.sleep(0.001)
        self.assertTrue(mailbox._active)
        self.assertIsNone(mailbox.take_latest())
        stop.set()
        thread.join(1)
        self.assertFalse(thread.is_alive())

    def test_eof_disconnect_backoff_is_interrupted_by_stop(self):
        mailbox = _FrameMailbox(max_age_ns=1_000_000_000,
                                clock_ns=time.monotonic_ns)
        stop = threading.Event()
        closed = threading.Event()
        factory_calls = []

        class EofSink:
            def connection_alive(self):
                return False

            def send_frame(self, frame):
                raise AssertionError("an EOF sink must not receive a frame")

            def close(self):
                closed.set()

        def factory():
            factory_calls.append(time.monotonic())
            return EofSink()

        worker = UiFrameIpcWorker(mailbox, factory, retry_seconds=0.5,
                                  idle_wait_seconds=0.001)
        thread = threading.Thread(target=worker.run, args=(stop,), daemon=True)
        thread.start()
        self.assertTrue(closed.wait(1))
        time.sleep(0.05)
        self.assertEqual(len(factory_calls), 1, "EOF must not spin reconnect attempts")

        stop.set()
        thread.join(0.2)
        self.assertFalse(thread.is_alive(), "retry wait must be interruptible by stop")

    def test_send_failure_backoff_is_interrupted_by_stop(self):
        mailbox = _FrameMailbox(max_age_ns=1_000_000_000,
                                clock_ns=time.monotonic_ns)
        self.assertTrue(mailbox.offer_rgba(b"rgba", width=1, height=1))
        stop = threading.Event()
        failed = threading.Event()
        closed = threading.Event()
        factory_calls = []

        class BrokenSink:
            def send_frame(self, frame):
                failed.set()
                raise OSError("peer closed during send")

            def close(self):
                closed.set()

        def factory():
            factory_calls.append(time.monotonic())
            return BrokenSink()

        worker = UiFrameIpcWorker(mailbox, factory, retry_seconds=0.5,
                                  idle_wait_seconds=0.001)
        thread = threading.Thread(target=worker.run, args=(stop,), daemon=True)
        thread.start()
        self.assertTrue(failed.wait(1))
        self.assertTrue(closed.wait(1))
        time.sleep(0.05)
        self.assertEqual(len(factory_calls), 1, "send failure must not spin reconnect attempts")
        self.assertEqual(mailbox.stats().send_errors, 1)

        stop.set()
        thread.join(0.2)
        self.assertFalse(thread.is_alive(), "retry wait must be interruptible by stop")


class UnixIpcTests(unittest.TestCase):
    def test_private_receiver_round_trip_latest_frame_and_owned_socket_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o700)
            path = str(Path(directory) / "ui.sock")
            receiver = UnixFrameReceiver(path)
            receiver.start()
            info = os.stat(path)
            self.assertTrue(stat.S_ISSOCK(info.st_mode))
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
            self.assertEqual(info.st_uid, os.getuid())
            with self.assertRaises(FileExistsError):
                UnixFrameReceiver(path).start()

            mailbox = _FrameMailbox(max_age_ns=1_000_000_000,
                                    clock_ns=time.monotonic_ns)
            self.assertTrue(mailbox.offer_rgba(b"rgba", width=1, height=1))
            frame = mailbox.take_latest()
            sink = UnixFrameSink(path)
            sink.connect()
            sink.send_frame(frame)
            deadline = time.monotonic() + 1
            received = receiver.get_latest()
            while received is None and time.monotonic() < deadline:
                time.sleep(0.005)
                received = receiver.get_latest()
            self.assertEqual(received, frame)
            sink.close()
            receiver.close()
            self.assertFalse(os.path.lexists(path))
            self.assertIsNone(receiver.get_latest())

    def test_receiver_refuses_public_directory_and_preserves_replaced_path_on_close(self):
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o755)
            path = Path(directory) / "ui.sock"
            receiver = UnixFrameReceiver(str(path))
            with self.assertRaisesRegex(PermissionError, "private"):
                receiver.start()

        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o700)
            path = Path(directory) / "ui.sock"
            receiver = UnixFrameReceiver(str(path))
            receiver.start()
            identity = os.stat(path).st_ino
            path.unlink()
            replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            replacement.bind(str(path))
            try:
                self.assertNotEqual(os.stat(path).st_ino, identity)
                receiver.close()
                self.assertTrue(path.exists())
            finally:
                replacement.close()

    def test_af_unix_stream_round_trip_preserves_typed_frame_metadata(self):
        writer, reader = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        sink = UnixFrameSink("", sock=writer)
        source = _FrameMailbox(max_age_ns=1_000_000_000,
                               clock_ns=time.monotonic_ns)
        source.offer_rgba(b"rgba" * 2, width=2, height=1)
        frame = source.take_latest()
        sink.send_frame(frame)
        received = receive_ui_frame(reader)
        self.assertEqual(received, frame)
        sink.close()
        reader.close()

    def test_receiver_rejects_wrong_feed_and_truncated_record(self):
        writer, reader = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        wrong_feed = CapturedFrame("wide", 1, time.monotonic_ns(),
                                   ClockDomain.MONOTONIC_NS, 1, 1, b"rgba")
        writer.sendall(encode_ipc_message(wrong_feed))
        with self.assertRaisesRegex(ValueError, "ui"):
            receive_ui_frame(reader)
        writer.close()
        reader.close()

        writer, reader = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        oversize_header = struct.pack("!4sBBBBBBQQIII", b"CMIP", 2, 0, 0, 0, 0, 0,
                                      1, time.monotonic_ns(), 1, 1,
                                      MAX_IPC_PAYLOAD + 1)
        writer.sendall(oversize_header)
        with self.assertRaisesRegex(ValueError, "payload length"):
            receive_ui_frame(reader)
        writer.close()
        reader.close()

        writer, reader = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        writer.sendall(b"CMIP")
        writer.close()
        with self.assertRaises(EOFError):
            receive_ui_frame(reader)
        reader.close()

    def test_sink_rejects_non_unix_socket(self):
        inet = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with self.assertRaisesRegex(ValueError, "AF_UNIX"):
                UnixFrameSink("", sock=inet)
        finally:
            inet.close()

    def test_worker_reconnects_and_never_replays_a_failed_old_frame(self):
        now = time.monotonic_ns
        mailbox = _FrameMailbox(max_age_ns=5_000_000_000, clock_ns=now)
        first_factory = threading.Event()
        first_failed = threading.Event()
        second_factory = threading.Event()
        sent = []
        factory_calls = [0]

        class FailedSink:
            def send_frame(self, frame):
                first_failed.set()
                raise OSError("local IPC disconnected")

            def close(self):
                pass

        class GoodSink:
            def send_frame(self, frame):
                sent.append(frame)
                second_factory.set()

            def close(self):
                pass

        def factory():
            factory_calls[0] += 1
            if factory_calls[0] == 1:
                first_factory.set()
                return FailedSink()
            return GoodSink()

        stop = threading.Event()
        worker = UiFrameIpcWorker(mailbox, factory, retry_seconds=0.01,
                                  idle_wait_seconds=0.001)
        thread = threading.Thread(target=worker.run, args=(stop,), daemon=True)
        thread.start()
        self.assertTrue(first_factory.wait(1))
        mailbox.offer_rgba(b"old!", width=1, height=1)
        self.assertTrue(first_failed.wait(1))
        deadline = time.monotonic() + 1
        while factory_calls[0] < 2 and time.monotonic() < deadline:
            time.sleep(0.001)
        mailbox.offer_rgba(b"new!", width=1, height=1)
        self.assertTrue(second_factory.wait(1))
        stop.set()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual([frame.payload for frame in sent], [b"new!"])
        self.assertEqual(mailbox.stats().send_errors, 1)


if __name__ == "__main__":
    unittest.main()
