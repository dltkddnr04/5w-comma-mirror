from __future__ import annotations

from collections import deque
from enum import IntEnum
import threading
import unittest

from zoompilot.road_source import (
    BOOTTIME_CLOCK_DOMAIN,
    H264AccessUnit,
    H264CerealSource,
    H264_FEEDS,
    DEFAULT_MAX_FRAME_AGE_NS,
    ROAD_FEEDS,
    RoadSourceUnavailable,
    VisionIpcRoadSource,
)


def nal(nal_type, body=b"\x80"):
    return b"\x00\x00\x00\x01" + bytes((nal_type,)) + body


SPS_PPS = nal(7) + nal(8)
IDR = nal(5)
P_FRAME = nal(1)


class Stream(IntEnum):
    NARROW = 0
    WIDE = 2


class FakeBuffer:
    def __init__(self, data=bytes(range(12)), *, width=4, height=2,
                 stride=4, uv_offset=8):
        self.data = bytearray(data)
        self.width = width
        self.height = height
        self.stride = stride
        self.uv_offset = uv_offset


class FakeClient:
    available = {Stream.WIDE, Stream.NARROW}
    instances = []
    should_connect = True

    @classmethod
    def available_streams(cls, name, block=True):
        cls.discovery_calls.append((name, block))
        return set(cls.available)

    discovery_calls = []

    def __init__(self, name, stream, conflate):
        self.name = name
        self.stream = stream
        self.conflate = conflate
        self.connected = False
        self.connect_count = 0
        self.closed = False
        self.disconnect_on_next_recv = False
        self.frames = deque()
        self.frame_id = None
        self.timestamp_sof = None
        self.timestamp_eof = None
        type(self).instances.append(self)

    def connect(self, blocking=True):
        self.connect_count += 1
        self.connect_blocking = blocking
        self.connected = type(self).should_connect
        return self.connected

    def is_connected(self):
        return self.connected

    def recv(self, timeout_ms=100):
        self.recv_timeout_ms = timeout_ms
        if self.disconnect_on_next_recv:
            self.disconnect_on_next_recv = False
            self.connected = False
            return None
        if not self.frames:
            return None
        frame_id, sof, eof, buffer = self.frames.popleft()
        self.frame_id = frame_id
        self.timestamp_sof = sof
        self.timestamp_eof = eof
        return buffer

    def close(self):
        self.closed = True


class FakeIdx:
    def __init__(self, frame_id=0, timestamp_eof=950_000_000, flags=0):
        self.frameId = frame_id
        self.timestampEof = timestamp_eof
        self.flags = flags


class FakeEncodedMessage:
    def __init__(self, *, frame_id=0, timestamp_eof=950_000_000,
                 width=1344, height=760, flags=0, header=b"", data=P_FRAME):
        self.idx = FakeIdx(frame_id, timestamp_eof, flags)
        self.width = width
        self.height = height
        self.header = memoryview(header)
        self.data = memoryview(data)


class FakeEvent:
    def __init__(self, topic, message):
        self._topic = topic
        setattr(self, topic, message)

    def which(self):
        return self._topic


class FakeSocket:
    def __init__(self, topic):
        self.topic = topic
        self.events = deque()


class FakeMessaging:
    def __init__(self):
        self.subscriptions = []
        self.raise_on_receive = False

    def sub_sock(self, service, *, conflate):
        socket = FakeSocket(service)
        self.subscriptions.append((service, conflate, socket))
        return socket

    def recv_one_or_none(self, socket):
        if self.raise_on_receive:
            raise RuntimeError("simulated Cereal receive failure")
        return socket.events.popleft() if socket.events else None


class H264CerealSourceTests(unittest.TestCase):
    def setUp(self):
        self.messaging = FakeMessaging()
        self.now = 1_000_000_000
        self.source = H264CerealSource(
            messaging=self.messaging,
            boottime_ns=lambda: self.now,
        )

    def event(self, feed, **kwargs):
        topic = H264_FEEDS[feed]
        return FakeEvent(topic, FakeEncodedMessage(**kwargs))

    def test_feed_topic_mapping_and_conflated_passive_subscription(self):
        self.assertEqual(H264_FEEDS["wide"], "livestreamWideRoadEncodeData")
        self.assertEqual(H264_FEEDS["narrow"], "livestreamNarrowRoadEncodeData")
        self.source.acquire("wide")
        self.source.acquire("narrow")
        self.assertEqual([s[0] for s in self.messaging.subscriptions], [
            "livestreamWideRoadEncodeData", "livestreamNarrowRoadEncodeData"
        ])
        self.assertTrue(all(s[1] for s in self.messaging.subscriptions))

    def test_no_publisher_frame_is_explicitly_unavailable(self):
        self.source.acquire("wide")
        self.assertIsNone(self.source.read_access_unit("wide"))
        self.assertEqual(self.source.last_error["wide"], "publisher_or_frame_unavailable")

    def test_startup_waits_for_codec_config_then_idr_and_owns_access_unit(self):
        self.source.acquire("wide")
        socket = self.messaging.subscriptions[0][2]
        socket.events.append(self.event("wide", frame_id=10, header=SPS_PPS, data=P_FRAME))
        self.assertIsNone(self.source.read_access_unit("wide"))
        self.assertEqual(self.source.last_error["wide"], "waiting_for_codec_config_and_idr")

        source_data = bytearray(IDR)
        socket.events.append(self.event("wide", frame_id=11, timestamp_eof=960_000_000,
                                        flags=0x0008, data=source_data))
        frame = self.source.read_access_unit("wide")
        self.assertIsInstance(frame, H264AccessUnit)
        self.assertEqual(frame.codec_config, SPS_PPS)
        self.assertEqual(frame.payload, IDR)
        self.assertIs(type(frame.payload), bytes)
        self.assertEqual(frame.timestamp_eof_ns, 960_000_000)
        self.assertEqual(frame.clock_domain.value, "boottime_ns")
        source_data[:] = b"x" * len(source_data)
        self.assertEqual(frame.payload, IDR)

        socket.events.append(self.event("wide", frame_id=12, timestamp_eof=970_000_000,
                                        header=SPS_PPS, data=nal(1, b"\x81")))
        next_frame = self.source.read_access_unit("wide")
        self.assertEqual(next_frame.payload, nal(1, b"\x81"))
        self.assertFalse(next_frame.keyframe)

    def test_keyframe_flag_does_not_substitute_for_an_idr_nal(self):
        self.source.acquire("wide")
        socket = self.messaging.subscriptions[0][2]
        socket.events.append(self.event("wide", frame_id=1, header=SPS_PPS,
                                        flags=0x0008, data=P_FRAME))
        self.assertIsNone(self.source.read_access_unit("wide"))
        self.assertEqual(self.source.last_error["wide"], "h264_keyframe_flag_nal_mismatch")
        socket.events.append(self.event("wide", frame_id=2, header=SPS_PPS,
                                        flags=0x0008, data=IDR))
        self.assertTrue(self.source.read_access_unit("wide").keyframe)

    def test_invalid_codec_config_and_malformed_nal_fail_closed(self):
        self.source.acquire("wide")
        socket = self.messaging.subscriptions[0][2]
        socket.events.append(self.event("wide", frame_id=1, header=nal(7),
                                        flags=0x0008, data=IDR))
        self.assertIsNone(self.source.read_access_unit("wide"))
        self.assertEqual(self.source.last_error["wide"], "h264_metadata_invalid")
        socket.events.append(self.event("wide", frame_id=2, header=SPS_PPS,
                                        flags=0x0008, data=b"\x00\x00\x00\x08\x65"))
        self.assertIsNone(self.source.read_access_unit("wide"))
        self.assertEqual(self.source.last_error["wide"], "h264_metadata_invalid")

    def test_four_byte_length_prefixed_nals_are_parsed(self):
        self.source.acquire("wide")
        socket = self.messaging.subscriptions[0][2]
        length_prefix = lambda n: len(n).to_bytes(4, "big") + n
        config = length_prefix(b"\x67\x80") + length_prefix(b"\x68\x80")
        idr = length_prefix(b"\x65\x80")
        socket.events.append(self.event("wide", frame_id=1, header=config,
                                        flags=0x0008, data=idr))
        frame = self.source.read_access_unit("wide")
        self.assertIsNotNone(frame)
        self.assertTrue(frame.keyframe)

    def test_receive_exception_clears_config_until_fresh_idr(self):
        self.source.acquire("wide")
        socket = self.messaging.subscriptions[0][2]
        socket.events.append(self.event("wide", frame_id=1, header=SPS_PPS,
                                        flags=0x0008, data=IDR))
        self.assertIsNotNone(self.source.read_access_unit("wide"))

        self.messaging.raise_on_receive = True
        self.assertIsNone(self.source.read_access_unit("wide"))
        self.assertEqual(self.source.last_error["wide"], "cereal_receive_failed")
        self.messaging.raise_on_receive = False
        socket.events.append(self.event("wide", frame_id=2, data=P_FRAME))
        self.assertIsNone(self.source.read_access_unit("wide"))
        socket.events.append(self.event("wide", frame_id=3, flags=0x0008, data=IDR))
        self.assertIsNone(self.source.read_access_unit("wide"))
        config2 = nal(7, b"\x81") + nal(8, b"\x82")
        socket.events.append(self.event("wide", frame_id=4, header=config2, data=P_FRAME))
        self.assertIsNone(self.source.read_access_unit("wide"))
        socket.events.append(self.event("wide", frame_id=5, flags=0x0008, data=IDR))
        recovered = self.source.read_access_unit("wide")
        self.assertEqual(recovered.codec_config, config2)
        self.assertEqual(recovered.payload, IDR)

    def test_config_only_unit_is_retained_until_next_idr(self):
        self.source.acquire("wide")
        socket = self.messaging.subscriptions[0][2]
        socket.events.append(self.event("wide", frame_id=20, header=SPS_PPS, data=b""))
        self.assertIsNone(self.source.read_access_unit("wide"))
        socket.events.append(self.event("wide", frame_id=21, flags=0x0008, data=IDR))
        frame = self.source.read_access_unit("wide")
        self.assertEqual(frame.codec_config, SPS_PPS)
        self.assertEqual(frame.payload, IDR)

    def test_conflated_sequence_gap_requires_new_config_and_idr(self):
        self.source.acquire("narrow")
        socket = self.messaging.subscriptions[0][2]
        socket.events.append(self.event("narrow", frame_id=1, header=SPS_PPS,
                                        flags=0x0008, data=IDR))
        self.assertIsNotNone(self.source.read_access_unit("narrow"))
        socket.events.append(self.event("narrow", frame_id=3, data=P_FRAME))
        self.assertIsNone(self.source.read_access_unit("narrow"))
        self.assertEqual(self.source.last_error["narrow"], "waiting_for_codec_config_and_idr")
        socket.events.append(self.event("narrow", frame_id=4, flags=0x0008, data=IDR))
        self.assertIsNone(self.source.read_access_unit("narrow"))
        config2 = nal(7, b"\x81") + nal(8, b"\x82")
        socket.events.append(self.event("narrow", frame_id=5, header=config2, data=P_FRAME))
        self.assertIsNone(self.source.read_access_unit("narrow"))
        socket.events.append(self.event("narrow", frame_id=6, flags=0x0008, data=IDR))
        recovered = self.source.read_access_unit("narrow")
        self.assertEqual(recovered.codec_config, config2)
        self.assertEqual(recovered.payload, IDR)

    def test_malformed_timestamps_dimensions_and_oversize_fail_closed(self):
        self.source.acquire("wide")
        socket = self.messaging.subscriptions[0][2]
        socket.events.append(self.event("wide", frame_id=1, header=SPS_PPS,
                                        flags=0x0008, width=0, data=IDR))
        self.assertIsNone(self.source.read_access_unit("wide"))
        self.assertEqual(self.source.last_error["wide"], "h264_metadata_invalid")
        socket.events.append(self.event("wide", frame_id=2, timestamp_eof=1_100_000_000,
                                        header=SPS_PPS, flags=0x0008, data=IDR))
        self.assertIsNone(self.source.read_access_unit("wide"))
        self.assertEqual(self.source.last_error["wide"], "h264_timestamp_stale_or_clock_mismatch")

        limited = H264CerealSource(messaging=self.messaging, boottime_ns=lambda: self.now,
                                   max_unit_bytes=4)
        limited.acquire("narrow")
        narrow_socket = self.messaging.subscriptions[-1][2]
        narrow_socket.events.append(self.event("narrow", frame_id=1, header=SPS_PPS, data=IDR))
        self.assertIsNone(limited.read_access_unit("narrow"))
        self.assertEqual(limited.last_error["narrow"], "h264_metadata_invalid")

    def test_release_denies_reads_and_reacquire_reuses_subscription_with_new_epoch(self):
        self.source.acquire("wide")
        socket = self.messaging.subscriptions[0][2]
        socket.events.append(self.event("wide", frame_id=1, header=SPS_PPS,
                                        flags=0x0008, data=IDR))
        first = self.source.read_access_unit("wide")
        self.source.release("wide")
        with self.assertRaisesRegex(RoadSourceUnavailable, "not acquired"):
            self.source.read_access_unit("wide")
        self.source.acquire("wide")
        self.assertEqual(len(self.messaging.subscriptions), 1)
        socket.events.append(self.event("wide", frame_id=2, header=SPS_PPS,
                                        flags=0x0008, data=IDR))
        second = self.source.read_access_unit("wide")
        self.assertNotEqual(first.epoch, second.epoch)

    def test_noncanonical_feeds_are_rejected(self):
        with self.assertRaises(ValueError):
            self.source.acquire("driver")


class VisionIpcRoadSourceTests(unittest.TestCase):
    def setUp(self):
        FakeClient.instances = []
        FakeClient.discovery_calls = []
        FakeClient.available = {Stream.WIDE, Stream.NARROW}
        FakeClient.should_connect = True
        self.now = [1_000_000_000]
        self.source = VisionIpcRoadSource(
            client_factory=FakeClient,
            stream_types={"wide": Stream.WIDE, "narrow": Stream.NARROW},
            boottime_ns=lambda: self.now[0],
        )

    def test_fixed_feed_mapping_and_camera_topics(self):
        self.assertEqual(ROAD_FEEDS["wide"]["stream_name"], "VISION_STREAM_WIDE_ROAD")
        self.assertEqual(ROAD_FEEDS["wide"]["camera_state_topic"], "wideRoadCameraState")
        self.assertEqual(ROAD_FEEDS["narrow"]["stream_name"], "VISION_STREAM_NARROW_ROAD")
        self.assertEqual(ROAD_FEEDS["narrow"]["camera_state_topic"], "narrowRoadCameraState")
        self.source.acquire("wide")
        self.source.acquire("narrow")
        self.assertEqual([client.stream for client in FakeClient.instances], [Stream.WIDE, Stream.NARROW])
        self.assertTrue(all(client.conflate for client in FakeClient.instances))
        self.assertTrue(all(client.connect_blocking is False for client in FakeClient.instances))
        self.assertEqual(FakeClient.discovery_calls, [("camerad", False), ("camerad", False)])
        FakeClient.instances[0].frames.append((1, 900_000_000, 950_000_000, FakeBuffer()))
        self.source.read_frame("wide")
        self.assertEqual(FakeClient.instances[0].recv_timeout_ms, 0)

    def test_owned_nv12_payload_keeps_monotonic_camera_pts_and_layout(self):
        self.source.acquire("wide")
        client = FakeClient.instances[0]
        original_buffer = FakeBuffer()
        client.frames.append((7, 900_000_000, 950_000_000, original_buffer))

        frame = self.source.read_frame("wide")
        epoch = frame.epoch

        self.assertEqual(frame.feed_id, "wide")
        self.assertEqual(frame.sequence, 7)
        self.assertTrue(epoch)
        self.assertEqual(frame.timestamp_sof_ns, 900_000_000)
        self.assertEqual(frame.timestamp_eof_ns, 950_000_000)
        self.assertEqual(frame.received_at_boottime_ns, self.now[0])
        self.assertEqual(frame.capture_age_ns, 50_000_000)
        self.assertEqual(frame.clock_domain, BOOTTIME_CLOCK_DOMAIN)
        self.assertEqual((frame.width, frame.height, frame.stride, frame.uv_offset), (4, 2, 4, 8))
        self.assertEqual(frame.pixel_format, "NV12")
        self.assertEqual(frame.orientation, "upstream_native")
        self.assertIs(type(frame.payload), bytes)
        original_payload = frame.payload
        original_buffer.data[:] = b"z" * len(original_buffer.data)
        self.assertEqual(frame.payload, original_payload)

        self.source.release("wide")
        with self.assertRaisesRegex(RoadSourceUnavailable, "not acquired"):
            self.source.read_frame("wide")
        self.source.acquire("wide")
        self.assertEqual(len(FakeClient.instances), 1)
        self.assertIs(FakeClient.instances[0], client)
        client.frames.append((7, 900_000_000, 950_000_000, FakeBuffer()))
        reacquired_frame = self.source.read_frame("wide")
        self.assertNotEqual(reacquired_frame.epoch, epoch)

    def test_pinned_visionipc_binding_buffer_without_len_uses_memoryview_nbytes(self):
        self.source.acquire("wide")
        client = FakeClient.instances[0]
        buffer = FakeBuffer()
        buffer.data = memoryview(buffer.data)
        self.assertFalse(hasattr(buffer, "len"))
        client.frames.append((9, 900_000_000, 950_000_000, buffer))

        frame = self.source.read_frame("wide")

        self.assertEqual(frame.payload, bytes(range(12)))
        self.assertEqual(len(frame.payload), 12)

    def test_exported_memoryview_byte_size_is_bounded_before_copy(self):
        source = VisionIpcRoadSource(
            client_factory=FakeClient,
            stream_types={"wide": Stream.WIDE, "narrow": Stream.NARROW},
            boottime_ns=lambda: self.now[0],
            max_frame_bytes=11,
        )
        source.acquire("wide")
        client = FakeClient.instances[-1]
        client.frames.append((1, 900_000_000, 950_000_000, FakeBuffer()))
        self.assertIsNone(source.read_frame("wide"))
        self.assertEqual(source.last_error["wide"], "camera_frame_metadata_invalid")

    def test_missing_stream_refuses_before_creating_client(self):
        FakeClient.available = {Stream.WIDE}
        with self.assertRaisesRegex(RoadSourceUnavailable, "narrow road stream is unavailable"):
            self.source.acquire("narrow")
        self.assertEqual(FakeClient.instances, [])
        self.assertEqual(self.source.last_error["narrow"], "camera_stream_unavailable")

    def test_failed_nonblocking_connect_retains_slot_for_retry(self):
        FakeClient.should_connect = False
        with self.assertRaisesRegex(RoadSourceUnavailable, "connect failed"):
            self.source.acquire("wide")
        self.assertEqual(len(FakeClient.instances), 1)
        client = FakeClient.instances[0]
        self.assertFalse(client.closed)
        with self.assertRaisesRegex(RoadSourceUnavailable, "not acquired"):
            self.source.read_frame("wide")
        FakeClient.should_connect = True
        self.source.acquire("wide")
        self.assertEqual(len(FakeClient.instances), 1)
        self.assertIs(FakeClient.instances[0], client)

    def test_no_frame_and_stale_or_future_clock_values_are_not_forwarded(self):
        self.source.acquire("wide")
        client = FakeClient.instances[0]
        self.assertIsNone(self.source.read_frame("wide"))

        client.frames.append((1, 100_000_000, 200_000_000, FakeBuffer()))
        self.assertIsNone(self.source.read_frame("wide"))
        self.assertEqual(self.source.last_error["wide"], "camera_frame_stale_or_clock_mismatch")

    def test_monotonic_timestamp_mismatched_with_boottime_fails_closed(self):
        self.source.acquire("wide")
        client = FakeClient.instances[0]
        # A CLOCK_MONOTONIC timestamp can be behind BOOTTIME after suspend;
        # never reinterpret it or silently assign it a different domain.
        client.frames.append((1, 900_000_000, 1_001_000_000, FakeBuffer()))
        self.assertIsNone(self.source.read_frame("wide"))
        self.assertEqual(self.source.last_error["wide"], "camera_frame_stale_or_clock_mismatch")

    def test_source_boottime_regression_is_rejected_independently_of_arrival_clock(self):
        self.source.acquire("wide")
        client = FakeClient.instances[0]
        client.frames.append((1, 900_000_000, 950_000_000, FakeBuffer()))
        self.assertIsNotNone(self.source.read_frame("wide"))
        client.frames.append((2, 850_000_000, 900_000_000, FakeBuffer()))
        self.assertIsNone(self.source.read_frame("wide"))
        self.assertEqual(self.source.last_error["wide"], "camera_source_clock_moved_backwards")

        client.frames.append((2, 1_100_000_000, 1_200_000_000, FakeBuffer()))
        self.assertIsNone(self.source.read_frame("wide"))
        self.assertEqual(self.source.last_error["wide"], "camera_frame_stale_or_clock_mismatch")

    def test_invalid_metadata_and_truncated_payload_fail_closed(self):
        self.source.acquire("narrow")
        client = FakeClient.instances[0]
        client.frames.append((1, 950_000_000, 900_000_000, FakeBuffer()))
        self.assertIsNone(self.source.read_frame("narrow"))

        client.frames.append((8, 900_000_000, 950_000_000,
                              FakeBuffer(data=b"short")))
        self.assertIsNone(self.source.read_frame("narrow"))
        self.assertEqual(self.source.last_error["narrow"], "camera_frame_metadata_invalid")

    def test_zero_sequence_is_valid_after_camera_restart(self):
        self.source.acquire("wide")
        client = FakeClient.instances[0]
        client.frames.append((0, 900_000_000, 950_000_000, FakeBuffer()))
        frame = self.source.read_frame("wide")
        self.assertEqual(frame.sequence, 0)

    def test_refcounted_release_retains_reader_slot_and_denies_idle_reads(self):
        self.source.acquire("wide")
        self.source.acquire("wide")
        client = FakeClient.instances[0]
        self.source.release("wide")
        self.assertFalse(client.closed)
        self.source.release("wide")
        with self.assertRaisesRegex(RoadSourceUnavailable, "not acquired"):
            self.source.read_frame("wide")
        self.source.release("wide")
        self.assertEqual(len(FakeClient.instances), 1)
        self.assertFalse(client.closed)
        self.source.acquire("wide")
        self.assertEqual(len(FakeClient.instances), 1)
        self.assertIs(FakeClient.instances[0], client)

    def test_blocked_wide_reader_does_not_block_narrow_reader(self):
        self.source.acquire("wide")
        self.source.acquire("narrow")
        wide, narrow = FakeClient.instances
        entered, proceed = threading.Event(), threading.Event()
        original_recv = wide.recv

        def blocking_recv(timeout_ms=100):
            entered.set()
            proceed.wait(2)
            return original_recv(timeout_ms=timeout_ms)

        wide.recv = blocking_recv
        wide.frames.append((1, 900_000_000, 950_000_000, FakeBuffer()))
        narrow.frames.append((1, 900_000_000, 950_000_000, FakeBuffer()))
        wide_result = []
        thread = threading.Thread(target=lambda: wide_result.append(self.source.read_frame("wide")))
        thread.start()
        self.assertTrue(entered.wait(1))
        narrow_frame = self.source.read_frame("narrow")
        self.assertEqual(narrow_frame.feed_id, "narrow")
        proceed.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(wide_result[0].feed_id, "wide")

    def test_wide_receive_failure_reconnects_only_wide_on_next_demand(self):
        self.source.acquire("wide")
        self.source.acquire("narrow")
        wide, narrow = FakeClient.instances
        wide_recv = wide.recv

        def fail_receive(timeout_ms=0):
            raise OSError("synthetic VisionIPC disconnect")

        wide.recv = fail_receive
        with self.assertRaisesRegex(RoadSourceUnavailable, "VisionIPC receive failed"):
            self.source.read_frame("wide")

        self.assertFalse(self.source._connections["wide"].connected)
        self.assertTrue(self.source._connections["narrow"].connected)
        self.assertEqual(self.source.last_error["wide"], "visionipc_receive_failed")

        narrow.frames.append((1, 900_000_000, 950_000_000, FakeBuffer()))
        self.assertEqual(self.source.read_frame("narrow").feed_id, "narrow")
        self.assertEqual(self.source._connections["narrow"].references, 1)

        self.source.release("wide")
        wide.recv = wide_recv
        wide.frames.append((2, 900_000_000, 950_000_000, FakeBuffer()))
        self.source.acquire("wide")
        self.assertEqual(wide.connect_count, 2)
        self.assertEqual(self.source.read_frame("wide").sequence, 2)
        self.assertEqual(self.source._connections["narrow"].references, 1)

    def test_server_restart_none_result_reconnects_only_wide(self):
        self.source.acquire("wide")
        self.source.acquire("narrow")
        wide, narrow = FakeClient.instances
        wide.disconnect_on_next_recv = True

        with self.assertRaisesRegex(RoadSourceUnavailable, "VisionIPC server restarted"):
            self.source.read_frame("wide")

        self.assertFalse(self.source._connections["wide"].connected)
        self.assertTrue(self.source._connections["narrow"].connected)
        self.assertEqual(self.source.last_error["wide"], "visionipc_server_restarted")

        narrow.frames.append((1, 900_000_000, 950_000_000, FakeBuffer()))
        self.assertEqual(self.source.read_frame("narrow").feed_id, "narrow")

        self.source.release("wide")
        wide.frames.append((2, 900_000_000, 950_000_000, FakeBuffer()))
        self.source.acquire("wide")
        self.assertEqual(wide.connect_count, 2)
        self.assertEqual(self.source.read_frame("wide").sequence, 2)
        self.assertEqual(self.source._connections["narrow"].references, 1)

    def test_reconnecting_wide_does_not_hold_shared_source_lock(self):
        self.source.acquire("wide")
        self.source.acquire("narrow")
        wide, narrow = FakeClient.instances
        self.source.release("wide")
        with self.source._lock:
            self.source._connections["wide"].connected = False

        connect_entered = threading.Event()
        continue_connect = threading.Event()
        original_connect = wide.connect
        wide_acquired = []
        narrow_read = []
        narrow_done = threading.Event()

        def slow_connect(blocking=False):
            connect_entered.set()
            continue_connect.wait(1)
            return original_connect(blocking)

        wide.connect = slow_connect
        wide_thread = threading.Thread(target=lambda: wide_acquired.append(self.source.acquire("wide")))
        wide_thread.start()
        self.assertTrue(connect_entered.wait(1))

        narrow.frames.append((1, 900_000_000, 950_000_000, FakeBuffer()))

        def read_narrow():
            narrow_read.append(self.source.read_frame("narrow"))
            narrow_done.set()

        narrow_thread = threading.Thread(target=read_narrow)
        narrow_thread.start()
        narrow_completed_during_reconnect = narrow_done.wait(0.2)
        continue_connect.set()
        wide_thread.join(1)
        narrow_thread.join(1)

        self.assertTrue(narrow_completed_during_reconnect,
                        "slow Wide reconnect held the shared lock needed by Narrow")
        self.assertFalse(wide_thread.is_alive())
        self.assertFalse(narrow_thread.is_alive())
        self.assertEqual(wide.connect_count, 2)
        self.assertEqual(narrow_read[0].feed_id, "narrow")
        self.assertEqual(self.source._connections["wide"].references, 1)

    def test_driver_or_ui_feed_is_not_a_road_source(self):
        for feed in ("ui", "driver", "unknown"):
            with self.subTest(feed=feed), self.assertRaises(ValueError):
                self.source.acquire(feed)

    def test_invalid_staleness_limit_is_rejected(self):
        with self.assertRaises(ValueError):
            VisionIpcRoadSource(max_frame_age_ns=0)
        self.assertGreater(DEFAULT_MAX_FRAME_AGE_NS, 0)


if __name__ == "__main__":
    unittest.main()
