import threading
import time
import unittest
from unittest.mock import patch

from comma.media_contract import PRIMARY, SECONDARY
from comma.media_ipc_v3 import EncodedEnvelope
from zoompilot.feed_dispatcher import CMIPPublisher, PROFILE_PRIORITY, PUBLIC_FEEDS


def record(feed, profile=PRIMARY, kind="idr", sequence=1):
    return EncodedEnvelope(
        feed_id=feed,
        profile=profile,
        kind=kind,
        clock_domain="monotonic_ns",
        epoch=feed + "-epoch-1",
        sequence=sequence,
        captured_at_ns=time.monotonic_ns(),
        config=b"\x00\x00\x00\x01\x67\x42\xe0\x1f\x00\x00\x00\x01\x68\xce",
        payload=(b"\x00\x00\x00\x01\x65\x01" if kind == "idr"
                 else b"\x00\x00\x00\x01\x41\x02"),
    ).encode()


class FakeSocket:
    def __init__(self, *, block=False):
        self.block = block
        self.entered = threading.Event()
        self.release = threading.Event()
        self.sent = []
        self.closed = False

    def settimeout(self, _timeout):
        pass

    def sendall(self, data):
        envelope = EncodedEnvelope.decode(data)
        if self.block and not self.sent:
            self.entered.set()
            self.release.wait(2.0)
        if self.closed:
            raise OSError("synthetic lane closed")
        self.sent.append(envelope)

    def shutdown(self, _how):
        self.release.set()

    def close(self):
        self.closed = True
        self.release.set()


class CMIPStreamLaneTests(unittest.TestCase):
    def wait_for(self, predicate, message):
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.005)
        self.fail(message)

    def test_blocked_lane_does_not_block_sibling_feed_profile_sockets(self):
        probe = FakeSocket()
        ui = FakeSocket(block=True)
        wide = FakeSocket()
        narrow = FakeSocket()
        lanes = {
            ("ui", PRIMARY.name): ui,
            ("wide", PRIMARY.name): wide,
            ("narrow", SECONDARY.name): narrow,
        }

        def create_connection(_address, timeout):
            self.assertGreater(timeout, 0)
            name = threading.current_thread().name
            if not name.startswith("cmip-"):
                return probe
            _, feed, profile = name.split("-", 2)
            return lanes[(feed, profile)]

        publisher = CMIPPublisher(("127.0.0.1", 8768), timeout_seconds=0.1)
        with patch("zoompilot.feed_dispatcher.socket.create_connection", side_effect=create_connection):
            self.assertTrue(publisher.connect())
            self.assertTrue(probe.closed, "startup probe must not hold a producer lane")
            self.assertTrue(publisher.publish(record("ui")))
            self.assertTrue(ui.entered.wait(1.0), "UI writer did not reach its simulated stall")
            self.assertTrue(publisher.publish(record("ui", kind="p", sequence=2)))
            self.assertTrue(publisher.publish(record("ui", kind="p", sequence=3)))
            self.assertEqual(publisher.take_keyframe_requests(), {("ui", PRIMARY)})

            self.assertTrue(publisher.publish(record("wide", PRIMARY, sequence=1)))
            self.assertTrue(publisher.publish(record("narrow", SECONDARY, sequence=1)))
            self.wait_for(lambda: bool(wide.sent) and bool(narrow.sent),
                          "a blocked UI write prevented eligible road lanes from sending")
            self.assertEqual((wide.sent[0].feed_id, wide.sent[0].kind), ("wide", "idr"))
            self.assertEqual((narrow.sent[0].feed_id, narrow.sent[0].profile, narrow.sent[0].kind),
                             ("narrow", SECONDARY, "idr"))

            ui.release.set()
            self.wait_for(lambda: len(ui.sent) == 1, "UI IDR did not finish after unblocking")
            self.assertEqual([frame.kind for frame in ui.sent], ["idr"],
                             "P frames after a skipped dependency escaped the UI lane")
            self.assertTrue(publisher.publish(record("ui", kind="p", sequence=4)))
            self.assertTrue(publisher.publish(record("ui", kind="idr", sequence=5)))
            self.wait_for(lambda: len(ui.sent) == 2
                          and publisher._streams[("ui", PRIMARY)].decoder_ready,
                          "UI lane did not recover at the next IDR")
            self.assertEqual([frame.kind for frame in ui.sent], ["idr", "idr"])
            self.assertLessEqual(len(publisher._streams), CMIPPublisher.MAX_STREAMS)
            self.assertEqual(len([s.writer for s in publisher._streams.values() if s.writer]), 3)
        publisher.close()
        self.assertTrue(all(stream.writer is None or not stream.writer.is_alive()
                            for stream in publisher._streams.values()),
                        "bounded lane workers remained after close")

    def test_stream_worker_and_socket_count_are_fixed_by_public_feed_profiles(self):
        probe = FakeSocket()
        publisher = CMIPPublisher(("127.0.0.1", 8768))
        self.assertEqual(CMIPPublisher.MAX_STREAMS, 6)
        lanes = {
            (feed, profile.name): FakeSocket()
            for feed in PUBLIC_FEEDS for profile in PROFILE_PRIORITY
        }

        def create_connection(_address, timeout):
            self.assertGreater(timeout, 0)
            name = threading.current_thread().name
            if not name.startswith("cmip-"):
                return probe
            _, feed, profile = name.split("-", 2)
            return lanes[(feed, profile)]

        with patch("zoompilot.feed_dispatcher.socket.create_connection", side_effect=create_connection):
            self.assertTrue(publisher.connect())
            for feed in PUBLIC_FEEDS:
                for profile in PROFILE_PRIORITY:
                    self.assertTrue(publisher.publish(record(feed, profile)))
            self.wait_for(lambda: all(len(sock.sent) == 1 for sock in lanes.values()),
                          "one of the six fixed public lanes did not send")
            self.assertEqual(len(publisher._streams), 6)
            self.assertEqual(sum(stream.writer is not None for stream in publisher._streams.values()), 6)
            self.assertEqual(sum(not sock.closed for sock in lanes.values()), 6)
            with self.assertRaisesRegex(ValueError, "Driver"):
                publisher.publish(record("driver"))
            self.assertEqual(len(publisher._streams), 6)
            publisher.close()
        self.assertTrue(all(stream.writer is None or not stream.writer.is_alive()
                            for stream in publisher._streams.values()),
                        "one of the six bounded lane workers remained after close")


if __name__ == "__main__":
    unittest.main()
