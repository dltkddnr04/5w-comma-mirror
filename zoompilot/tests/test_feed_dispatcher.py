from collections import deque
import json
from pathlib import Path
import tempfile
from dataclasses import replace
import shutil
import subprocess
import time
import unittest
from unittest.mock import patch

from comma.media_contract import ClockDomain, PRIMARY
from comma.media_ipc_v3 import EncodedEnvelope
from zoompilot.feed_coordinator import FeedCoordinator, MediaInput, RawLayout, SourceFormat
from zoompilot.feed_dispatcher import (FeedDispatcher, LocalFrameTrace, SyntheticRoadClient, SyntheticUiReader,
                                       pack_nv12, secondary_size)
from zoompilot.road_source import VisionIpcRoadSource
from zoompilot.ffmpeg_backend import FFmpegBackendError, _EncodedOutput


def demand(*feeds):
    return {"feeds": [
        {"id": feed, "profile": "primary", "subscribers": 1}
        for feed in feeds
    ]}


def raw_ui(sequence=1):
    return MediaInput(
        "ui", sequence, time.monotonic_ns(), ClockDomain.MONOTONIC_NS,
        64, 64, bytes((sequence % 200, 30, 90, 255)) * (64 * 64),
        RawLayout(SourceFormat.RGBA),
    )


def h264_wide(sequence=1):
    return MediaInput(
        "wide", sequence, time.monotonic_ns(), ClockDomain.BOOTTIME_NS,
        128, 72, b"\x00\x00\x00\x01\x65\x88", RawLayout(SourceFormat.H264),
        codec_config=b"\x00\x00\x00\x01\x67\x42\x00\x1e\x00\x00\x00\x01\x68\xce\x06\xe2",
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
        self.instances.append(self)

    def start(self):
        if self.width == self.fail_width:
            raise FFmpegBackendError("synthetic encoder startup failure")
        self.started = True

    def submit(self, rgba, *, sequence, captured_at_ns, epoch):
        self.pixels = rgba
        self.outputs.append(_EncodedOutput(sequence, captured_at_ns, epoch,
                                           "idr", b"synthetic-sps-pps", b"synthetic-idr",
                                           self.completion_clock() if self.completion_clock else None))
        return True

    def read_latest(self):
        return self.outputs.popleft() if self.outputs else None

    def close(self):
        self.closed = True

    @property
    def reaped(self):
        return self.is_reaped


class FeedDispatcherTests(unittest.TestCase):
    def setUp(self):
        FakePersistentSession.instances = []
        FakePersistentSession.fail_width = None

    def test_ui_uses_demand_owned_session_and_emits_typed_cmip(self):
        coordinator = FakeCoordinator({"ui": [raw_ui()]})
        publisher = FakePublisher()
        dispatcher = FeedDispatcher(coordinator, publisher, encoder="libx264", synthetic_test=True)
        with patch("zoompilot.feed_dispatcher.PersistentH264Session", FakePersistentSession):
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
        with patch("zoompilot.feed_dispatcher.PersistentH264Session", FakePersistentSession):
            dispatcher.reconcile(demand("ui", "wide"))
            self.assertEqual(dispatcher.dispatch_once(), 1)
        self.assertEqual([unit.feed_id for unit in publisher.records], ["wide"])
        self.assertEqual(dispatcher.last_errors["ui"], "FFmpegBackendError")
        self.assertFalse(dispatcher.active["ui"].encoders)

    def test_ui_sequence_epoch_reset_closes_old_encoder_before_draining(self):
        coordinator = FakeCoordinator({"ui": [raw_ui(4), raw_ui(1)]})
        publisher = FakePublisher()
        dispatcher = FeedDispatcher(coordinator, publisher, encoder="libx264", synthetic_test=True)
        with patch("zoompilot.feed_dispatcher.PersistentH264Session", FakePersistentSession):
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
        self.assertEqual(secondary_size(1344, 760), (336, 190))
        self.assertEqual(secondary_size(14, 10), (14, 10))
        coordinator = FakeCoordinator({"wide": [frame]})
        publisher = FakePublisher()
        dispatcher = FeedDispatcher(coordinator, publisher, encoder="libx264", synthetic_test=True)
        wants = {"feeds": [{"id": "wide", "profile": "secondary", "subscribers": 2}]}
        with patch("zoompilot.feed_dispatcher.PersistentH264Session", FakePersistentSession):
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
            with patch("zoompilot.feed_dispatcher.PersistentH264Session", FakePersistentSession):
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
        with patch("zoompilot.feed_dispatcher.PersistentH264Session", FakePersistentSession):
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
        coordinator = FakeCoordinator({"ui": [raw_ui()], "wide": []})
        publisher = FakePublisher()
        dispatcher = FeedDispatcher(coordinator, publisher, encoder="libx264", synthetic_test=True)
        with patch("zoompilot.feed_dispatcher.PersistentH264Session", FakePersistentSession):
            dispatcher.reconcile(demand("ui", "wide"))
            dispatcher.dispatch_once()
            first, = FakePersistentSession.instances
            old = first.outputs.popleft()
            first.outputs.append(replace(old, captured_at_ns=time.monotonic_ns() - 1_000_000_000))
            coordinator.samples["wide"].append(h264_wide())
            self.assertEqual(dispatcher.dispatch_once(), 1)
            self.assertEqual([unit.feed_id for unit in publisher.records], ["wide"])
            self.assertTrue(first.closed)
            coordinator.samples["ui"].append(raw_ui(2))
            dispatcher.active["ui"].last_submitted.clear()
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
