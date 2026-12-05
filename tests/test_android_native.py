import io
import struct
import unittest
import zipfile

from scripts.android_native import native_api, unique_read


def android_elf(machine=40, api=19):
    elf = bytearray(112)
    elf[:7] = b"\x7fELF\x01\x01\x01"
    struct.pack_into("<HH", elf, 16, 3, machine)
    struct.pack_into("<I", elf, 32, 52)
    struct.pack_into("<HH", elf, 46, 40, 1)
    struct.pack_into("<I", elf, 56, 7)
    elf.extend(bytes(4))
    struct.pack_into("<II", elf, 68, 92, 24)
    struct.pack_into("<III", elf, 92, 8, 4, 1)
    elf[104:112] = b"Android\0"
    struct.pack_into("<I", elf, 112, api)
    return bytes(elf)


class AndroidNativeTests(unittest.TestCase):
    def test_native_note_matches_abi_and_api(self):
        self.assertEqual(native_api(android_elf(), "armeabi-v7a"), 19)
        self.assertEqual(native_api(android_elf(3, 16), "x86"), 16)

    def test_wrong_arch_api_and_truncation_are_rejected(self):
        for image, abi in ((android_elf(), "x86"),
                           (android_elf(api=21), "armeabi-v7a"),
                           (android_elf()[:-1], "armeabi-v7a")):
            with self.subTest(abi=abi), self.assertRaises(ValueError):
                native_api(image, abi)

    def test_fixed_archive_entry_is_unique_and_bounded(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("lib/armeabi-v7a/libcomma_receiver.so", android_elf())
        with zipfile.ZipFile(io.BytesIO(data.getvalue())) as archive:
            self.assertEqual(unique_read(archive, "lib/armeabi-v7a/libcomma_receiver.so", 1024),
                             android_elf())
            with self.assertRaisesRegex(ValueError, "missing, duplicate"):
                unique_read(archive, "missing", 1024)
            with self.assertRaisesRegex(ValueError, "oversized"):
                unique_read(archive, "lib/armeabi-v7a/libcomma_receiver.so", 32)

        duplicate = io.BytesIO()
        with zipfile.ZipFile(duplicate, "w") as archive:
            archive.writestr("entry", b"one")
            archive.writestr("entry", b"two")
        with zipfile.ZipFile(io.BytesIO(duplicate.getvalue())) as archive:
            with self.assertRaisesRegex(ValueError, "duplicate"):
                unique_read(archive, "entry", 32)


if __name__ == "__main__":
    unittest.main()
