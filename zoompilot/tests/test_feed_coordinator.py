from __future__ import annotations

import unittest
from collections import deque

from comma.media_contract import (
    ClockDomain,
    MediaSession,
    PRIMARY,
    SECONDARY,
    DriverConsent as SessionConsent,
)
from zoompilot.driver_source import DriverConsent, DriverFeedSample, own_nv12_frame
from zoompilot.feed_coordinator import (
    BackendUnavailable,
    FeedCoordinator,
    MediaInput,
    RawLayout,
    SourceFormat,
)
from zoompilot.road_source import H264AccessUnit, RoadFrame


class FakeRoad:
    def __init__(self):
        self.acquires = []
        self.releases = []
        self.frames = deque()

    def acquire(self, feed):
        self.acquires.append(feed)

    def release(self, feed):
        self.releases.append(feed)

    def read_frame(self, feed):
        return self.frames.popleft() if self.frames else None


class FakeH264(FakeRoad):
    def read_access_unit(self, feed):
        return self.frames.popleft() if self.frames else None


class FakeDriver:
    def __init__(self):
        self.grants = []
        self.revokes = []
        self.acquires = 0
        self.releases = 0
        self.sample = None
        self.fail_grant = False
        self.fail_release = False
        self.fail_revoke = False

    def grant_consent(self, consent):
        self.grants.append(consent)
        if self.fail_grant:
            raise OSError("source grant failed after partial apply")

    def revoke_consent(self, consent):
        self.revokes.append(consent)
        self.sample = None
        if self.fail_revoke:
            raise OSError("source revoke failed")

    def acquire(self, feed):
        self.acquires += 1

    def release(self, feed):
        self.releases += 1
        self.sample = None
        if self.fail_release:
            raise OSError("source release failed")

    def poll(self):
        return self.sample is not None

    def get_latest(self):
        sample, self.sample = self.sample, None
        return sample


class FakeUiReceiver:
    def __init__(self):
        self.starts = 0
        self.closes = 0
        self.frames = deque()

    def start(self):
        self.starts += 1

    def close(self):
        self.closes += 1

    def get_latest(self):
        return self.frames.popleft() if self.frames else None


class FakeMediaSource:
    def acquire(self, feed_id): pass
    def release(self, feed_id): pass


class FakeEncoder:
    def acquire(self, feed_id, profile): pass
    def release(self, feed_id, profile): pass
    def encode(self, frame, profile): return ()


class PartiallyFailingMediaSession:
    def __init__(self):
        self.inner = MediaSession(FakeMediaSource(), FakeEncoder())
        self.fail_grant = False
        self.revoke_calls = []

    def grant_driver(self, consent):
        self.inner.grant_driver(consent)
        if self.fail_grant:
            raise OSError("M1 grant failed after partial apply")

    def revoke_driver(self, consent):
        self.revoke_calls.append(consent.grant_id)
        self.inner.revoke_driver(consent)

    def subscribe(self, *args, **kwargs):
        return self.inner.subscribe(*args, **kwargs)


def nv12(feed="wide", seq=1):
    return RoadFrame(feed_id=feed, epoch="e", sequence=seq,
                     timestamp_sof_ns=900, timestamp_eof_ns=950,
                     received_at_boottime_ns=1000,
                     clock_domain=ClockDomain.BOOTTIME_NS,
                     width=4, height=2, stride=6, uv_offset=12,
                     pixel_format="NV12", orientation="upstream_native",
                     payload=b"x" * 18)


class FeedCoordinatorTests(unittest.TestCase):
    def test_canonical_mapping_profile_demand_refcount_and_cancel(self):
        road = FakeH264()
        coordinator = FeedCoordinator(road_h264=road, road_source_kind="h264")
        first = coordinator.acquire("wide", PRIMARY)
        second = coordinator.acquire("wide", PRIMARY)
        other_profile = coordinator.acquire("wide", SECONDARY)
        self.assertEqual(road.acquires, ["wide"])
        coordinator.release(first)
        self.assertEqual(road.releases, [])
        coordinator.release(second)
        self.assertEqual(road.releases, [])
        coordinator.release(other_profile)
        self.assertEqual(road.releases, ["wide"])
        with self.assertRaises(BackendUnavailable):
            coordinator.acquire("driver")

    def test_raw_nv12_preserves_layout_and_clock_and_blocks_fake_encoder(self):
        road = FakeRoad()
        road.frames.append(nv12())
        coordinator = FeedCoordinator(road_nv12=road, road_source_kind="nv12")
        lease = coordinator.acquire("wide")
        sample = coordinator.read(lease)
        self.assertEqual(sample.layout.pixel_format, SourceFormat.NV12)
        self.assertEqual((sample.layout.stride, sample.layout.uv_offset), (6, 12))
        self.assertIsNone(sample.layout.visible_crop)
        self.assertEqual(sample.layout.orientation, "upstream_native")
        self.assertEqual(sample.clock_domain, ClockDomain.BOOTTIME_NS)
        with self.assertRaisesRegex(BackendUnavailable, "no hardware encoder"):
            coordinator.require_encoder_backend(sample)

    def test_h264_input_remains_encoded_and_transport_explicitly_unavailable(self):
        h264 = FakeH264()
        h264.frames.append(H264AccessUnit(
            feed_id="narrow", epoch="x", sequence=3, timestamp_eof_ns=950,
            received_at_boottime_ns=1000, clock_domain=ClockDomain.BOOTTIME_NS,
            width=8, height=4, codec_config=b"config", payload=b"unit", keyframe=True))
        coordinator = FeedCoordinator(road_h264=h264, road_source_kind="h264")
        lease = coordinator.acquire("narrow")
        sample = coordinator.read(lease)
        self.assertEqual(sample.layout.pixel_format, SourceFormat.H264)
        self.assertEqual(sample.codec_config, b"config")
        self.assertTrue(sample.keyframe)
        with self.assertRaisesRegex(BackendUnavailable, "transport is not implemented"):
            coordinator.require_encoder_backend(sample)

    def test_driver_sample_is_bound_to_grant_epoch_across_revoke_regrant(self):
        driver = FakeDriver()
        session = MediaSession(FakeMediaSource(), FakeEncoder())
        coordinator = FeedCoordinator(driver=driver, media_session=session)
        grant1 = DriverConsent("g1")
        epoch1 = coordinator.grant_driver(grant1)
        m1_sub = session.subscribe("driver", PRIMARY, consent=SessionConsent("g1"))
        lease1 = coordinator.acquire("driver")
        frame = own_nv12_frame(frame_id=4, captured_at_ns=999,
                               width=2, height=2, stride=2, uv_offset=4,
                               buffer=b"x" * 6)
        held = DriverFeedSample(frame, None, "model_unavailable")
        sample1 = MediaInput("driver", 4, 999, ClockDomain.BOOTTIME_NS,
                             2, 2, frame.payload,
                             RawLayout(SourceFormat.NV12, 2, 4, None, "upstream_native_mirrored"),
                             driver_sample=held, consent_epoch=epoch1)
        self.assertTrue(coordinator.stage(lease1, sample1))
        coordinator.revoke_driver(grant1)
        self.assertIsNone(m1_sub.get())
        grant2 = DriverConsent("g2")
        epoch2 = coordinator.grant_driver(grant2)
        lease2 = coordinator.acquire("driver")
        self.assertGreater(epoch2, epoch1)
        self.assertIsNone(coordinator.take_latest(lease1))
        self.assertIsNone(coordinator.take_latest(lease2))
        self.assertFalse(coordinator.stage(lease2, sample1))
        sample2 = MediaInput("driver", 4, 999, ClockDomain.BOOTTIME_NS,
                             2, 2, frame.payload,
                             RawLayout(SourceFormat.NV12, 2, 4, None, "upstream_native_mirrored"),
                             driver_sample=held, consent_epoch=epoch2)
        self.assertTrue(coordinator.stage(lease2, sample2))
        self.assertEqual(coordinator.take_latest(lease2).consent_epoch, epoch2)

    def test_driver_payload_keeps_raw_unmirrored_visionipc_orientation(self):
        driver = FakeDriver()
        coordinator = FeedCoordinator(driver=driver)
        coordinator.grant_driver(DriverConsent("raw-orientation-test"))
        lease = coordinator.acquire("driver")
        frame = own_nv12_frame(frame_id=7, captured_at_ns=999,
                               width=2, height=2, stride=2, uv_offset=4,
                               buffer=b"x" * 6)
        driver.sample = DriverFeedSample(frame, None, "model_unavailable")

        sample = coordinator.read(lease)

        self.assertFalse(sample.driver_sample.frame.mirrored_horizontally)
        self.assertEqual(sample.layout.orientation, "upstream_native")

    def test_ui_uses_unix_receiver_lifecycle_and_owned_m1_frames(self):
        from comma.media_contract import CapturedFrame

        receiver = FakeUiReceiver()
        coordinator = FeedCoordinator(ui_reader=receiver)
        first = coordinator.acquire("ui", PRIMARY)
        second = coordinator.acquire("ui", SECONDARY)
        self.assertEqual(receiver.starts, 1)
        receiver.frames.append(CapturedFrame("ui", 1, 100, ClockDomain.MONOTONIC_NS,
                                             2, 1, b"12345678"))
        sample = coordinator.read(first)
        self.assertEqual(sample.layout.pixel_format, SourceFormat.RGBA)
        self.assertEqual(sample.clock_domain, ClockDomain.MONOTONIC_NS)
        coordinator.release(first)
        self.assertEqual(receiver.closes, 0)
        coordinator.release(second)
        self.assertEqual(receiver.closes, 1)

    def test_nv12_contract_rejects_missing_layout_metadata(self):
        with self.assertRaisesRegex(ValueError, "stride and UV offset"):
            MediaInput("wide", 1, 10, ClockDomain.BOOTTIME_NS, 2, 2, b"x",
                       RawLayout(SourceFormat.NV12))

    def test_replacement_teardown_failure_revokes_both_generations_and_stays_denied(self):
        driver = FakeDriver()
        session = PartiallyFailingMediaSession()
        coordinator = FeedCoordinator(driver=driver, media_session=session)
        old = DriverConsent("old")
        coordinator.grant_driver(old)
        old_sub = session.subscribe("driver", PRIMARY, consent=SessionConsent("old"))
        lease = coordinator.acquire("driver")
        coordinator.stage(lease, MediaInput(
            "driver", 1, 100, ClockDomain.BOOTTIME_NS, 2, 2, b"pixels",
            RawLayout(SourceFormat.NV12, 2, 4, None, "upstream_native"),
            consent_epoch=coordinator.driver_epoch))
        driver.fail_release = True

        with self.assertRaisesRegex(RuntimeError, "remains revoked"):
            coordinator.grant_driver(DriverConsent("new"))

        self.assertEqual(driver.revokes, [old])
        self.assertEqual(session.revoke_calls, ["old"])
        self.assertIsNone(old_sub.get())
        self.assertIsNone(coordinator.take_latest(lease))
        with self.assertRaises(PermissionError):
            coordinator.acquire("driver")
        with self.assertRaises(PermissionError):
            session.subscribe("driver", PRIMARY, consent=SessionConsent("old"))
        with self.assertRaises(PermissionError):
            session.subscribe("driver", PRIMARY, consent=SessionConsent("new"))
        self.assertEqual(driver.grants, [old])

    def test_partial_new_source_grant_is_revoked_with_m1_and_remains_denied(self):
        driver = FakeDriver()
        session = PartiallyFailingMediaSession()
        coordinator = FeedCoordinator(driver=driver, media_session=session)
        driver.fail_grant = True

        with self.assertRaisesRegex(RuntimeError, "partial grants were revoked"):
            coordinator.grant_driver(DriverConsent("partial"))

        self.assertEqual(driver.revokes, [DriverConsent("partial")])
        self.assertEqual(session.revoke_calls, ["partial"])
        with self.assertRaises(PermissionError):
            coordinator.acquire("driver")
        with self.assertRaises(PermissionError):
            session.subscribe("driver", PRIMARY, consent=SessionConsent("partial"))

    def test_old_source_revoke_failure_does_not_skip_m1_revocation(self):
        driver = FakeDriver()
        session = PartiallyFailingMediaSession()
        coordinator = FeedCoordinator(driver=driver, media_session=session)
        old = DriverConsent("old-revoke-failure")
        coordinator.grant_driver(old)
        old_sub = session.subscribe("driver", PRIMARY,
                                    consent=SessionConsent(old.grant_id))
        driver.fail_revoke = True

        with self.assertRaisesRegex(RuntimeError, "remains revoked"):
            coordinator.grant_driver(DriverConsent("must-not-activate"))

        self.assertEqual(session.revoke_calls, [old.grant_id])
        self.assertIsNone(old_sub.get())
        self.assertEqual(driver.grants, [old])
        with self.assertRaises(PermissionError):
            coordinator.acquire("driver")
        with self.assertRaises(PermissionError):
            session.subscribe("driver", PRIMARY,
                              consent=SessionConsent("must-not-activate"))

    def test_partial_new_m1_grant_rolls_back_both_sides(self):
        driver = FakeDriver()
        session = PartiallyFailingMediaSession()
        session.fail_grant = True
        coordinator = FeedCoordinator(driver=driver, media_session=session)

        with self.assertRaisesRegex(RuntimeError, "partial grants were revoked"):
            coordinator.grant_driver(DriverConsent("m1-partial"))

        self.assertEqual(driver.revokes, [DriverConsent("m1-partial")])
        self.assertEqual(session.revoke_calls, ["m1-partial"])
        with self.assertRaises(PermissionError):
            coordinator.acquire("driver")
        with self.assertRaises(PermissionError):
            session.subscribe("driver", PRIMARY, consent=SessionConsent("m1-partial"))


if __name__ == "__main__":
    unittest.main()
