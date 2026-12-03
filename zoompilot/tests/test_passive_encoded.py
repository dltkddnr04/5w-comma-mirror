import unittest
from types import SimpleNamespace

from comma.media_contract import ClockDomain, PRIMARY
from comma.media_ipc_v3 import EncodedEnvelope
from zoompilot.passive_encoded import UnsupportedPassiveFeed, encode_passive_road_sample


class PassiveEncodedTests(unittest.TestCase):
    def test_road_sample_keeps_source_metadata_and_owned_h264(self):
        sample = SimpleNamespace(feed_id="wide", clock_domain=ClockDomain.BOOTTIME_NS,
                                 epoch="epoch-a", timestamp_eof_ns=123456,
                                 sequence=9, keyframe=True,
                                 codec_config=b"spspps", payload=b"idr")
        result = EncodedEnvelope.decode(encode_passive_road_sample(sample))
        self.assertEqual((result.feed_id, result.epoch, result.clock_domain), ("wide", "epoch-a", "boottime_ns"))
        self.assertEqual((result.sequence, result.captured_at_ns, result.kind), (9, 123456, "idr"))

    def test_driver_and_unknown_clock_fail_closed(self):
        sample = SimpleNamespace(feed_id="driver", clock_domain=ClockDomain.BOOTTIME_NS,
                                 epoch="epoch-a", timestamp_eof_ns=1, sequence=1,
                                 keyframe=True, codec_config=b"spspps", payload=b"idr")
        with self.assertRaises(UnsupportedPassiveFeed):
            encode_passive_road_sample(sample, PRIMARY)


if __name__ == "__main__":
    unittest.main()
