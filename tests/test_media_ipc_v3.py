import unittest

from comma.media_contract import PRIMARY
from comma.media_ipc_v3 import EncodedEnvelope


class EncodedEnvelopeTests(unittest.TestCase):
    def test_round_trip_preserves_source_epoch_clock_and_bytes(self):
        value = EncodedEnvelope("wide", PRIMARY, "idr", "boottime_ns", "boot-42",
                                17, 987654321, b"\x00\x00\x00\x01\x67\x01",
                                b"\x00\x00\x00\x01\x65\x02")
        self.assertEqual(EncodedEnvelope.decode(value.encode()), value)

    def test_rejects_zero_timestamp_unknown_epoch_and_oversize(self):
        base = EncodedEnvelope("wide", PRIMARY, "idr", "boottime_ns", "boot",
                               1, 0, b"spspps", b"idr")
        with self.assertRaises(ValueError):
            base.encode()
        with self.assertRaises(ValueError):
            EncodedEnvelope("wide", PRIMARY, "idr", "boottime_ns", "",
                            1, 1, b"spspps", b"idr").encode()
        with self.assertRaises(ValueError):
            EncodedEnvelope("wide", PRIMARY, "idr", "boottime_ns", "boot",
                            1, 1, b"spspps", b"x" * (1024 * 1024 + 1)).encode()

    def test_rejects_corrupt_version_or_length(self):
        valid = EncodedEnvelope("wide", PRIMARY, "idr", "boottime_ns", "boot",
                                1, 1, b"spspps", b"idr").encode()
        for bad in (valid[:4] + b"\x02" + valid[5:], valid[:-1]):
            with self.assertRaises(ValueError):
                EncodedEnvelope.decode(bad)


if __name__ == "__main__":
    unittest.main()
