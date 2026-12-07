from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from comma.media_contract import ClockDomain
from zoompilot.driver_source import (
    BOOTTIME_NS,
    DEFAULT_FRAME_MAX_AGE_NS,
    DriverConsent,
    DriverFeedSource,
    DriverModelData,
    DriverModelObservation,
    CerealDriverStateReader,
    MONOTONIC_NS,
    VisionIpcCabinReader,
    clock_boottime_ns,
    own_nv12_frame,
)


class FakeReader:
    def __init__(self, value=None):
        self.value = value
        self.acquires = 0
        self.releases = 0
        self.reads = 0

    def acquire(self):
        self.acquires += 1

    def release(self):
        self.releases += 1

    def read_latest(self):
        self.reads += 1
        return self.value


def cabin_frame(frame_id=7, captured_ns=19_900_000_000, data=None):
    return own_nv12_frame(
        frame_id=frame_id,
        captured_at_ns=captured_ns,
        width=4,
        height=2,
        stride=4,
        uv_offset=8,
        buffer=data if data is not None else bytearray(range(12)),
    )


def model_observation(frame_id=7, published_ns=9_950_000_000, valid=True):
    model_data = DriverModelData(
        face_position=(0.1, 0.2),
        face_position_std=(0.01, 0.02),
        face_orientation=(0.0, 0.1, 0.0),
        face_orientation_std=(0.1, 0.1, 0.1),
        face_probability=0.9,
        left_eye_probability=0.8,
        right_eye_probability=0.85,
        sunglasses_probability=0.05,
    )
    return DriverModelObservation(frame_id, published_ns, 0.25, model_data, model_data, valid)


class DriverSourceTests(unittest.TestCase):
    def setUp(self):
        self.boottime_now = [20_000_000_000]
        self.monotonic_now = [10_000_000_000]
        self.camera = FakeReader(cabin_frame(captured_ns=self.boottime_now[0] - 50_000_000))
        self.model = FakeReader(model_observation(published_ns=self.monotonic_now[0] - 25_000_000))
        self.source = DriverFeedSource(
            self.camera, self.model,
            frame_clock_ns=lambda: self.boottime_now[0],
            model_clock_ns=lambda: self.monotonic_now[0],
        )
        self.consent = DriverConsent("explicit-test-grant")

    def test_default_deny_precedes_reader_acquire_or_read(self):
        with self.assertRaises(PermissionError):
            self.source.acquire("driver")
        self.assertEqual((self.camera.acquires, self.model.acquires), (0, 0))
        self.assertEqual((self.camera.reads, self.model.reads), (0, 0))

    def test_consent_enables_owned_frame_and_only_frame_id_aligned_model(self):
        self.source.grant_consent(self.consent)
        self.source.acquire("driver")
        self.assertTrue(self.source.poll())
        sample = self.source.get_latest()
        self.assertIsNotNone(sample)
        assert sample is not None
        self.assertEqual(sample.frame.frame_id, sample.model.frame_id)
        self.assertEqual(sample.frame.clock_domain, BOOTTIME_NS)
        self.assertEqual(sample.model.clock_domain, MONOTONIC_NS)
        self.assertEqual(sample.model_alignment, "frame_id_aligned_coordinates_unverified")
        self.assertFalse(sample.overlay_supported)
        self.assertIsNone(self.source.get_latest())

    def test_mismatched_driver_model_is_not_attached_to_camera_frame(self):
        self.model.value = model_observation(frame_id=8, published_ns=self.monotonic_now[0] - 10_000_000)
        self.source.grant_consent(self.consent)
        self.source.acquire("driver")
        self.assertTrue(self.source.poll())
        sample = self.source.get_latest()
        self.assertIsNotNone(sample)
        assert sample is not None
        self.assertIsNone(sample.model)
        self.assertEqual(sample.model_alignment, "model_unavailable_or_frame_mismatch")
        self.assertFalse(sample.overlay_supported)

    def test_mismatched_model_clock_domain_is_rejected_without_cross_clock_age_comparison(self):
        self.model.value = SimpleNamespace(
            frame_id=7,
            valid=True,
            published_at_ns=self.boottime_now[0] - 1,
            clock_domain=BOOTTIME_NS,
        )
        self.source.grant_consent(self.consent)
        self.source.acquire("driver")
        self.assertTrue(self.source.poll())
        sample = self.source.get_latest()
        self.assertIsNotNone(sample)
        assert sample is not None
        self.assertIsNone(sample.model)
        self.assertEqual(sample.model_alignment, "model_stale_or_clock_mismatch")

    def test_boottime_reader_fails_closed_when_platform_clock_is_unavailable(self):
        with patch("zoompilot.driver_source.time.CLOCK_BOOTTIME", None, create=True):
            with self.assertRaisesRegex(RuntimeError, "CLOCK_BOOTTIME"):
                clock_boottime_ns()

    def test_pending_delivery_is_bounded_and_replaced_by_newest_frame(self):
        self.source.grant_consent(self.consent)
        self.source.acquire("driver")
        self.assertTrue(self.source.poll())
        self.camera.value = cabin_frame(frame_id=8, captured_ns=self.boottime_now[0] - 10_000_000)
        self.model.value = model_observation(frame_id=8, published_ns=self.monotonic_now[0] - 5_000_000)
        self.assertTrue(self.source.poll())
        sample = self.source.get_latest()
        self.assertIsNotNone(sample)
        assert sample is not None
        self.assertEqual(sample.frame.frame_id, 8)
        self.assertEqual(sample.model.frame_id, 8)

    def test_stale_camera_or_model_does_not_produce_stale_delivery_or_overlay(self):
        self.source.grant_consent(self.consent)
        self.source.acquire("driver")
        self.boottime_now[0] += DEFAULT_FRAME_MAX_AGE_NS + 1
        self.assertFalse(self.source.poll())
        self.assertIsNone(self.source.get_latest())

        self.camera.value = cabin_frame(captured_ns=self.boottime_now[0] - 1_000_000)
        self.model.value = model_observation(published_ns=self.monotonic_now[0] - DEFAULT_FRAME_MAX_AGE_NS - 1)
        self.assertTrue(self.source.poll())
        sample = self.source.get_latest()
        self.assertIsNotNone(sample)
        assert sample is not None
        self.assertIsNone(sample.model)
        self.assertEqual(sample.model_alignment, "model_stale_or_clock_mismatch")

    def test_revoke_purges_pending_frame_stops_reads_and_closes_both_inputs(self):
        self.source.grant_consent(self.consent)
        self.source.acquire("driver")
        self.assertTrue(self.source.poll())
        camera_reads = self.camera.reads
        self.source.revoke_consent(self.consent)
        self.assertIsNone(self.source.get_latest())
        self.assertFalse(self.source.poll())
        self.assertEqual(self.camera.reads, camera_reads)
        self.assertEqual((self.camera.releases, self.model.releases), (1, 1))
        with self.assertRaises(PermissionError):
            self.source.acquire("driver")

    def test_replacing_consent_purges_old_pending_sample_and_restarts_inputs(self):
        self.source.grant_consent(self.consent)
        self.source.acquire("driver")
        self.assertTrue(self.source.poll())
        new_consent = DriverConsent("replacement-test-grant")
        self.source.grant_consent(new_consent)
        self.assertIsNone(self.source.get_latest())
        self.assertEqual((self.camera.releases, self.model.releases), (1, 1))
        self.source.acquire("driver")
        self.assertEqual((self.camera.acquires, self.model.acquires), (2, 2))

    def test_other_feed_id_is_rejected(self):
        with self.assertRaises(ValueError):
            self.source.acquire("wide")

    def test_nv12_copy_owns_bytes_and_checks_layout(self):
        source_bytes = bytearray(range(12))
        copied = cabin_frame(data=source_bytes)
        source_bytes[0] = 255
        self.assertEqual(copied.payload[0], 0)
        self.assertEqual(len(copied.payload), 12)
        self.assertFalse(copied.mirrored_horizontally)
        with self.assertRaises(ValueError):
            own_nv12_frame(frame_id=1, captured_at_ns=1,
                           width=4, height=2, stride=4, uv_offset=8,
                           buffer=b"short")
        with self.assertRaises(ValueError):
            own_nv12_frame(frame_id=1, captured_at_ns=1,
                           width=4, height=2, stride=4, uv_offset=4,
                           buffer=b"x" * 12)

    def test_cereal_driver_state_copy_reads_only_model_outputs(self):
        driver_data = SimpleNamespace(
            facePosition=[0.1, 0.2],
            facePositionStd=[0.01, 0.02],
            faceOrientation=[0.0, 0.1, 0.0],
            faceOrientationStd=[0.1, 0.1, 0.1],
            faceProb=0.9,
            leftEyeProb=0.8,
            rightEyeProb=0.85,
            sunglassesProb=0.05,
        )
        message = SimpleNamespace(driverStateV2=SimpleNamespace(
            frameId=11,
            wheelOnRightProb=0.4,
            leftDriverData=driver_data,
            rightDriverData=driver_data,
        ))
        copied = DriverModelObservation.from_cereal(
            message, published_at_ns=123, valid=True)
        driver_data.facePosition[0] = 9.0
        self.assertEqual(copied.frame_id, 11)
        self.assertEqual(copied.left_driver.face_position, (0.1, 0.2))

    def test_failed_model_acquire_rolls_back_cabin_subscription(self):
        class FailedReader(FakeReader):
            def acquire(self):
                raise OSError("model subscription unavailable")

        camera = FakeReader(cabin_frame())
        model = FailedReader()
        source = DriverFeedSource(camera, model)
        source.grant_consent(self.consent)
        with self.assertRaisesRegex(OSError, "unavailable"):
            source.acquire("driver")
        self.assertEqual((camera.acquires, camera.releases), (1, 1))
        self.assertEqual(model.releases, 1)

    def test_visionipc_binding_uses_pinned_surface_and_logical_only_stop(self):
        class Buffer:
            width, height, stride, uv_offset = 4, 2, 4, 8
            data = memoryview(bytearray(range(12)))

        class StreamType:
            VISION_STREAM_CABIN = 1

        class Client:
            instances = []

            def __init__(self, name, stream, conflate):
                self.args = (name, stream, conflate)
                self.connected = False
                self.frame_id = 23
                self.timestamp_sof = 19_950_000_000
                self.valid = True
                self.receives = 0
                Client.instances.append(self)

            @staticmethod
            def available_streams(name, block):
                assert (name, block) == ("camerad", False)
                return {StreamType.VISION_STREAM_CABIN}

            def is_connected(self):
                return self.connected

            def connect(self, blocking):
                assert blocking is False
                self.connected = True
                return True

            def recv(self, timeout_ms=100):
                assert timeout_ms == 0
                self.receives += 1
                return Buffer()

        loads = []
        reader = VisionIpcCabinReader(
            module_loader=lambda: (loads.append(True) or Client, StreamType),
        )
        self.assertEqual(loads, [])
        with self.assertRaises(PermissionError):
            reader.acquire()
        self.assertEqual(loads, [])
        reader.grant_consent(self.consent)
        reader.acquire()
        self.assertEqual(loads, [True])
        client = Client.instances[0]
        self.assertEqual(client.args, ("camerad", 1, True))
        sample = reader.read_latest()
        self.assertEqual((sample.frame_id, sample.captured_at_ns), (23, 19_950_000_000))
        self.assertEqual(sample.payload, bytes(range(12)))
        self.assertFalse(sample.mirrored_horizontally)
        reader.release()
        self.assertTrue(reader.logical_only_stop)
        self.assertTrue(reader.process_restart_required_to_unsubscribe)
        self.assertIsNone(reader.read_latest())
        reader.acquire()
        self.assertEqual(len(Client.instances), 1)

    def test_visionipc_binding_refuses_missing_cabin_stream(self):
        class StreamType:
            VISION_STREAM_CABIN = 1

        class Client:
            @staticmethod
            def available_streams(name, block):
                return set()

        reader = VisionIpcCabinReader(module_loader=lambda: (Client, StreamType))
        reader.grant_consent(self.consent)
        with self.assertRaisesRegex(OSError, "unavailable"):
            reader.acquire()

    def test_cereal_reader_uses_pinned_conflated_socket_and_retains_after_revoke(self):
        model_data = SimpleNamespace(
            facePosition=[0.1, 0.2], facePositionStd=[0.01, 0.02],
            faceOrientation=[0.0, 0.1, 0.0], faceOrientationStd=[0.1, 0.1, 0.1],
            faceProb=0.9, leftEyeProb=0.8, rightEyeProb=0.85, sunglassesProb=0.05,
        )
        event = SimpleNamespace(
            logMonoTime=555,
            valid=True,
            which=lambda: "driverStateV2",
            driverStateV2=SimpleNamespace(
                frameId=11, wheelOnRightProb=0.4,
                leftDriverData=model_data, rightDriverData=model_data,
            ),
        )

        class Messaging:
            def __init__(self):
                self.subscriptions = []
                self.reads = 0

            def recv_one_or_none(self, socket):
                assert socket is self.socket
                self.reads += 1
                return event

            @property
            def socket(self):
                return self._socket

            @socket.setter
            def socket(self, value):
                self._socket = value

            def sub_sock(self, service, *, conflate):
                self.subscriptions.append((service, conflate))
                self.socket = object()
                return self.socket

        messaging = Messaging()
        reader = CerealDriverStateReader(module_loader=lambda: messaging)
        self.assertEqual(messaging.subscriptions, [])
        self.assertIsNone(reader.read_latest())
        with self.assertRaises(PermissionError):
            reader.acquire()
        self.assertEqual(messaging.subscriptions, [])
        reader.grant_consent(self.consent)
        reader.acquire()
        self.assertEqual(messaging.subscriptions, [("driverStateV2", True)])
        observation = reader.read_latest()
        self.assertEqual(observation.frame_id, 11)
        self.assertEqual(observation.published_at_ns, 555)
        first_socket = reader._socket
        reader.release()
        self.assertIsNone(reader._socket)
        self.assertIsNone(reader.read_latest())
        reader.acquire()
        self.assertEqual(len(messaging.subscriptions), 2)
        self.assertIsNot(reader._socket, first_socket)
        self.assertEqual(reader.read_latest().frame_id, 11)
        reader.revoke_consent(self.consent)
        with self.assertRaises(PermissionError):
            reader.acquire()
        self.assertIsNone(reader._socket)
        reader.grant_consent(self.consent)
        reader.acquire()
        self.assertEqual(len(messaging.subscriptions), 3)
        self.assertEqual(reader.read_latest().frame_id, 11)
        self.assertFalse(reader.process_restart_required_to_unsubscribe)


if __name__ == "__main__":
    unittest.main()
