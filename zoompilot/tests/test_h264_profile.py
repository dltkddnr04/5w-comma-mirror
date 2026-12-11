import unittest

from zoompilot.h264_profile import (
    LEVEL_31, LEVEL_32, matches_negotiated_profile, matches_profile_level,
    profile_level_for_output,
)


def annexb(*nals):
    return b"".join(b"\x00\x00\x00\x01" + nal for nal in nals)


class NegotiatedH264ProfileTests(unittest.TestCase):
    def test_accepts_exact_constrained_baseline_sps(self):
        self.assertTrue(matches_negotiated_profile(
            annexb(bytes((0x67, 0x42, 0xE0, 0x1F, 0x01)), bytes((0x68, 0xCE)))
        ))

    def test_accepts_x264_constrained_baseline_equivalent_without_rewriting_sps(self):
        config = annexb(bytes((0x67, 0x42, 0xC0, 0x1F, 0x01)), bytes((0x68, 0xCE)))
        self.assertTrue(matches_negotiated_profile(config))
        self.assertEqual(config[5:8], bytes((0x42, 0xC0, 0x1F)))

    def test_rejects_high_profile_and_baseline_with_different_constraints(self):
        self.assertFalse(matches_negotiated_profile(
            annexb(bytes((0x67, 0x64, 0x00, 0x1F)), bytes((0x68, 0xCE)))
        ))
        self.assertFalse(matches_negotiated_profile(
            annexb(bytes((0x67, 0x42, 0xA0, 0x1F)), bytes((0x68, 0xCE)))
        ))
        self.assertFalse(matches_negotiated_profile(
            annexb(bytes((0x67, 0x42, 0xE0, 0x20)), bytes((0x68, 0xCE)))
        ))

    def test_rejects_mixed_sps_levels(self):
        config = annexb(
            bytes((0x67, 0x42, 0xC0, 0x1F)),
            bytes((0x67, 0x42, 0xC0, 0x20)),
            bytes((0x68, 0xCE)),
        )
        self.assertFalse(matches_negotiated_profile(config))

    def test_rejects_malformed_or_oversized_configuration(self):
        self.assertFalse(matches_negotiated_profile(b""))
        self.assertFalse(matches_negotiated_profile(b"not-annex-b"))
        self.assertFalse(matches_negotiated_profile(annexb(bytes((0x67, 0x42, 0xE0)))))
        self.assertFalse(matches_negotiated_profile(b"\x00\x00\x00\x01\x67\x42\xe0\x1f" + b"x" * 65536))

    def test_selects_level_32_only_for_the_bench_measured_full_road_mode(self):
        self.assertEqual(profile_level_for_output(536, 240, 20), LEVEL_31)
        self.assertEqual(profile_level_for_output(448, 254, 5), LEVEL_31)
        self.assertEqual(profile_level_for_output(1344, 760, 20), LEVEL_32)
        for mode in ((1344, 760, 19), (1920, 720, 20), (1345, 760, 20)):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                profile_level_for_output(*mode)

    def test_level_32_configuration_is_exact_and_does_not_change_level_31_default(self):
        config31 = annexb(bytes((0x67, 0x42, 0xC0, 0x1F, 0x01)), bytes((0x68, 0xCE)))
        config32 = annexb(bytes((0x67, 0x42, 0xC0, 0x20, 0x01)), bytes((0x68, 0xCE)))
        self.assertTrue(matches_profile_level(config31, LEVEL_31))
        self.assertTrue(matches_profile_level(config32, LEVEL_32))
        self.assertFalse(matches_profile_level(config32, LEVEL_31))
        self.assertFalse(matches_profile_level(config31, LEVEL_32))
        self.assertFalse(matches_negotiated_profile(config32))


if __name__ == "__main__":
    unittest.main()
