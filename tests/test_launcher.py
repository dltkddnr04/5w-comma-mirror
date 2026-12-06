import json
import struct
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = ROOT / "launcher/comma-mirror"
PACKAGE = "io.github.dltkddnr04.commamirror"


class LauncherModTest(unittest.TestCase):
    def setUp(self):
        self.mod = json.loads((MOD_DIR / "mod.json").read_text(encoding="utf-8"))

    def test_manifest_is_a_launcher_only_mod_with_strict_schema(self):
        self.assertEqual(self.mod["id"], "comma-mirror")
        self.assertEqual(self.mod["version"], "0.1.2")
        self.assertEqual(self.mod["hmgapi"], ">=1.1.0")
        self.assertEqual(self.mod["system"], {
            "product": ["NEEV.KOR."],
            "firmware": ["260902"],
        })
        self.assertEqual(set(self.mod), {
            "id", "name", "version", "hmgapi", "description", "system", "provides",
        })
        self.assertEqual(set(self.mod["provides"]), {"launcher"})
        self.assertEqual(self.mod["provides"]["launcher"], [{
            "id": "comma-mirror",
            "package": PACKAGE,
            "class": "com.nemesis.viewer.MainActivity",
            "icon": "icon.png",
            "icon_night": "icon_night.png",
        }])

    def test_day_and_night_icons_are_packaged_pngs(self):
        for name in ("icon.png", "icon_night.png"):
            with self.subTest(name=name):
                data = (MOD_DIR / name).read_bytes()
                self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
                self.assertEqual(struct.unpack(">II", data[16:24]), (99, 99))


if __name__ == "__main__":
    unittest.main()
