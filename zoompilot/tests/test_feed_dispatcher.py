from collections import deque
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import tempfile
from dataclasses import replace
import shutil
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

from comma.media_contract import ClockDomain, PRIMARY, SECONDARY
from comma.media_ipc_v3 import EncodedEnvelope
from zoompilot.feed_coordinator import FeedCoordinator, MediaInput, RawLayout, SourceFormat
from zoompilot.feed_dispatcher import (FeedDispatcher, LocalFrameTrace, SyntheticRoadClient, SyntheticUiReader,
                                       CMIPPublisher, MirrorIntegrationProcess, _ActiveFeed,
                                       _ReceiverRateState,
                                       _parse_args, _parse_keyframe_requests,
                                       main as dispatcher_main,
                                       pack_nv12, secondary_size)
from zoompilot.road_source import VisionIpcRoadSource
from zoompilot.ffmpeg_backend import FFmpegBackendError, _EncodedOutput
from zoompilot.native_v4l2_backend import NativeEncodedOutput


def demand(*feeds):
    return {"feeds": [
        {"id": feed, "profile": "primary", "subscribers": 1}
        for feed in feeds
    ]}


def profile_demand(*profiles):
    return {"feeds": [
        {"id": feed, "profile": profile, "subscribers": count}
        for feed, profile, count in profiles
    ]}


def raw_ui(sequence=1):
    return MediaInput(
        "ui", sequence, time.monotonic_ns(), ClockDomain.MONOTONIC_NS,
        64, 64, bytes((sequence % 200, 30, 90, 255)) * (64 * 64),
        RawLayout(SourceFormat.RGBA),
    )


def raw_nv12(feed_id, sequence=1):
    width = height = stride = 64
    return MediaInput(
        feed_id, sequence, time.monotonic_ns(), ClockDomain.MONOTONIC_NS,
        width, height, bytes([100]) * (width * height * 3 // 2),
        RawLayout(SourceFormat.NV12, stride, width * height, None, "upstream_native"),
        source_epoch=f"{feed_id}-camera-1",
    )


def h264_wide(sequence=1):
    return MediaInput(
        "wide", sequence, time.monotonic_ns(), ClockDomain.BOOTTIME_NS,
        128, 72, b"\x00\x00\x00\x01\x65\x88", RawLayout(SourceFormat.H264),
        codec_config=b"\x00\x00\x00\x01\x67\x42\xe0\x1f\x00\x00\x00\x01\x68\xce\x06\xe2",
        keyframe=True, source_epoch="road-epoch-1",
    )


class FakeCoordinator:
    def __init__(self, samples):
        self.samples = {feed: deque(items) for feed, items in samples.items()}
        self.acquired = []
        self.released = []

    def acquire(self, feed, profile):
        lease = (feed, profile, len(self.acquired) + 1)
        self.acquired.append(lease)
        return lease

    def read(self, lease):
        values = self.samples.get(lease[0], deque())
        return values.popleft() if values else None

    def release(self, lease):
        self.released.append(lease)


class FakePublisher:
    def __init__(self):
        self.records = []

    def publish(self, record):
        self.records.append(EncodedEnvelope.decode(record))
        return True


def cmip_record(feed="ui", profile=PRIMARY, kind="idr", sequence=1, epoch="epoch-1",
                captured_at_ns=None, clock_domain="monotonic_ns"):
    return EncodedEnvelope(
        feed_id=feed, profile=profile, kind=kind, clock_domain=clock_domain, epoch=epoch,
        sequence=sequence, captured_at_ns=captured_at_ns or time.monotonic_ns(),
        config=b"\x00\x00\x00\x01\x67\x42\xe0\x1f\x00\x00\x00\x01\x68\xce\x06\xe2",
        payload=(b"\x00\x00\x00\x01\x65\x88" if kind == "idr" else b"\x00\x00\x00\x01\x41\x9a"),
    ).encode()


class BlockingSocket:
    def __init__(self, *, block_first=False, fail=False):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.sent = []
        self.block_first = block_first
        self.fail = fail
        self.closed = False

    def settimeout(self, _timeout):
        pass

    def sendall(self, record):
        if self.block_first and not self.sent:
            self.entered.set()
            self.release.wait(2)
        if self.fail:
            raise OSError("synthetic socket failure")
        self.sent.append(EncodedEnvelope.decode(record))

    def shutdown(self, _how):
        self.release.set()

    def close(self):
        self.closed = True


class CMIPPublisherTests(unittest.TestCase):
    def start_publisher(self, *connections):
        publisher = CMIPPublisher(("127.0.0.1", 8768), timeout_seconds=0.1)
        probe = BlockingSocket()
        lane_order = [("ui", PRIMARY), ("wide", PRIMARY), ("narrow", PRIMARY),
                      ("ui", SECONDARY), ("wide", SECONDARY), ("narrow", SECONDARY)]
        lane_connections = {(feed, profile.name): connection
                            for (feed, profile), connection in zip(lane_order, connections)}

        def create_connection(*_args, **_kwargs):
            name = threading.current_thread().name
            if not name.startswith("cmip-"):
                return probe
            _, feed, profile = name.split("-", 2)
            return lane_connections[(feed, profile)]

        connection_patch = patch("zoompilot.feed_dispatcher.socket.create_connection",
                                 side_effect=create_connection)
        connection_patch.start()
        self.addCleanup(connection_patch.stop)
        self.assertTrue(publisher.connect())
        return publisher

    def wait_for(self, predicate, message):
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.005)
        self.fail(message)

    def test_synthetic_boottime_mapping_is_not_enabled_for_real_publisher(self):
        synthetic = CMIPPublisher(("127.0.0.1", 8768), synthetic_test=True)
        production = CMIPPublisher(("127.0.0.1", 8768), synthetic_test=False)
        with (patch("zoompilot.feed_dispatcher.time.CLOCK_BOOTTIME", None, create=True),
              patch("zoompilot.feed_dispatcher.time.monotonic_ns", return_value=1_000_000_000)):
            captured_at_ns = 900_000_000
            self.assertTrue(synthetic._is_fresh(captured_at_ns, "boottime_ns"))
            self.assertFalse(production._is_fresh(captured_at_ns, "boottime_ns"))

    def test_blocked_writer_does_not_block_other_stream_enqueues_and_resyncs_after_p_drop(self):
        ui_connection = BlockingSocket(block_first=True)
        wide_connection = BlockingSocket()
        narrow_connection = BlockingSocket()
        publisher = self.start_publisher(ui_connection, wide_connection, narrow_connection)
        try:
            self.assertTrue(publisher.publish(cmip_record("ui", kind="idr", sequence=1)))
            self.assertTrue(ui_connection.entered.wait(1), "writer did not enter blocked send")
            start = time.monotonic()
            self.assertTrue(publisher.publish(cmip_record("ui", kind="p", sequence=2)))
            self.assertTrue(publisher.publish(cmip_record("ui", kind="p", sequence=3)))
            self.assertTrue(publisher.publish(cmip_record("wide", kind="idr", sequence=1)))
            self.assertTrue(publisher.publish(cmip_record("narrow", kind="idr", sequence=1)))
            self.assertLess(time.monotonic() - start, 0.1, "dispatch enqueue waited on socket I/O")
            self.assertEqual(publisher.take_keyframe_requests(), {("ui", PRIMARY)})
            self.wait_for(lambda: wide_connection.sent and narrow_connection.sent,
                          "sibling feed workers did not send while UI was stalled")
            self.assertEqual([(item.feed_id, item.sequence) for item in wide_connection.sent], [("wide", 1)])
            self.assertEqual([(item.feed_id, item.sequence) for item in narrow_connection.sent], [("narrow", 1)])

            # Once the gap was detected, no P can follow the unsent IDR until
            # another IDR establishes a clean decoder chain.
            self.assertTrue(publisher.publish(cmip_record("ui", kind="p", sequence=4)))
            self.assertTrue(publisher.publish(cmip_record("ui", kind="idr", sequence=5)))
            ui_connection.release.set()
            self.wait_for(lambda: len(ui_connection.sent) == 2
                          and publisher._streams[("ui", PRIMARY)].decoder_ready,
                          "resync IDR was not sent and admitted")
            self.assertTrue(publisher.publish(cmip_record("ui", kind="p", sequence=6)))
            self.wait_for(lambda: len(ui_connection.sent) == 3, "P after fresh IDR was not sent")
            self.assertEqual([(item.kind, item.sequence) for item in ui_connection.sent[-2:]],
                             [("idr", 5), ("p", 6)])
        finally:
            publisher.close()

    def test_demand_and_epoch_cleanup_remove_stale_pending_records(self):
        ui_connection = BlockingSocket(block_first=True)
        wide_connection = BlockingSocket()
        publisher = self.start_publisher(ui_connection, wide_connection)
        try:
            publisher.publish(cmip_record("ui", kind="idr", sequence=1))
            self.assertTrue(ui_connection.entered.wait(1))
            publisher.publish(cmip_record("wide", kind="idr", sequence=1))
            dispatcher = FeedDispatcher(FakeCoordinator({}), publisher, encoder="unused", synthetic_test=True)
            dispatcher.reconcile(demand("ui"))
            self.assertFalse(publisher._streams[("wide", PRIMARY)].active)
            self.assertIn(("ui", PRIMARY), publisher._streams)
            self.assertNotIn(("wide", PRIMARY), publisher._keyframe_requests)
            # A new epoch replaces old pending data and starts at IDR again.
            publisher.publish(cmip_record("ui", kind="p", sequence=2, epoch="epoch-2"))
            publisher.publish(cmip_record("ui", kind="idr", sequence=3, epoch="epoch-2"))
            self.assertEqual(publisher._streams[("ui", PRIMARY)].pending[2], "idr")
            publisher.reset_stream("ui", PRIMARY)
            self.assertIsNone(publisher._streams[("ui", PRIMARY)].pending)
            self.assertTrue(publisher._streams[("ui", PRIMARY)].awaiting_idr)
        finally:
            ui_connection.release.set()
            publisher.close()

    def test_stale_queued_access_unit_is_skipped_and_requests_idr(self):
        connection = BlockingSocket(block_first=True)
        publisher = self.start_publisher(connection)
        freshness = iter((True, False, True))
        try:
            with patch.object(CMIPPublisher, "_is_fresh", side_effect=lambda *_: next(freshness)):
                publisher.publish(cmip_record("ui", kind="idr", sequence=1))
                self.assertTrue(connection.entered.wait(1))
                publisher.publish(cmip_record("ui", kind="p", sequence=2, captured_at_ns=1))
                connection.release.set()
                self.wait_for(lambda: publisher._streams[("ui", PRIMARY)].awaiting_idr,
                              "stale queued P frame did not force IDR recovery")
                self.assertEqual(len(connection.sent), 1, "stale P frame reached the transport")
                self.assertEqual(publisher.take_keyframe_requests(), {("ui", PRIMARY)})
                publisher.publish(cmip_record("ui", kind="idr", sequence=3))
                self.wait_for(lambda: len(connection.sent) == 2, "fresh IDR was not sent")
                self.assertEqual([frame.kind for frame in connection.sent], ["idr", "idr"])
        finally:
            publisher.close()

    def test_socket_write_failure_isolated_to_one_feed_and_requests_its_idr(self):
        ui_connection = BlockingSocket(fail=True)
        wide_connection = BlockingSocket()
        publisher = self.start_publisher(ui_connection, wide_connection)
        try:
            self.assertTrue(publisher.publish(cmip_record("ui")))
            self.wait_for(lambda: publisher._streams[("ui", PRIMARY)].failure is not None,
                          "UI socket failure was not retained for its own stream")
            self.assertIsNone(publisher.failure, "one feed failure invalidated the whole bridge generation")
            self.assertTrue(publisher.publish(cmip_record("wide", kind="idr", sequence=1)))
            self.wait_for(lambda: len(wide_connection.sent) == 1,
                          "UI socket failure blocked an unrelated Wide stream")
            self.assertEqual(publisher.take_keyframe_requests(), {("ui", PRIMARY)})
        finally:
            publisher.close()


class FakePersistentSession:
    instances = []
    fail_width = None

    def __init__(self, *, width, height, fps, encoder, ffmpeg, synthetic_test, pixel_format, output_size,
                 completion_clock=None):
        self.width, self.fps = width, fps
        self.output_size = output_size
        self.completion_clock = completion_clock
        self.pixels = None
        self.is_reaped = True
        self.outputs = deque()
        self.closed = False
        self.started = False
        self.keyframe_requests = 0
        self.instances.append(self)

    def start(self):
        if self.width == self.fail_width:
            raise FFmpegBackendError("synthetic encoder startup failure")
        self.started = True

    def submit(self, rgba, *, sequence, captured_at_ns, epoch):
        self.pixels = rgba
        self.outputs.append(_EncodedOutput(sequence, captured_at_ns, epoch,
                                           "idr", b"\x00\x00\x00\x01\x67\x42\xe0\x1f\x00\x00\x00\x01\x68\xce",
                                           b"\x00\x00\x00\x01\x65\x01",
                                           self.completion_clock() if self.completion_clock else None))
        return True

    def read_latest(self):
        return self.outputs.popleft() if self.outputs else None

    def close(self):
        self.closed = True

    def request_keyframe(self):
        self.keyframe_requests += 1

    @property
    def reaped(self):
        return self.is_reaped


class NativeAdmissionBackoffTests(unittest.TestCase):
    class NativeSession:
        instances = []
        fail_wide_start = False
        stale_wide_once = False

        def __init__(self, **kwargs):
            self.feed_id = kwargs["feed_id"]
            self.output_size = kwargs.get("output_size") or (kwargs["width"], kwargs["height"])
            self.started = False
            self.closed = False
            self.is_reaped = True
            self.epoch = None
            self.sample = None
            self.delivered_stale = False
            self.instances.append(self)

        def start(self):
            if self.feed_id == "wide" and type(self).fail_wide_start:
                type(self).fail_wide_start = False
                raise OSError("synthetic one-shot encoder start failure")
            self.started = True
            self.is_reaped = False

        def submit_frame(self, sample, *, epoch):
            self.sample = sample
            self.epoch = epoch
            return True

        def read_latest(self):
            if (self.feed_id == "wide" and type(self).stale_wide_once
                    and self.epoch is not None and not self.delivered_stale):
                self.delivered_stale = True
                return NativeEncodedOutput(
                    self.sample.sequence, time.monotonic_ns() - 1_000_000_000, self.epoch, "idr",
                    b"\x00\x00\x00\x01\x67\x42\xe0\x1f\x00\x00\x00\x01\x68\xce\x06\xe2",
                    b"\x00\x00\x00\x01\x65\x88",
                )
            return None

        def close(self):
            self.closed = True
            self.is_reaped = True

        @property
        def reaped(self):
            return self.is_reaped

    def make_dispatcher(self, coordinator):
        return FeedDispatcher(
            coordinator, FakePublisher(), encoder=None, encoder_backend="native-v4l2",
            encoder_binary="/fake/msm-v4l2-encoder-helper",
        )

    @staticmethod
    def decision_map(dispatcher):
        return {(row["feed"], row["profile"]): row
                for row in dispatcher.admission_snapshot()["profiles"]}

    def test_source_retry_backoff_yields_single_slot_and_retries_after_cooldown(self):
        clock = {"now": 100.0}

        class OneShotWideAcquireFailure(FakeCoordinator):
            failed = False

            def acquire(self, feed, profile):
                if feed == "wide" and not self.failed:
                    self.failed = True
                    raise OSError("synthetic source unavailable")
                return super().acquire(feed, profile)

        coordinator = OneShotWideAcquireFailure({
            "ui": [raw_ui(1), raw_ui(2)],
            "wide": [raw_nv12("wide", 1), raw_nv12("wide", 2)],
        })
        dispatcher = self.make_dispatcher(coordinator)
        demand_both = profile_demand(("wide", "primary", 8), ("ui", "primary", 1))
        with (patch("zoompilot.feed_dispatcher.time.monotonic", side_effect=lambda: clock["now"]),
              patch("zoompilot.feed_dispatcher.NativeV4L2Session", self.NativeSession)):
            self.NativeSession.instances = []
            self.NativeSession.fail_wide_start = False
            dispatcher.reconcile(demand_both)
            self.assertEqual(dispatcher._retry_after["wide"], 100.5)

            clock["now"] = 100.1
            dispatcher.reconcile(demand_both)
            rows = self.decision_map(dispatcher)
            self.assertEqual(rows[("wide", "primary")]["decision"], "retry_backoff")
            self.assertEqual(rows[("wide", "primary")]["admission_status"], "retry_backoff")
            self.assertEqual(rows[("ui", "primary")]["decision"], "selected")
            self.assertEqual(dispatcher._retry_after["wide"], 100.5,
                             "temporary admission deferral must not reset the source cooldown")
            dispatcher.dispatch_once()
            self.assertEqual([session.feed_id for session in self.NativeSession.instances], ["ui"])
            self.assertTrue(self.NativeSession.instances[0].started)

            # Once the cooldown expires and UI demand leaves, Wide is eligible
            # again and reuses the one bounded hardware slot.
            clock["now"] = 100.6
            dispatcher.reconcile(profile_demand(("wide", "primary", 8)))
            rows = self.decision_map(dispatcher)
            self.assertEqual(rows[("wide", "primary")]["decision"], "selected")
            self.assertNotIn("wide", dispatcher._retry_after)
            dispatcher.dispatch_once()
            self.assertEqual([session.feed_id for session in self.NativeSession.instances], ["ui", "wide"])
            self.assertTrue(self.NativeSession.instances[-1].started)
            self.assertLessEqual(dispatcher.admission_snapshot()["encoder_processes"], 1)
            dispatcher.close()

    def test_available_slot_starts_one_primary_while_other_primary_waits(self):
        class SlowReapSession(self.NativeSession):
            instances = []

            def close(self):
                self.closed = True

        coordinator = FakeCoordinator({
            "ui": [raw_ui(1)],
            "wide": [raw_nv12("wide", 1)],
            "narrow": [raw_nv12("narrow", 1), raw_nv12("narrow", 2)],
        })
        dispatcher = self.make_dispatcher(coordinator)
        self.addCleanup(dispatcher.close)
        with (patch.object(dispatcher, "_encoder_capacity", return_value=2),
              patch("zoompilot.feed_dispatcher.NativeV4L2Session", SlowReapSession)):
            dispatcher.reconcile(profile_demand(("ui", "primary", 1)))
            dispatcher.dispatch_once()
            previous = SlowReapSession.instances[0]

            dispatcher.reconcile(profile_demand(("wide", "primary", 1), ("narrow", "primary", 1)))
            self.assertTrue(previous.closed)
            self.assertFalse(previous.reaped)
            dispatcher.dispatch_once()
            self.assertEqual([s.feed_id for s in SlowReapSession.instances], ["ui", "wide"])
            self.assertEqual(dispatcher.admission_snapshot()["encoder_processes"], 2)
            self.assertEqual(self.decision_map(dispatcher)[("narrow", "primary")]["encoder_state"],
                             "waiting_for_reap")

            previous.is_reaped = True
            dispatcher.dispatch_once()
            self.assertEqual([s.feed_id for s in SlowReapSession.instances], ["ui", "wide", "narrow"])
            self.assertEqual(dispatcher.admission_snapshot()["encoder_processes"], 2)

    def test_startup_pli_is_satisfied_by_first_idr_before_signalling_helper(self):
        class StartupSession(self.NativeSession):
            instances = []

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.outputs = deque()
                self.keyframe_requests = 0

            def submit_frame(self, sample, *, epoch):
                super().submit_frame(sample, epoch=epoch)
                self.outputs.append(NativeEncodedOutput(
                    sample.sequence, sample.captured_at_ns, epoch, "idr",
                    b"\x00\x00\x00\x01\x67\x42\xe0\x1f"
                    b"\x00\x00\x00\x01\x68\xce\x06\xe2",
                    b"\x00\x00\x00\x01\x65\x88",
                ))
                return True

            def read_latest(self):
                return self.outputs.popleft() if self.outputs else None

            def request_keyframe(self):
                if self.closed:
                    raise RuntimeError("closed")
                self.keyframe_requests += 1

        coordinator = FakeCoordinator({"ui": [raw_ui(1), raw_ui(2), raw_ui(3)]})
        publisher = FakePublisher()
        dispatcher = self.make_dispatcher(coordinator)
        dispatcher.publisher = publisher
        request = {
            "feeds": [{"id": "ui", "profile": "primary", "subscribers": 1}],
            "keyframe_requests": [{"feed": "ui", "profile": "primary"}],
        }
        with patch("zoompilot.feed_dispatcher.NativeV4L2Session", StartupSession):
            StartupSession.instances = []
            dispatcher.reconcile(request)
            dispatcher.dispatch_once()
            session = StartupSession.instances[0]
            self.assertTrue(session.started)
            self.assertEqual(session.keyframe_requests, 0,
                             "startup PLI must not signal before a validated first IDR")
            self.assertIn(("ui", PRIMARY), dispatcher._pending_keyframes)

            dispatcher.dispatch_once()
            self.assertEqual([record.kind for record in publisher.records], ["idr"])
            self.assertIn(PRIMARY, dispatcher.active["ui"].ready_profiles)
            self.assertNotIn(("ui", PRIMARY), dispatcher._pending_keyframes,
                             "the published startup IDR satisfies the coalesced PLI")

            dispatcher.reconcile(request)
            self.assertEqual(session.keyframe_requests, 1,
                             "a later PLI after decoder readiness must signal normally")

            state = dispatcher.active["ui"]
            dispatcher._close_encoder("ui", state, PRIMARY)
            state.last_submitted.pop(PRIMARY, None)
            self.assertNotIn(PRIMARY, state.ready_profiles,
                             "a replacement helper must not inherit old readiness")
            dispatcher.reconcile(request)
            dispatcher.dispatch_once()
            replacement = StartupSession.instances[-1]
            self.assertIsNot(replacement, session)
            self.assertEqual(replacement.keyframe_requests, 0,
                             "a PLI for a replacement helper must wait for its own first IDR")
            self.assertIn(("ui", PRIMARY), dispatcher._pending_keyframes)

            publisher_feedback = iter((set(), {("ui", PRIMARY)}))
            publisher.take_keyframe_requests = lambda: next(publisher_feedback, set())
            dispatcher.dispatch_once()
            self.assertEqual(replacement.keyframe_requests, 1,
                             "the startup IDR must not swallow newer publisher feedback")
        dispatcher.close()

    def test_encoder_retry_backoff_yields_slot_and_survives_profile_release(self):
        clock = {"now": 200.0}
        coordinator = FakeCoordinator({
            "ui": [raw_ui(1), raw_ui(2)],
            "wide": [raw_nv12("wide", 1), raw_nv12("wide", 2)],
        })
        dispatcher = self.make_dispatcher(coordinator)
        demand_both = profile_demand(("wide", "primary", 8), ("ui", "primary", 1))
        with (patch("zoompilot.feed_dispatcher.time.monotonic", side_effect=lambda: clock["now"]),
              patch("zoompilot.feed_dispatcher.NativeV4L2Session", self.NativeSession)):
            self.NativeSession.instances = []
            self.NativeSession.fail_wide_start = True
            dispatcher.reconcile(demand_both)
            dispatcher.dispatch_once()
            self.assertEqual(dispatcher._profile_retry_after[("wide", PRIMARY)], 200.5)
            self.assertTrue(self.NativeSession.instances[0].closed)

            clock["now"] = 200.1
            dispatcher.reconcile(demand_both)
            rows = self.decision_map(dispatcher)
            self.assertEqual(rows[("wide", "primary")]["decision"], "retry_backoff")
            self.assertEqual(rows[("ui", "primary")]["decision"], "selected")
            self.assertEqual(dispatcher._profile_retry_after[("wide", PRIMARY)], 200.5,
                             "releasing a cooling profile must preserve its deadline")
            dispatcher.dispatch_once()
            self.assertEqual([session.feed_id for session in self.NativeSession.instances], ["wide", "ui"])
            self.assertTrue(self.NativeSession.instances[-1].started)

            # Re-admission occurs after the bounded deadline once competing
            # demand leaves, without changing the hardware session ceiling.
            clock["now"] = 200.6
            dispatcher.reconcile(profile_demand(("wide", "primary", 8)))
            self.assertNotIn(("wide", PRIMARY), dispatcher._profile_retry_after)
            self.assertEqual(self.decision_map(dispatcher)[("wide", "primary")]["decision"], "selected")
            dispatcher.dispatch_once()
            self.assertEqual([session.feed_id for session in self.NativeSession.instances],
                             ["wide", "ui", "wide"])
            self.assertTrue(self.NativeSession.instances[-1].started)
            self.assertLessEqual(dispatcher.admission_snapshot()["encoder_processes"], 1)
            dispatcher.close()

    def test_stale_encoder_output_backoff_yields_slot_to_healthy_primary(self):
        clock = {"now": 300.0}
        coordinator = FakeCoordinator({
            "ui": [raw_ui(1), raw_ui(2)],
            "wide": [raw_nv12("wide", 1), raw_nv12("wide", 2)],
        })
        dispatcher = self.make_dispatcher(coordinator)
        demand_both = profile_demand(("wide", "primary", 8), ("ui", "primary", 1))
        with (patch("zoompilot.feed_dispatcher.time.monotonic", side_effect=lambda: clock["now"]),
              patch("zoompilot.feed_dispatcher.NativeV4L2Session", self.NativeSession)):
            self.NativeSession.instances = []
            self.NativeSession.fail_wide_start = False
            self.NativeSession.stale_wide_once = True
            dispatcher.reconcile(demand_both)
            dispatcher.dispatch_once()  # Start Wide and submit its first sample.
            dispatcher.dispatch_once()  # Reject the stale AU and retire Wide.
            self.assertEqual(dispatcher.last_errors["wide"], "stale_encoder_output")
            self.assertTrue(self.NativeSession.instances[0].closed)
            self.assertEqual(dispatcher._profile_retry_after[("wide", PRIMARY)], 300.5)

            clock["now"] = 300.1
            dispatcher.reconcile(demand_both)
            rows = self.decision_map(dispatcher)
            self.assertEqual(rows[("wide", "primary")]["decision"], "retry_backoff")
            self.assertEqual(rows[("ui", "primary")]["decision"], "selected")
            dispatcher.dispatch_once()
            self.assertEqual([session.feed_id for session in self.NativeSession.instances], ["wide", "ui"])
            self.assertTrue(self.NativeSession.instances[-1].started)

            clock["now"] = 300.6
            dispatcher.reconcile(profile_demand(("wide", "primary", 8)))
            self.assertNotIn(("wide", PRIMARY), dispatcher._profile_retry_after)
            self.assertEqual(self.decision_map(dispatcher)[("wide", "primary")]["decision"], "selected")
            dispatcher.dispatch_once()
            self.assertTrue(self.NativeSession.instances[-1].started)
            self.assertLessEqual(dispatcher.admission_snapshot()["encoder_processes"], 1)
            dispatcher.close()


class KeyframeFeedbackTests(unittest.TestCase):
    def test_parse_and_deliver_only_matching_public_feed_demand(self):
        self.assertEqual(_parse_keyframe_requests({"keyframe_requests": [
            {"feed": "wide", "profile": "primary"},
            {"feed": "driver", "profile": "primary"},
            {"feed": "ui", "profile": "unknown"},
            {"feed": "narrow", "profile": "secondary"},
        ]}), {("wide", PRIMARY), ("narrow", SECONDARY)})

        session = FakePersistentSession(width=64, height=64, fps=20, encoder="fake", ffmpeg="",
                                        synthetic_test=True, pixel_format="rgba", output_size=None)
        dispatcher = FeedDispatcher(FakeCoordinator({}), object(), encoder="test-backend",
                                    encoder_backend="ffmpeg-synthetic", synthetic_test=True)
        dispatcher.active["wide"] = _ActiveFeed(
            lease=("wide", PRIMARY, 1), profiles={PRIMARY: 1}, last_sent={},
            last_submitted={}, ready_profiles=set(), encoders={PRIMARY: session},
            epochs={}, profile_retry={},
        )
        dispatcher.reconcile({
            "feeds": [{"id": "wide", "profile": "primary", "subscribers": 1}],
            "keyframe_requests": [{"feed": "wide", "profile": "primary"}],
        })
        self.assertEqual(session.keyframe_requests, 1)
        self.assertFalse(dispatcher._pending_keyframes)

    def test_keyframe_request_waits_for_encoder_and_drops_after_demand_off(self):
        dispatcher = FeedDispatcher(FakeCoordinator({}), object(), encoder="test-backend",
                                    encoder_backend="ffmpeg-synthetic", synthetic_test=True)
        state = _ActiveFeed(
            lease=("ui", PRIMARY, 1), profiles={PRIMARY: 1}, last_sent={},
            last_submitted={}, ready_profiles=set(), encoders={}, epochs={}, profile_retry={},
        )
        dispatcher.active["ui"] = state
        dispatcher.reconcile({
            "feeds": [{"id": "ui", "profile": "primary", "subscribers": 1}],
            "keyframe_requests": [{"feed": "ui", "profile": "primary"}],
        })
        self.assertIn(("ui", PRIMARY), dispatcher._pending_keyframes)
        dispatcher.reconcile({"feeds": [], "keyframe_requests": []})
        self.assertFalse(dispatcher._pending_keyframes)

    def test_encoder_without_keyframe_control_is_not_reported_as_recovered(self):
        class NoKeyframeControl(FakePersistentSession):
            request_keyframe = None

        dispatcher = FeedDispatcher(FakeCoordinator({}), object(), encoder="test-backend",
                                    encoder_backend="ffmpeg-synthetic", synthetic_test=True)
        dispatcher.active["wide"] = _ActiveFeed(
            lease=("wide", PRIMARY, 1), profiles={PRIMARY: 1}, last_sent={},
            last_submitted={}, ready_profiles=set(), encoders={PRIMARY: NoKeyframeControl(
                width=64, height=64, fps=20, encoder="test-backend", ffmpeg="",
                synthetic_test=True, pixel_format="nv12", output_size=None,
            )}, epochs={}, profile_retry={},
        )
        dispatcher.reconcile({
            "feeds": [{"id": "wide", "profile": "primary", "subscribers": 1}],
            "keyframe_requests": [{"feed": "wide", "profile": "primary"}],
        })
        self.assertEqual(dispatcher.last_errors["wide"], "encoder_keyframe_request_unsupported")
        self.assertFalse(dispatcher._pending_keyframes)


class FakeNativeBitrateSession:
    def __init__(self, bitrate_bps):
        self.bitrate_bps = bitrate_bps
        self.calls = []
        self.reaped = False
        self._lock = threading.Lock()
        self._expected_calls = deque()
        self.closed_event = threading.Event()
        self.fail_next = False

    def expect_call(self):
        """Register a completion signal before queuing asynchronous work."""
        event = threading.Event()
        with self._lock:
            self._expected_calls.append(event)
        return event

    def set_bitrate(self, bitrate_bps):
        with self._lock:
            self.calls.append(bitrate_bps)
            fail = self.fail_next
            self.fail_next = False
            if fail:
                event = self._expected_calls.popleft() if self._expected_calls else None
                if event is not None:
                    event.set()
                raise RuntimeError("synthetic bitrate rejection; prior rate retained")
            self.bitrate_bps = bitrate_bps
            event = self._expected_calls.popleft() if self._expected_calls else None
        if event is not None:
            event.set()
        return bitrate_bps

    def close(self):
        self.reaped = True
        self.closed_event.set()

    def wait_for_call(self, event):
        self.assert_event(event, "native bitrate worker did not complete the update")

    @staticmethod
    def assert_event(event, message):
        if not event.wait(1.0):
            raise AssertionError(message)

    def call_count(self):
        with self._lock:
            return len(self.calls)


class ReceiverBitrateFeedbackTests(unittest.TestCase):
    def setUp(self):
        FakePersistentSession.instances = []
        self.session = FakeNativeBitrateSession(1_200_000)
        self.coordinator = FakeCoordinator({})
        self.dispatcher = FeedDispatcher(
            self.coordinator, FakePublisher(), encoder="unused",
            encoder_binary=Path("/synthetic/native-helper"),
        )
        self.dispatcher.active["ui"] = _ActiveFeed(
            lease=("ui", PRIMARY, 1), profiles={PRIMARY: 2}, last_sent={},
            last_submitted={}, ready_profiles={PRIMARY}, encoders={PRIMARY: self.session},
            epochs={}, profile_retry={},
        )

    def tearDown(self):
        self.dispatcher.close()
        self.assertTrue(self.session.closed_event.wait(1.0),
                        "dispatcher teardown did not release the fake native session")

    @staticmethod
    def feedback(*, feed="ui", profile="primary", loss=250_000, reporters=1,
                 subscribers=2, revision=1, age_ms=0, source="dtls-srtp-rtcp-rr"):
        return {
            "source": source, "feed": feed, "profile": profile,
            "worst_loss_ppm": loss, "reporters": reporters,
            "subscribers": subscribers, "revision": revision, "age_ms": age_ms,
        }

    def reconcile_feedback(self, rows):
        self.dispatcher.reconcile({
            "feeds": [{"id": "ui", "profile": "primary", "subscribers": 2}],
            "receiver_feedback": rows,
        })

    def wait_for_worker(self):
        self.dispatcher._bitrate_work.join()

    def test_feedback_before_new_generation_idr_is_drained_not_applied(self):
        active = self.dispatcher.active["ui"]
        old_session = self.session
        new_session = FakeNativeBitrateSession(1_200_000)
        self.session = new_session
        active.encoders[PRIMARY] = new_session
        active.ready_profiles.clear()
        old_session.close()
        new_session.fail_next = True
        self.dispatcher._receiver_rate[("ui", PRIMARY)] = _ReceiverRateState(
            session=old_session, base_bps=1_200_000, current_bps=900_000,
            minimum_bps=300_000, last_revision=16,
        )
        surviving_report = self.feedback(revision=17, loss=250_000)

        self.reconcile_feedback([surviving_report])
        self.wait_for_worker()
        rate = self.dispatcher._receiver_rate[("ui", PRIMARY)]
        self.assertIs(rate.session, new_session,
                      "the receiver state from the replaced helper must be discarded")
        self.assertEqual(new_session.call_count(), 0,
                         "unready generation must not send a control and risk its ack deadline")
        self.assertEqual(rate.last_revision, 17,
                         "feedback observed before the first IDR must be drained")

        active.ready_profiles.add(PRIMARY)  # Dispatcher has now published the validated IDR.
        self.reconcile_feedback([surviving_report])
        self.wait_for_worker()
        self.assertEqual(new_session.call_count(), 0,
                         "the old generation's still-fresh report is not new evidence")

        new_session.fail_next = False
        fresh = self.feedback(revision=18, loss=250_000)
        self.reconcile_feedback([fresh])
        self.wait_for_worker()
        self.reconcile_feedback([fresh])
        self.assertEqual(new_session.calls, [900_000])

    def test_fresh_distinct_loss_revisions_are_cadenced_and_duplicates_ignored(self):
        now = [10.0]
        with patch("zoompilot.feed_dispatcher.time.monotonic", side_effect=lambda: now[0]):
            first = self.feedback(revision=1, loss=60_000)
            self.reconcile_feedback([first])
            self.wait_for_worker()
            self.reconcile_feedback([first])  # Consume the worker result.
            self.assertEqual(self.session.call_count(), 0,
                             "one high-loss report is insufficient to lower bitrate")

            # A repeated report cannot be counted as new evidence.
            now[0] += 0.1
            self.reconcile_feedback([first])
            self.wait_for_worker()
            self.assertEqual(self.session.call_count(), 0)

            # A second distinct high-loss report permits the first decrease.
            now[0] += 0.1
            first_done = self.session.expect_call()
            self.reconcile_feedback([self.feedback(revision=2, loss=60_000)])
            self.session.wait_for_call(first_done)
            self.wait_for_worker()
            self.assertEqual(self.session.call_count(), 1)
            lowered = self.session.bitrate_bps
            self.assertLess(lowered, 1_200_000)

            # A fresh high-loss revision inside the control cadence is deferred.
            now[0] += 0.1
            self.reconcile_feedback([self.feedback(revision=3, loss=60_000)])
            self.wait_for_worker()
            self.assertEqual(self.session.call_count(), 1)

            # Duplicates remain ignored after the cadence window as well.
            now[0] += 120
            self.reconcile_feedback([self.feedback(revision=3, loss=60_000)])
            self.wait_for_worker()
            self.assertEqual(self.session.call_count(), 1)

            # The later distinct report completes the pair and triggers one more update.
            now[0] += 0.1
            next_done = self.session.expect_call()
            self.reconcile_feedback([self.feedback(revision=4, loss=60_000)])
            self.session.wait_for_call(next_done)
            self.wait_for_worker()
            self.reconcile_feedback([self.feedback(revision=4, loss=60_000)])  # Consume worker result.
            self.assertEqual(self.session.call_count(), 2)
            self.assertLess(self.session.bitrate_bps, lowered)

    def test_low_loss_recovers_only_with_fresh_reports_from_all_subscribers(self):
        now = [20.0]
        with patch("zoompilot.feed_dispatcher.time.monotonic", side_effect=lambda: now[0]):
            self.reconcile_feedback([self.feedback(revision=1, loss=60_000, reporters=1)])
            self.wait_for_worker()
            self.assertEqual(self.session.call_count(), 0)
            lower_done = self.session.expect_call()
            self.reconcile_feedback([self.feedback(revision=2, loss=60_000, reporters=1)])
            self.session.wait_for_call(lower_done)
            self.wait_for_worker()
            self.reconcile_feedback([self.feedback(revision=2, loss=60_000, reporters=1)])
            lowered = self.session.bitrate_bps
            self.assertLess(lowered, 1_200_000)

            now[0] += 120
            self.reconcile_feedback([self.feedback(revision=3, loss=0, reporters=1)])
            self.wait_for_worker()
            self.assertEqual(self.session.call_count(), 1)
            self.assertEqual(self.session.bitrate_bps, lowered,
                             "partial low-loss reports must not raise bitrate")

            now[0] += 120
            self.reconcile_feedback([self.feedback(revision=4, loss=0, reporters=2)])
            self.wait_for_worker()
            self.assertEqual(self.session.call_count(), 1,
                             "recovery must wait through a low-loss hold period")

            now[0] += 16
            recovery_done = self.session.expect_call()
            self.reconcile_feedback([self.feedback(revision=5, loss=0, reporters=2)])
            self.session.wait_for_call(recovery_done)
            self.wait_for_worker()
            self.reconcile_feedback([self.feedback(revision=5, loss=0, reporters=2)])
            self.assertGreater(self.session.bitrate_bps, lowered,
                               "complete fresh low-loss reports should permit slow recovery")

    def test_stale_missing_malformed_or_untrusted_feedback_is_ignored(self):
        invalid = [
            self.feedback(revision=1, age_ms=10_000),
            self.feedback(revision=2, source="client-supplied-rr"),
            self.feedback(revision="3"),
            self.feedback(revision=4, loss=-1),
            self.feedback(revision=5, reporters=0),
            self.feedback(revision=6, reporters=3),
            self.feedback(revision=0),
            self.feedback(feed="driver", revision=6),
            self.feedback(feed="wide", revision=7),
            self.feedback(profile="secondary", revision=7),
        ]
        for row in invalid:
            with self.subTest(row=row):
                self.reconcile_feedback([row])
                self.wait_for_worker()
        duplicate = self.feedback(revision=20)
        self.reconcile_feedback([duplicate, duplicate])
        malformed_first = self.feedback(revision="bad")
        self.reconcile_feedback([malformed_first, self.feedback(revision=21)])
        self.reconcile_feedback([self.feedback(profile={"unexpected": "mapping"})])
        self.wait_for_worker()
        self.reconcile_feedback([])
        self.wait_for_worker()
        self.assertEqual(self.session.call_count(), 0)
        self.assertEqual(self.session.bitrate_bps, 1_200_000)

    def test_control_rejection_disables_retries_for_this_encoder_session(self):
        now = [30.0]
        self.session.fail_next = True
        with patch("zoompilot.feed_dispatcher.time.monotonic", side_effect=lambda: now[0]):
            first = self.feedback(revision=1, loss=60_000)
            self.reconcile_feedback([first])
            self.wait_for_worker()
            self.reconcile_feedback([first])  # Consume the failed result.
            self.session.expect_call()
            self.reconcile_feedback([self.feedback(revision=2, loss=60_000)])
            self.wait_for_worker()
            self.reconcile_feedback([self.feedback(revision=2, loss=60_000)])
            self.assertEqual(self.session.bitrate_bps, 1_200_000)
            self.assertEqual(self.dispatcher.last_errors.get("ui"), "native_bitrate_update_failed")

            now[0] += 120
            self.reconcile_feedback([self.feedback(revision=3, loss=250_000)])
            self.wait_for_worker()
            self.assertEqual(self.session.call_count(), 1,
                             "a rejected control must not be retried for this encoder lifetime")
            self.assertEqual(self.session.bitrate_bps, 1_200_000)


class FeedDispatcherTests(unittest.TestCase):
    def test_installed_mici_control_socket_reaches_go_child_command(self):
        socket_path = Path("/data/5w-comma-mirror-webrtc/private/mici.sock")
        process = MirrorIntegrationProcess(go_binary="/sender/mirror-integration",
                                           workdir="/sender", mici_socket=socket_path)
        command = process.command()
        index = command.index("--mici-socket")
        self.assertEqual(command[index + 1], str(socket_path))

    def setUp(self):
        FakePersistentSession.instances = []
        FakePersistentSession.fail_width = None

    def test_probe_encode_is_rejected_before_dispatcher_or_hardware_setup(self):
        stderr = io.StringIO()
        with (patch("zoompilot.feed_dispatcher._run_generation") as run_generation,
              patch("zoompilot.feed_dispatcher.validate_helper_runtime") as validate_helper,
              patch("zoompilot.ffmpeg_backend.probe_backend") as probe_backend,
              redirect_stderr(stderr)):
            with self.assertRaises(SystemExit) as raised:
                dispatcher_main(["--probe-encode"])

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--probe-encode is not implemented", stderr.getvalue())
        run_generation.assert_not_called()
        validate_helper.assert_not_called()
        probe_backend.assert_not_called()

    def test_ui_uses_demand_owned_session_and_emits_typed_cmip(self):
        coordinator = FakeCoordinator({"ui": [raw_ui()]})
        publisher = FakePublisher()
        dispatcher = FeedDispatcher(coordinator, publisher, encoder="libx264", synthetic_test=True)
        with patch("zoompilot.ffmpeg_backend.PersistentH264Session", FakePersistentSession):
            dispatcher.reconcile(demand("ui"))
            self.assertEqual(dispatcher.dispatch_once(), 0)
            self.assertEqual(len(FakePersistentSession.instances), 1)
            self.assertEqual(FakePersistentSession.instances[0].fps, PRIMARY.fps)
            self.assertEqual(dispatcher.dispatch_once(), 1)
            self.assertEqual(publisher.records[0].feed_id, "ui")
            self.assertEqual(publisher.records[0].kind, "idr")
            self.assertEqual(publisher.records[0].sequence, 1)
            self.assertEqual(publisher.records[0].clock_domain, "monotonic_ns")
            dispatcher.reconcile({"feeds": []})
            self.assertTrue(FakePersistentSession.instances[0].closed)
            self.assertEqual(len(coordinator.released), 1)

    def test_ui_encoder_start_failure_does_not_block_passive_road_feed(self):
        FakePersistentSession.fail_width = 64
        coordinator = FakeCoordinator({"ui": [raw_ui()], "wide": [h264_wide()]})
        publisher = FakePublisher()
        dispatcher = FeedDispatcher(coordinator, publisher, encoder="libx264", synthetic_test=True)
        with patch("zoompilot.ffmpeg_backend.PersistentH264Session", FakePersistentSession):
            dispatcher.reconcile(demand("ui", "wide"))
            self.assertEqual(dispatcher.dispatch_once(), 1)
        self.assertEqual([unit.feed_id for unit in publisher.records], ["wide"])
        self.assertEqual(dispatcher.last_errors["ui"], "FFmpegBackendError")
        self.assertFalse(dispatcher.active["ui"].encoders)

    def test_unnegotiated_encoder_sps_is_closed_before_cmip_publication(self):
        class HighProfileSession(FakePersistentSession):
            def submit(self, pixels, *, sequence, captured_at_ns, epoch):
                super().submit(pixels, sequence=sequence, captured_at_ns=captured_at_ns, epoch=epoch)
                output = self.outputs.pop()
                self.outputs.append(replace(
                    output,
                    config=b"\x00\x00\x00\x01\x67\x64\x00\x1f"
                           b"\x00\x00\x00\x01\x68\xce",
                ))
                return True

        coordinator = FakeCoordinator({"ui": [raw_ui()]})
        publisher = FakePublisher()
        dispatcher = FeedDispatcher(coordinator, publisher, encoder="libx264", synthetic_test=True)
        with patch("zoompilot.ffmpeg_backend.PersistentH264Session", HighProfileSession):
            dispatcher.reconcile(demand("ui"))
            dispatcher.dispatch_once()
            self.assertEqual(dispatcher.dispatch_once(), 0)
        self.assertFalse(publisher.records)
        self.assertEqual(dispatcher.last_errors["ui"], "encoder_profile_incompatible")
        self.assertFalse(dispatcher.active["ui"].encoders)

    def test_ui_sequence_epoch_reset_closes_old_encoder_before_draining(self):
        coordinator = FakeCoordinator({"ui": [raw_ui(4), raw_ui(1)]})
        publisher = FakePublisher()
        dispatcher = FeedDispatcher(coordinator, publisher, encoder="libx264", synthetic_test=True)
        with patch("zoompilot.ffmpeg_backend.PersistentH264Session", FakePersistentSession):
            dispatcher.reconcile(demand("ui"))
            dispatcher.dispatch_once()
            first = FakePersistentSession.instances[0]
            old_epoch = dispatcher.active["ui"].epochs[PRIMARY]
            dispatcher.dispatch_once()
            self.assertTrue(first.closed)
            self.assertNotEqual(dispatcher.active["ui"].epochs[PRIMARY], old_epoch)
            self.assertFalse(publisher.records, "queued AU from the retired sequence epoch must not escape")
            dispatcher.dispatch_once()
            self.assertEqual(publisher.records[0].sequence, 1)
            self.assertNotEqual(publisher.records[0].epoch, old_epoch)
            dispatcher.close()

    def test_divergent_primary_admission_is_deterministic_and_shares_feed_profiles(self):
        # Client A is UI-primary, client B is Wide-primary. Their merged
        # demand has five unique public feed/profile pairs; Narrow secondary
        # has the largest shared subscriber group.
        rows = [
            ("ui", "primary", 1), ("ui", "secondary", 1),
            ("wide", "primary", 1), ("wide", "secondary", 1),
            ("narrow", "secondary", 2),
        ]
        coordinator = FakeCoordinator({
            "ui": [raw_ui()], "wide": [raw_nv12("wide")], "narrow": [raw_nv12("narrow")],
        })
        publisher = FakePublisher()
        dispatcher = FeedDispatcher(coordinator, publisher, encoder="libx264", synthetic_test=True)
        with patch("zoompilot.ffmpeg_backend.PersistentH264Session", FakePersistentSession):
            dispatcher.reconcile(profile_demand(*rows))
            first = dispatcher.admission_snapshot()
            dispatcher.reconcile(profile_demand(*reversed(rows)))
            second = dispatcher.admission_snapshot()
            self.assertEqual(first["profiles"], second["profiles"], "row order must not affect admission")
            decisions = {(row["feed"], row["profile"]): row["decision"] for row in first["profiles"]}
            self.assertEqual(decisions, {
                ("ui", "primary"): "selected",
                ("ui", "secondary"): "capacity_exhausted",
                ("wide", "primary"): "selected",
                ("wide", "secondary"): "capacity_exhausted",
                ("narrow", "secondary"): "selected",
            })
            self.assertTrue(all(row["fps_status"] == "target_not_measured" for row in first["profiles"]))
            self.assertEqual({feed: set(state.profiles) for feed, state in dispatcher.active.items()}, {
                "ui": {PRIMARY}, "wide": {PRIMARY}, "narrow": {SECONDARY},
            })
            self.assertEqual(len(coordinator.acquired), 3, "one source lease per active feed, not per viewer")
            dispatcher.dispatch_once()
            # One source sample is enough to create each persistent worker.
            sessions = [session for state in dispatcher.active.values() for session in state.encoders.values()]
            self.assertEqual(len(sessions), 3)
            self.assertEqual(sorted(session.fps for session in sessions), [5, 20, 20])
            self.assertLessEqual(dispatcher.admission_snapshot()["encoder_processes"], 3)
            self.assertEqual(len(FakePersistentSession.instances), 3)
            self.assertTrue(all(session.started for session in sessions))
            self.assertEqual(
                {(row["feed"], row["profile"]) for row in dispatcher.admission_snapshot()["profiles"]
                 if row["decision"] == "capacity_exhausted"},
                {("ui", "secondary"), ("wide", "secondary")},
            )
            dispatcher.close()

    def test_primaries_do_not_starve_and_denied_secondary_recovers_after_demand_falls(self):
        coordinator = FakeCoordinator({
            "ui": [raw_ui()], "wide": [raw_nv12("wide")], "narrow": [raw_nv12("narrow")],
        })
        dispatcher = FeedDispatcher(coordinator, FakePublisher(), encoder="libx264", synthetic_test=True)
        five = profile_demand(
            ("ui", "primary", 1), ("ui", "secondary", 2),
            ("wide", "primary", 1), ("wide", "secondary", 1),
            ("narrow", "secondary", 1),
        )
        with patch("zoompilot.ffmpeg_backend.PersistentH264Session", FakePersistentSession):
            dispatcher.reconcile(five)
            self.assertEqual({feed: set(state.profiles) for feed, state in dispatcher.active.items()}, {
                "ui": {PRIMARY, SECONDARY}, "wide": {PRIMARY},
            })
            self.assertEqual(coordinator.acquired, [
                ("ui", PRIMARY, 1), ("wide", PRIMARY, 2),
            ], "denied profiles must not acquire the road/narrow source")
            first = {(row["feed"], row["profile"]): row["decision"]
                     for row in dispatcher.admission_snapshot()["profiles"]}
            self.assertEqual(first[("ui", "primary")], "selected")
            self.assertEqual(first[("wide", "primary")], "selected")
            self.assertEqual(first[("ui", "secondary")], "selected")
            self.assertEqual(first[("wide", "secondary")], "capacity_exhausted")
            self.assertEqual(first[("narrow", "secondary")], "capacity_exhausted")
            dispatcher.dispatch_once()
            self.assertEqual(len(FakePersistentSession.instances), 3)
            self.assertLessEqual(dispatcher.admission_snapshot()["encoder_processes"], 3)

            # Switching a client to Narrow creates a new primary demand. Both
            # public primaries still outrank every secondary regardless of row
            # order; secondary selection remains deterministic.
            switched = profile_demand(
                ("narrow", "secondary", 1), ("wide", "secondary", 1),
                ("ui", "secondary", 1), ("narrow", "primary", 1),
                ("wide", "primary", 1),
            )
            dispatcher.reconcile(switched)
            selected = {(row["feed"], row["profile"]): row["decision"]
                        for row in dispatcher.admission_snapshot()["profiles"]}
            self.assertTrue(all(selected[(feed, "primary")] == "selected" for feed in ("wide", "narrow")))
            self.assertEqual(selected[("ui", "secondary")], "selected")
            self.assertLessEqual(dispatcher.admission_snapshot()["encoder_processes"], 3)

            # Once the second client leaves, the ordinary one-client profile
            # fits exactly and previously denied slots become available.
            dispatcher.reconcile(profile_demand(
                ("ui", "primary", 1), ("wide", "secondary", 1), ("narrow", "secondary", 1),
            ))
            final = {(row["feed"], row["profile"]): row["decision"]
                     for row in dispatcher.admission_snapshot()["profiles"]}
            self.assertEqual(set(final.values()), {"selected"})
            self.assertEqual({feed: set(state.profiles) for feed, state in dispatcher.active.items()}, {
                "ui": {PRIMARY}, "wide": {SECONDARY}, "narrow": {SECONDARY},
            })
            self.assertLessEqual(dispatcher.admission_snapshot()["encoder_processes"], 3)
            dispatcher.close()
            self.assertFalse(dispatcher.active)
            self.assertTrue(all(session.closed for session in FakePersistentSession.instances))

    def test_all_three_public_primaries_precede_every_secondary(self):
        coordinator = FakeCoordinator({
            "ui": [raw_ui()], "wide": [raw_nv12("wide")], "narrow": [raw_nv12("narrow")],
        })
        dispatcher = FeedDispatcher(coordinator, FakePublisher(), encoder="libx264", synthetic_test=True)
        wants = profile_demand(*[
            (feed, profile, 1)
            for feed in ("narrow", "wide", "ui")
            for profile in ("secondary", "primary")
        ])
        with patch("zoompilot.ffmpeg_backend.PersistentH264Session", FakePersistentSession):
            dispatcher.reconcile(wants)
            decisions = {(row["feed"], row["profile"]): row["decision"]
                         for row in dispatcher.admission_snapshot()["profiles"]}
            self.assertEqual({feed for feed in ("ui", "wide", "narrow")
                              if decisions[(feed, "primary")] == "selected"},
                             {"ui", "wide", "narrow"})
            self.assertEqual({feed for feed in ("ui", "wide", "narrow")
                              if decisions[(feed, "secondary")] == "capacity_exhausted"},
                             {"ui", "wide", "narrow"})
            self.assertEqual({feed: set(state.profiles) for feed, state in dispatcher.active.items()}, {
                "ui": {PRIMARY}, "wide": {PRIMARY}, "narrow": {PRIMARY},
            })
            dispatcher.dispatch_once()
            self.assertEqual(len(FakePersistentSession.instances), 3)
            self.assertLessEqual(dispatcher.admission_snapshot()["encoder_processes"], 3)
            dispatcher.close()

    def test_pending_primary_reserves_reaped_slot_from_earlier_feed_secondary(self):
        coordinator = FakeCoordinator({
            "ui": [raw_ui(1)],
            "wide": [raw_nv12("wide", 1)],
            "narrow": [raw_nv12("narrow", 1)],
        })
        dispatcher = FeedDispatcher(coordinator, FakePublisher(), encoder="libx264", synthetic_test=True)
        initial = profile_demand(
            ("ui", "primary", 1), ("wide", "secondary", 1), ("narrow", "secondary", 1),
        )
        with patch("zoompilot.ffmpeg_backend.PersistentH264Session", FakePersistentSession):
            dispatcher.reconcile(initial)
            dispatcher.dispatch_once()
            old_ui_primary, old_wide_secondary, old_narrow_secondary = FakePersistentSession.instances
            self.assertEqual(len(FakePersistentSession.instances), 3)
            self.assertEqual(dispatcher.admission_snapshot()["encoder_processes"], 3)

            # UI keeps its running primary and adds a secondary while Wide is
            # promoted from secondary to primary. UI's secondary is canonical-
            # first but its slot must be reserved for the pending Wide primary.
            old_ui_primary.is_reaped = False
            old_wide_secondary.is_reaped = False
            old_narrow_secondary.is_reaped = False
            coordinator.samples["ui"].append(raw_ui(2))
            coordinator.samples["wide"].append(raw_nv12("wide", 2))
            dispatcher.reconcile(profile_demand(
                ("ui", "primary", 1), ("ui", "secondary", 1), ("wide", "primary", 1),
            ))
            dispatcher.dispatch_once()
            waiting = {(row["feed"], row["profile"]): row
                       for row in dispatcher.admission_snapshot()["profiles"]}
            self.assertEqual(waiting[("ui", "secondary")]["decision"], "selected")
            self.assertEqual(waiting[("ui", "secondary")]["encoder_state"], "waiting_for_primary")
            self.assertEqual(waiting[("wide", "primary")]["encoder_state"], "waiting_for_reap")
            self.assertEqual(dispatcher.admission_snapshot()["encoder_processes"], 3)
            self.assertEqual(len(FakePersistentSession.instances), 3, "must not exceed the process cap")
            self.assertFalse(old_ui_primary.closed, "the unrelated UI primary must remain live")
            self.assertTrue(old_narrow_secondary.closed)

            # When the replaced Wide secondary is reaped, the freed slot goes
            # to its new primary, not the earlier UI secondary.
            old_wide_secondary.is_reaped = True
            coordinator.samples["wide"].append(raw_nv12("wide", 3))
            dispatcher.dispatch_once()
            new_wide_primary = FakePersistentSession.instances[-1]
            self.assertEqual(len(FakePersistentSession.instances), 4)
            self.assertEqual(new_wide_primary.fps, 20)
            self.assertTrue(new_wide_primary.started)
            new_wide_primary.is_reaped = False
            self.assertEqual(dispatcher.admission_snapshot()["encoder_processes"], 3)
            self.assertEqual(
                next(row["encoder_state"] for row in dispatcher.admission_snapshot()["profiles"]
                     if row["feed"] == "wide" and row["profile"] == "primary"),
                "running",
            )
            new_wide_primary.is_reaped = True
            self.assertEqual(len(FakePersistentSession.instances), 4,
                             "the secondary may not take the newly freed primary slot")
            self.assertEqual(
                next(row["encoder_state"] for row in dispatcher.admission_snapshot()["profiles"]
                     if row["feed"] == "ui" and row["profile"] == "secondary"),
                "waiting_for_reap",
            )
            old_narrow_secondary.is_reaped = True
            coordinator.samples["ui"].append(raw_ui(3))
            dispatcher.dispatch_once()
            new_ui_secondary = FakePersistentSession.instances[-1]
            self.assertEqual(len(FakePersistentSession.instances), 5)
            self.assertEqual(new_ui_secondary.fps, 5)
            new_ui_secondary.is_reaped = False
            self.assertLessEqual(dispatcher.admission_snapshot()["encoder_processes"], 3)
            new_ui_secondary.is_reaped = True
            dispatcher.close()


    def test_nv12_padding_crop_and_demand_profile(self):
        plane = b"abcd..EFGH..ijkl..MNOP.."
        chroma = b"qrst..UVWX.."
        frame = MediaInput("wide", 1, time.monotonic_ns(), ClockDomain.BOOTTIME_NS,
                           4, 4, plane + b"gap" + chroma,
                           RawLayout(SourceFormat.NV12, 6, 27, (2, 2, 2, 2), "upstream_native"),
                           source_epoch="camera-1")
        self.assertEqual(pack_nv12(frame), (b"klOPWX", 2, 2))
        with self.assertRaisesRegex(ValueError, "plane"):
            pack_nv12(replace(frame, payload=frame.payload[:-1]))
        with self.assertRaisesRegex(ValueError, "crop"):
            pack_nv12(replace(frame, layout=replace(frame.layout, visible_crop=(1, 0, 2, 2))))
        self.assertEqual(secondary_size(1344, 760), (448, 254))
        self.assertEqual(secondary_size(14, 10), (14, 10))
        coordinator = FakeCoordinator({"wide": [frame]})
        publisher = FakePublisher()
        dispatcher = FeedDispatcher(coordinator, publisher, encoder="libx264", synthetic_test=True)
        wants = {"feeds": [{"id": "wide", "profile": "secondary", "subscribers": 2}]}
        with patch("zoompilot.ffmpeg_backend.PersistentH264Session", FakePersistentSession):
            dispatcher.reconcile(wants)
            dispatcher.dispatch_once()
            dispatcher.dispatch_once()
            encoder, = FakePersistentSession.instances
            self.assertEqual((encoder.fps, encoder.pixels, encoder.output_size), (5, b"klOPWX", (2, 2)))
            record, = publisher.records
            self.assertEqual((record.captured_at_ns, record.clock_domain), (frame.captured_at_ns, "boottime_ns"))
            dispatcher.reconcile(demand("wide"))
            coordinator.samples["wide"].append(replace(frame, sequence=2))
            dispatcher.dispatch_once()
            dispatcher.dispatch_once()
            self.assertTrue(encoder.closed)
            self.assertEqual(len(coordinator.acquired), 1, "switch profiles without reopening VisionIPC")
            self.assertEqual(FakePersistentSession.instances[-1].fps, 20)
            self.assertIsNone(FakePersistentSession.instances[-1].output_size)
            self.assertNotEqual(publisher.records[-1].epoch, record.epoch)
            dispatcher.close()

    def test_observations_keep_profile_and_reset_epoch_without_logging_stale_output(self):
        with tempfile.TemporaryDirectory() as directory:
            trace = LocalFrameTrace(Path(directory), synthetic=True)
            coordinator = FakeCoordinator({"ui": [raw_ui(4), raw_ui(1)]})
            dispatcher = FeedDispatcher(coordinator, FakePublisher(), encoder="libx264",
                                        synthetic_test=True, performance=trace)
            with patch("zoompilot.ffmpeg_backend.PersistentH264Session", FakePersistentSession):
                dispatcher.reconcile(demand("ui"))
                dispatcher.dispatch_once()
                dispatcher.dispatch_once()  # Reset source sequence and drop old output.
                dispatcher.dispatch_once()
                dispatcher.reconcile({"feeds": [{"id": "ui", "profile": "secondary", "subscribers": 1}]})
                coordinator.samples["ui"].append(raw_ui(2))
                dispatcher.dispatch_once()
                dispatcher.dispatch_once()
                dispatcher.close()
            trace.flush(0)
            records = Path(directory, "dispatcher.jsonl").read_text().splitlines()
            events = [json.loads(row) for row in records[1:]]
            self.assertEqual([(e["stage"], e["profile"], e["sequence"]) for e in events], [
                ("capture_admitted", "primary", 4), ("capture_admitted", "primary", 1),
                ("encoded_for_dispatch", "primary", 1), ("capture_admitted", "secondary", 2),
                ("encoded_for_dispatch", "secondary", 2),
            ])
            self.assertEqual(events[1]["epoch"], events[2]["epoch"])
            self.assertEqual(events[3]["epoch"], events[4]["epoch"])
            self.assertEqual(len({e["epoch"] for e in events}), 3)
            self.assertNotIn("synthetic-idr", "".join(records))

    def test_retiring_encoder_blocks_only_its_own_replacement(self):
        coordinator = FakeCoordinator({"ui": [raw_ui(4)], "wide": []})
        publisher = FakePublisher()
        dispatcher = FeedDispatcher(coordinator, publisher, encoder="libx264", synthetic_test=True)
        with patch("zoompilot.ffmpeg_backend.PersistentH264Session", FakePersistentSession):
            dispatcher.reconcile(demand("ui", "wide"))
            dispatcher.dispatch_once()
            first, = FakePersistentSession.instances
            first.is_reaped = False
            coordinator.samples["ui"].append(raw_ui(1))
            coordinator.samples["wide"].append(h264_wide())
            self.assertEqual(dispatcher.dispatch_once(), 1)
            self.assertTrue(first.closed)
            self.assertEqual(len(FakePersistentSession.instances), 1)
            self.assertEqual([unit.feed_id for unit in publisher.records], ["wide"])
            first.is_reaped = True
            coordinator.samples["ui"].append(raw_ui(2))
            dispatcher.dispatch_once()
            self.assertEqual(len(FakePersistentSession.instances), 2)
            dispatcher.dispatch_once()
            self.assertEqual(publisher.records[-1].sequence, 2)
            self.assertNotEqual(publisher.records[-1].epoch, first.outputs[0].epoch)
            dispatcher.close()


    def test_stale_au_is_discarded_and_recovers_with_a_new_epoch(self):
        clock = {"now": 1_000.0}
        coordinator = FakeCoordinator({"ui": [raw_ui()], "wide": []})
        publisher = FakePublisher()
        dispatcher = FeedDispatcher(coordinator, publisher, encoder="libx264", synthetic_test=True)
        with (patch("zoompilot.feed_dispatcher.time.monotonic", side_effect=lambda: clock["now"]),
              patch("zoompilot.ffmpeg_backend.PersistentH264Session", FakePersistentSession)):
            dispatcher.reconcile(demand("ui", "wide"))
            dispatcher.dispatch_once()
            first, = FakePersistentSession.instances
            old = first.outputs.popleft()
            first.outputs.append(replace(old, captured_at_ns=time.monotonic_ns() - 1_000_000_000))
            coordinator.samples["wide"].append(h264_wide())
            self.assertEqual(dispatcher.dispatch_once(), 1)
            self.assertEqual([unit.feed_id for unit in publisher.records], ["wide"])
            self.assertTrue(first.closed)
            self.assertEqual(dispatcher._profile_retry_after[("ui", PRIMARY)], 1_000.5)
            coordinator.samples["ui"].append(raw_ui(2))
            dispatcher.active["ui"].last_submitted.clear()
            dispatcher.dispatch_once()
            dispatcher.dispatch_once()
            self.assertEqual([unit.feed_id for unit in publisher.records], ["wide"],
                             "stale output cooldown must not immediately restart the failed encoder")

            clock["now"] = 1_000.6
            dispatcher.reconcile(demand("ui", "wide"))
            coordinator.samples["ui"].append(raw_ui(3))
            dispatcher.dispatch_once()
            dispatcher.dispatch_once()
            self.assertEqual((publisher.records[-1].feed_id, publisher.records[-1].kind), ("ui", "idr"))
            self.assertNotEqual(publisher.records[-1].epoch, old.epoch)
            dispatcher.close()

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required to decode pixels")
    def test_real_dispatcher_ffmpeg_decodes_three_distinct_raw_sources(self):
        road = VisionIpcRoadSource(client_factory=SyntheticRoadClient,
                                  stream_types={"wide": "wide", "narrow": "narrow"},
                                  boottime_ns=time.monotonic_ns)
        coordinator = FeedCoordinator(ui_reader=SyntheticUiReader(fps=20),
                                      road_nv12=road, road_source_kind="nv12")
        publisher = FakePublisher()
        dispatcher = FeedDispatcher(coordinator, publisher, encoder="libx264", synthetic_test=True)
        wants = demand("ui")
        wants["feeds"] += [{"id": feed, "profile": "secondary", "subscribers": 1}
                           for feed in ("wide", "narrow")]
        try:
            dispatcher.reconcile(wants)
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                dispatcher.dispatch_once()
                if all(sum(unit.feed_id == feed for unit in publisher.records) >= 6
                       for feed in ("ui", "wide", "narrow")):
                    break
                time.sleep(0.008)
            sessions = [session for state in dispatcher.active.values() for session in state.encoders.values()]
            self.assertEqual(len({session.pid for session in sessions}), 3)
        finally:
            dispatcher.close()
        for feed, dominant in (("ui", 0), ("wide", 1), ("narrow", 2)):
            records = [unit for unit in publisher.records if unit.feed_id == feed]
            self.assertGreaterEqual(len(records), 5, (feed, dispatcher.last_errors))
            self.assertEqual(records[0].kind, "idr")
            self.assertIn("p", [unit.kind for unit in records])
            if dominant:
                self.assertTrue(all(unit.profile.fps == 5 for unit in records))
                for first, second in zip(records, records[1:]):
                    self.assertGreaterEqual(second.captured_at_ns - first.captured_at_ns, 180_000_000)
            stream = b"".join((unit.config if unit.kind == "idr" else b"") + unit.payload
                              for unit in records)
            video = subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "h264", "-i", "pipe:0", "-frames:v", "1",
                 "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                input=stream, capture_output=True, timeout=5, check=True).stdout
            width, height = (320, 240) if feed == "ui" else secondary_size(320, 240)
            self.assertEqual(len(video), width * height * 3)
            pixel = video[:3]
            self.assertGreater(pixel[dominant], max(pixel[i] for i in range(3) if i != dominant) + 100)


if __name__ == "__main__":
    unittest.main()
