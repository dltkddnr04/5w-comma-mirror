from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
import unittest

from comma.media_contract import (
    CANONICAL_FEEDS, PRIMARY, SECONDARY, AccessUnitKind, CapturedFrame,
    ClockDomain, DriverConsent, EncodedAccessUnit, MediaSession, QueueResult,
    SubscriberQueue, decode_ipc_message, encode_ipc_message, secondary_feeds,
)


def unit(kind: AccessUnitKind, seq: int, data: bytes = b"x", feed: str = "wide", profile=PRIMARY):
    return EncodedAccessUnit(feed, seq, 1_000_000 + seq, ClockDomain.MONOTONIC_NS,
                             kind, data, profile)


class FakeSource:
    def __init__(self):
        self.acquired = []
        self.released = []
        self.lock = threading.Lock()

    def acquire(self, feed_id):
        with self.lock:
            self.acquired.append(feed_id)

    def release(self, feed_id):
        with self.lock:
            self.released.append(feed_id)


class FakeEncoder:
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()

    def encode(self, frame, profile):
        with self.lock:
            self.calls.append((frame.feed_id, profile))
            previous = sum(1 for feed_id, selected in self.calls[:-1]
                           if feed_id == frame.feed_id and selected == profile)
        if previous:
            return (EncodedAccessUnit(frame.feed_id, frame.sequence, frame.captured_at_ns,
                                      frame.clock_domain, AccessUnitKind.P, b"p", profile),)
        return (EncodedAccessUnit(frame.feed_id, frame.sequence, frame.captured_at_ns,
                                  frame.clock_domain, AccessUnitKind.CONFIG, b"cfg", profile),
                EncodedAccessUnit(frame.feed_id, frame.sequence, frame.captured_at_ns,
                                  frame.clock_domain, AccessUnitKind.IDR, b"idr", profile))

    def acquire(self, feed_id, profile):
        pass

    def release(self, feed_id, profile):
        pass


def frame(feed="wide", seq=1, payload=b"raw"):
    return CapturedFrame(feed, seq, 2_000_000 + seq, ClockDomain.MONOTONIC_NS,
                         1280, 720, payload)


class RegistryAndQueueTests(unittest.TestCase):
    def test_canonical_order_profiles_and_aspect_ratio(self):
        self.assertEqual(CANONICAL_FEEDS, ("ui", "wide", "narrow", "driver"))
        for primary, secondary in zip(CANONICAL_FEEDS, (
            ("wide", "narrow", "driver"), ("ui", "narrow", "driver"),
            ("ui", "wide", "driver"), ("ui", "wide", "narrow"),
        )):
            self.assertEqual(secondary_feeds(primary), secondary)
        self.assertEqual((PRIMARY.fps, SECONDARY.fps), (20, 5))
        self.assertEqual(frame().aspect_ratio, 1280 / 720)

    def test_queue_requires_config_and_idr_then_recovers_after_overflow(self):
        queue = SubscriberQueue(max_items=3, max_bytes=30)
        self.assertEqual(queue.put(unit(AccessUnitKind.P, 1)), QueueResult.DROPPED_UNTIL_IDR)
        queue.put(unit(AccessUnitKind.CONFIG, 1))
        queue.put(unit(AccessUnitKind.IDR, 1))
        queue.put(unit(AccessUnitKind.P, 2, b"p" * 20))
        self.assertEqual(queue.put(unit(AccessUnitKind.P, 3, b"p" * 20)),
                         QueueResult.OVERFLOW_RECOVERY)
        self.assertEqual(queue.depth, 0)
        self.assertEqual(queue.put(unit(AccessUnitKind.P, 4)), QueueResult.DROPPED_UNTIL_IDR)
        queue.put(unit(AccessUnitKind.CONFIG, 5))
        self.assertEqual(queue.put(unit(AccessUnitKind.IDR, 6)), QueueResult.ACCEPTED)
        self.assertEqual([queue.get().kind, queue.get().kind],
                         [AccessUnitKind.CONFIG, AccessUnitKind.IDR])

    def test_discontinuity_invalidates_p_frame_dependency_until_new_configuration_and_idr(self):
        queue = SubscriberQueue(max_items=8, max_bytes=128)
        queue.put(unit(AccessUnitKind.CONFIG, 1))
        queue.put(unit(AccessUnitKind.IDR, 1))
        queue.put(unit(AccessUnitKind.P, 2))
        queue.mark_discontinuity()
        self.assertEqual(queue.put(unit(AccessUnitKind.P, 3)), QueueResult.DROPPED_UNTIL_IDR)
        queue.put(unit(AccessUnitKind.CONFIG, 4))
        queue.put(unit(AccessUnitKind.IDR, 4))
        self.assertEqual(queue.depth, 2)

    def test_encoded_discontinuity_marker_resets_configuration_and_decode_state(self):
        queue = SubscriberQueue(max_items=8, max_bytes=128)
        queue.put(unit(AccessUnitKind.CONFIG, 1))
        queue.put(unit(AccessUnitKind.IDR, 1))
        self.assertEqual(queue.put(unit(AccessUnitKind.DISCONTINUITY, 2, b"")),
                         QueueResult.DROPPED_UNTIL_IDR)
        self.assertEqual(queue.put(unit(AccessUnitKind.P, 3)), QueueResult.DROPPED_UNTIL_IDR)
        self.assertEqual(queue.put(unit(AccessUnitKind.IDR, 4)), QueueResult.OVERFLOW_RECOVERY)
        queue.put(unit(AccessUnitKind.CONFIG, 5))
        self.assertEqual(queue.put(unit(AccessUnitKind.IDR, 5)), QueueResult.ACCEPTED)

    def test_repeated_configuration_and_idr_after_config_consumed_preserve_decode_order(self):
        queue = SubscriberQueue(max_items=8, max_bytes=64)
        queue.put(unit(AccessUnitKind.CONFIG, 1, b"sps-pps"))
        queue.put(unit(AccessUnitKind.IDR, 1, b"idr"))
        self.assertEqual(queue.get().kind, AccessUnitKind.CONFIG)
        self.assertEqual(queue.get().kind, AccessUnitKind.IDR)
        queue.put(unit(AccessUnitKind.CONFIG, 2, b"sps-pps"))
        queue.put(unit(AccessUnitKind.IDR, 2, b"idr"))
        self.assertEqual(queue.get().kind, AccessUnitKind.IDR)
        queue.mark_discontinuity()
        self.assertEqual(queue.put(unit(AccessUnitKind.IDR, 3)), QueueResult.OVERFLOW_RECOVERY)

    def test_replacement_idr_replays_configuration_until_subscriber_consumes_it(self):
        queue = SubscriberQueue(max_items=8, max_bytes=64)
        queue.put(unit(AccessUnitKind.CONFIG, 1, b"sps-pps"))
        queue.put(unit(AccessUnitKind.IDR, 1, b"idr-1"))
        queue.put(unit(AccessUnitKind.IDR, 2, b"idr-2"))
        self.assertEqual([queue.get().kind, queue.get().kind],
                         [AccessUnitKind.CONFIG, AccessUnitKind.IDR])

    def test_oversized_configuration_fails_closed(self):
        queue = SubscriberQueue(max_items=8, max_bytes=4)
        self.assertEqual(queue.put(unit(AccessUnitKind.CONFIG, 1, b"12345")),
                         QueueResult.OVERFLOW_RECOVERY)
        self.assertEqual(queue.put(unit(AccessUnitKind.P, 2)), QueueResult.DROPPED_UNTIL_IDR)

    def test_typed_ipc_round_trip_and_rejects_malformed_and_oversized_records(self):
        original, encoded = frame(), unit(AccessUnitKind.IDR, 1)
        marker = unit(AccessUnitKind.DISCONTINUITY, 1, b"")
        boot_time = CapturedFrame("wide", 9, 3_000_000,
                                  ClockDomain.BOOTTIME_NS, 2, 1, b"nv12")
        self.assertEqual(decode_ipc_message(encode_ipc_message(original)), original)
        self.assertEqual(decode_ipc_message(encode_ipc_message(encoded)), encoded)
        self.assertEqual(decode_ipc_message(encode_ipc_message(marker)), marker)
        self.assertEqual(decode_ipc_message(encode_ipc_message(boot_time)), boot_time)
        record = encode_ipc_message(original)
        bad_kind = bytearray(record)
        bad_kind[7] = 255
        bad_version = bytearray(record)
        bad_version[4] = 255
        bad_clock_domain = bytearray(record)
        bad_clock_domain[9] = 255
        oversize_length = bytearray(record)
        size_offset = len(record) - len(original.payload) - 4
        oversize_length[size_offset:size_offset + 4] = (8 * 1024 * 1024 + 1).to_bytes(4, "big")
        for malformed in (record[:5], record[:-1], record + b"x", b"BAD!" + record[4:],
                          bytes(bad_kind), bytes(bad_version), bytes(bad_clock_domain),
                          bytes(oversize_length)):
            with self.assertRaises(ValueError):
                decode_ipc_message(malformed)
        with self.assertRaises(ValueError):
            CapturedFrame("ui", 1, 1, ClockDomain.MONOTONIC_NS, 1, 1,
                          b"x" * (8 * 1024 * 1024 + 1))
        with self.assertRaises(ValueError):
            CapturedFrame("ui", 1, 1, "wall-clock", 1, 1, b"x")
        with self.assertRaises(ValueError):
            EncodedAccessUnit("ui", 1, 1, ClockDomain.MONOTONIC_NS,
                              "idr", b"x")


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.source = FakeSource()
        self.encoder = FakeEncoder()
        self.now = [10.0]
        self.session = MediaSession(self.source, self.encoder, idle_seconds=2,
                                    clock=lambda: self.now[0])

    def test_demand_is_deduplicated_per_feed_and_profile_then_idle_released(self):
        subs = [self.session.subscribe("wide", PRIMARY) for _ in range(8)]
        self.assertEqual(self.source.acquired, ["wide"])
        self.assertEqual(self.session.demand_count("wide", PRIMARY), 8)
        for sub in subs:
            sub.close()
        self.now[0] += 2.1
        self.assertEqual(self.session.cleanup_idle(), (("wide", PRIMARY),))
        self.assertEqual(self.source.released, ["wide"])

    def test_concurrent_subscribe_creates_single_source_and_shares_encoded_profile(self):
        barrier = threading.Barrier(12)

        def subscribe(_):
            barrier.wait()
            return self.session.subscribe("narrow", SECONDARY)

        with ThreadPoolExecutor(max_workers=12) as pool:
            subs = list(pool.map(subscribe, range(12)))
        self.assertEqual(self.source.acquired, ["narrow"])
        results = self.session.publish(frame("narrow"))
        self.assertEqual(len(results), 12)
        self.assertEqual(len(self.encoder.calls), 1)
        for sub in subs:
            self.assertEqual(sub.get().kind, AccessUnitKind.CONFIG)
            sub.close()

    def test_profiles_share_one_feed_source_until_both_become_idle(self):
        primary = self.session.subscribe("wide", PRIMARY)
        secondary = self.session.subscribe("wide", SECONDARY)
        primary.close()
        self.now[0] += 2.1
        self.assertEqual(self.session.cleanup_idle(), (("wide", PRIMARY),))
        self.assertEqual(self.source.released, [])
        secondary.close()
        self.now[0] += 2.1
        self.assertEqual(self.session.cleanup_idle(), (("wide", SECONDARY),))
        self.assertEqual(self.source.released, ["wide"])

    def test_slow_subscriber_overflow_does_not_affect_other_subscriber(self):
        slow = self.session.subscribe("wide", PRIMARY, queue_items=2)
        fast = self.session.subscribe("wide", PRIMARY, queue_items=8)
        self.session.publish(frame(seq=1))
        fast.get()
        fast.get()
        result = self.session.publish(frame(seq=2))
        self.assertEqual(result[slow.subscriber_id], QueueResult.OVERFLOW_RECOVERY)
        self.assertEqual(result[fast.subscriber_id], QueueResult.ACCEPTED)
        self.assertEqual(slow.get(), None)
        self.assertEqual(fast.get().kind, AccessUnitKind.P)

    def test_driver_is_denied_by_default_and_revoke_purges_pending_delivery(self):
        with self.assertRaises(PermissionError):
            self.session.subscribe("driver", SECONDARY)
        grant = DriverConsent("explicit-consent")
        self.session.grant_driver(grant)
        sub = self.session.subscribe("driver", PRIMARY, consent=grant)
        self.session.publish(frame("driver"))
        self.session.revoke_driver(grant)
        self.assertIsNone(sub.get())
        with self.assertRaises(PermissionError):
            self.session.subscribe("driver", SECONDARY, consent=grant)
        self.assertEqual(self.source.released, [])
        self.now[0] += 3
        self.session.cleanup_idle()
        self.assertEqual(self.source.released, ["driver"])

    def test_driver_revoke_racing_acquire_cannot_leave_subscription(self):
        entered = threading.Event()
        barriers = threading.Barrier(2)

        class BlockingSource(FakeSource):
            def acquire(self, feed_id):
                entered.set()
                barriers.wait(2)
                barriers.wait(2)
                super().acquire(feed_id)

        session = MediaSession(BlockingSource(), self.encoder)
        grant = DriverConsent("race-consent")
        session.grant_driver(grant)
        subscriptions = []
        errors = []

        def subscribe():
            try:
                subscriptions.append(session.subscribe("driver", PRIMARY, consent=grant))
            except Exception as exc:
                errors.append(exc)

        sub_thread = threading.Thread(
            target=subscribe
        )
        sub_thread.start()
        self.assertTrue(entered.wait(1))

        def revoke():
            barriers.wait(2)
            session.revoke_driver(grant)
            barriers.wait(2)

        revoke_thread = threading.Thread(target=revoke)
        revoke_thread.start()
        sub_thread.join(2)
        revoke_thread.join(2)
        self.assertFalse(sub_thread.is_alive())
        self.assertFalse(revoke_thread.is_alive())
        self.assertEqual(len(subscriptions), 0)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], PermissionError)
        self.assertEqual(session.demand_count("driver", PRIMARY), 0)
        self.assertEqual(session.source.released, ["driver"])

    def test_encoder_mismatched_feed_and_profile_are_rejected(self):
        class WrongEncoder(FakeEncoder):
            def encode(self, source_frame, profile):
                return (unit(AccessUnitKind.IDR, source_frame.sequence, feed="driver",
                             profile=SECONDARY),)

        session = MediaSession(self.source, WrongEncoder())
        sub = session.subscribe("wide", PRIMARY)
        with self.assertRaises(ValueError):
            session.publish(frame("wide"))
        self.assertIsNone(sub.get())

    def test_queue_validation_failure_leaves_no_demand_or_source(self):
        with self.assertRaises(ValueError):
            self.session.subscribe("wide", PRIMARY, queue_items=1)
        self.assertEqual(self.session.demand_count("wide", PRIMARY), 0)
        self.assertEqual(self.source.acquired, [])

    def test_source_and_encoder_teardown_errors_leave_demand_released(self):
        class FailingSource(FakeSource):
            def __init__(self):
                super().__init__()
                self.release_calls = []

            def release(self, feed_id):
                self.release_calls.append(feed_id)
                raise OSError("source close")

        class FailingEncoder(FakeEncoder):
            def release(self, feed_id, profile):
                raise OSError("encoder close")

        source = FailingSource()
        session = MediaSession(source, FailingEncoder(), clock=lambda: self.now[0])
        sub = session.subscribe("wide", PRIMARY)
        sub.close()
        self.now[0] += 1
        with self.assertRaisesRegex(RuntimeError, "teardown"):
            session.cleanup_idle()
        self.assertEqual(session.demand_count("wide", PRIMARY), 0)
        with self.assertRaisesRegex(RuntimeError, "unresolved"):
            session.subscribe("wide", PRIMARY)
        self.assertEqual(session.source.acquired, ["wide"])
        self.assertEqual(source.release_calls, [])

    def test_different_feed_acquisition_is_not_blocked_by_slow_feed(self):
        entered, proceed = threading.Event(), threading.Event()

        class OneSlowFeed(FakeSource):
            def acquire(self, feed_id):
                if feed_id == "ui":
                    entered.set()
                    proceed.wait(2)
                super().acquire(feed_id)

        session = MediaSession(OneSlowFeed(), self.encoder)
        ui_errors = []

        def acquire_ui():
            try:
                session.subscribe("ui", PRIMARY)
            except Exception as exc:
                ui_errors.append(exc)

        ui_thread = threading.Thread(target=acquire_ui)
        ui_thread.start()
        self.assertTrue(entered.wait(1))
        wide = session.subscribe("wide", PRIMARY)
        self.assertEqual(session.demand_count("wide", PRIMARY), 1)
        proceed.set()
        ui_thread.join(2)
        self.assertFalse(ui_thread.is_alive())
        self.assertEqual(ui_errors, [])
        wide.close()

    def test_reacquire_waits_for_idle_teardown_of_same_feed(self):
        entered, proceed = threading.Event(), threading.Event()

        class SlowReleaseSource(FakeSource):
            def release(self, feed_id):
                entered.set()
                proceed.wait(2)
                super().release(feed_id)

        source = SlowReleaseSource()
        session = MediaSession(source, self.encoder, idle_seconds=0.1,
                               clock=lambda: self.now[0])
        old = session.subscribe("wide", PRIMARY)
        old.close()
        self.now[0] += 1
        cleanup_thread = threading.Thread(target=session.cleanup_idle)
        cleanup_thread.start()
        self.assertTrue(entered.wait(1))
        acquired = []
        subscribe_thread = threading.Thread(
            target=lambda: acquired.append(session.subscribe("wide", PRIMARY))
        )
        subscribe_thread.start()
        self.assertEqual(source.acquired, ["wide"])
        proceed.set()
        cleanup_thread.join(2)
        subscribe_thread.join(2)
        self.assertFalse(cleanup_thread.is_alive())
        self.assertFalse(subscribe_thread.is_alive())
        self.assertEqual(source.acquired, ["wide", "wide"])
        self.assertEqual(source.released, ["wide"])
        acquired[0].close()

    def test_subscriber_count_and_aggregate_queue_memory_are_bounded(self):
        session = MediaSession(self.source, self.encoder, queue_items=4,
                               queue_bytes=10, max_subscribers=2,
                               max_total_queue_bytes=20)
        first = session.subscribe("wide", PRIMARY)
        second = session.subscribe("narrow", SECONDARY)
        with self.assertRaisesRegex(RuntimeError, "subscriber limit"):
            session.subscribe("ui", PRIMARY)
        first.close()
        replacement = session.subscribe("ui", PRIMARY)
        second.close()
        replacement.close()

    def test_failed_encoder_acquire_attempt_is_released_and_source_rolled_back(self):
        class PartialEncoder(FakeEncoder):
            def __init__(self):
                super().__init__()
                self.release_calls = []

            def acquire(self, feed_id, profile):
                raise OSError("partial encoder init")

            def release(self, feed_id, profile):
                self.release_calls.append((feed_id, profile))

        encoder = PartialEncoder()
        source = FakeSource()
        session = MediaSession(source, encoder)
        with self.assertRaisesRegex(OSError, "partial encoder init"):
            session.subscribe("wide", PRIMARY)
        self.assertEqual(encoder.release_calls, [("wide", PRIMARY)])
        self.assertEqual(source.acquired, ["wide"])
        self.assertEqual(source.released, ["wide"])
        self.assertEqual(session.demand_count("wide", PRIMARY), 0)

    def test_failed_encoder_rollback_keeps_source_alive_and_faults_feed(self):
        class PartialEncoder(FakeEncoder):
            def acquire(self, feed_id, profile):
                raise OSError("partial encoder init")

            def release(self, feed_id, profile):
                raise OSError("encoder rollback failed")

        source = FakeSource()
        session = MediaSession(source, PartialEncoder())
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            session.subscribe("wide", PRIMARY)
        self.assertEqual(source.acquired, ["wide"])
        self.assertEqual(source.released, [])
        with self.assertRaisesRegex(RuntimeError, "unresolved"):
            session.subscribe("wide", SECONDARY)

    def test_empty_encoder_output_invalidates_subscriber_decode_state(self):
        class EmptyEncoder(FakeEncoder):
            def encode(self, source_frame, profile):
                if source_frame.sequence == 2:
                    return ()
                return super().encode(source_frame, profile)

        session = MediaSession(self.source, EmptyEncoder())
        sub = session.subscribe("wide", PRIMARY)
        session.publish(frame(seq=1))
        while sub.get() is not None:
            pass
        self.assertEqual(session.publish(frame(seq=2))[sub.subscriber_id],
                         QueueResult.DROPPED_UNTIL_IDR)
        self.assertEqual(session.publish(frame(seq=3))[sub.subscriber_id],
                         QueueResult.DROPPED_UNTIL_IDR)
        self.assertIsNone(sub.get())

    def test_source_acquire_failure_does_not_leave_demand(self):
        class FailedSource(FakeSource):
            def acquire(self, feed_id):
                raise OSError("unavailable")

        session = MediaSession(FailedSource(), self.encoder, clock=lambda: self.now[0])
        with self.assertRaises(OSError):
            session.subscribe("ui", PRIMARY)
        self.assertEqual(session.demand_count("ui", PRIMARY), 0)


if __name__ == "__main__":
    unittest.main()
