import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
ENROLL = ROOT / "scripts/enroll_lan_browser_ca.sh"


class BrowserNssEnrollmentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.home = self.root / "isolation-home"
        self.home.mkdir(mode=0o700)
        self.bin = self.root / "bin"
        self.bin.mkdir(mode=0o700)
        self.certificate = self.root / "root.pem"
        self.certificate.write_text(
            "-----BEGIN CERTIFICATE-----\nsynthetic test bytes\n-----END CERTIFICATE-----\n",
            encoding="ascii",
        )
        self.log = self.root / "certutil.jsonl"
        self._write_executable("setpriv", self.setpriv_script())
        self._write_executable("certutil", self.certutil_script())

    def tearDown(self):
        self.temporary.cleanup()

    def _write_executable(self, name, text):
        path = self.bin / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o700)
        return path

    @staticmethod
    def setpriv_script():
        return """#!/usr/bin/env bash
set -euo pipefail
while [[ $# -gt 0 && "$1" == --* ]]; do shift; done
exec "$@"
"""

    @staticmethod
    def certutil_script():
        return """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
import time

args = sys.argv[1:]
operation = args[0]
database = Path(args[args.index('-d') + 1][4:])
record = {'operation': operation, 'args': args, 'home': os.environ.get('HOME'),
          'config': os.environ.get('XDG_CONFIG_HOME'), 'data': os.environ.get('XDG_DATA_HOME'),
          'stdin': os.read(0, 1).decode('utf-8', 'replace')}
with open(os.environ['NSS_TEST_LOG'], 'a', encoding='utf-8') as output:
    output.write(json.dumps(record) + '\\n')
if os.environ.get('NSS_TEST_HANG') == operation:
    time.sleep(20)
if os.environ.get('NSS_TEST_FAIL') == operation:
    sys.exit(7)
if operation == '-N':
    database.mkdir(parents=True, exist_ok=True)
    for name in ('cert9.db', 'key4.db', 'pkcs11.txt'):
        (database / name).write_text('fixture', encoding='ascii')
elif operation == '-A':
    if '-a' not in args or '-f' not in args or args[args.index('-t') + 1] != 'C,,':
        sys.exit(8)
    certificate = Path(args[args.index('-i') + 1]).read_text(encoding='ascii')
    if not certificate.startswith('-----BEGIN CERTIFICATE-----'):
        sys.exit(9)
    (database / 'ca-imported').write_text('fixture', encoding='ascii')
elif operation == '-L':
    if not (database / 'cert9.db').is_file() and not (database / 'cert8.db').is_file():
        sys.exit(10)
    if '-n' in args and not (database / 'ca-imported').is_file():
        sys.exit(11)
else:
    sys.exit(12)
"""

    def environment(self, **extra):
        return {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "NSS_TEST_LOG": str(self.log),
            **extra,
        }

    def enroll(self, **extra):
        return subprocess.run(
            ["bash", str(ENROLL), str(self.home), str(self.root), str(self.certificate),
             str(os.getuid()), str(os.getgid())],
            capture_output=True,
            text=True,
            env=self.environment(**extra),
            check=False,
            timeout=6,
        )

    def records(self):
        import json
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_empty_profile_imports_pem_noninteractively_with_private_modes(self):
        result = self.enroll()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("LAN_BROWSER_NSS_CA_READY", result.stdout)
        records = self.records()
        self.assertEqual([record["operation"] for record in records], ["-N", "-A", "-L", "-N", "-A", "-L"])
        for record in records:
            self.assertEqual(record["stdin"], "")
            physical_home = self.home.resolve()
            self.assertEqual(record["home"], str(physical_home))
            self.assertEqual(record["config"], str(physical_home / ".config"))
            self.assertEqual(record["data"], str(physical_home / ".local/share"))
        imports = [record["args"] for record in records if record["operation"] == "-A"]
        self.assertEqual(len(imports), 2)
        self.assertTrue(all("-a" in args and "-f" in args for args in imports))
        for directory in (self.home / ".pki/nssdb", self.home / ".local/share/pki/nssdb"):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            for filename in ("cert9.db", "key4.db", "pkcs11.txt"):
                self.assertEqual(stat.S_IMODE((directory / filename).stat().st_mode), 0o600)

    def test_chrome_precreated_sql_database_is_reused_without_reinitialization(self):
        database = self.home / ".pki/nssdb"
        database.mkdir(parents=True, mode=0o700)
        (database / "cert9.db").write_text("existing", encoding="ascii")
        result = self.enroll()
        self.assertEqual(result.returncode, 0, result.stderr)
        first_database = [
            record["operation"] for record in self.records()
            if record["args"][record["args"].index("-d") + 1] == f"sql:{database.resolve()}"
        ]
        self.assertEqual(first_database, ["-L", "-A", "-L"])

    def test_certutil_errors_are_sanitized_and_fail_closed(self):
        result = self.enroll(NSS_TEST_FAIL="-A")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("LAN_BROWSER_NSS_FAILURE certificate_import exit_7", result.stderr)
        self.assertNotIn(str(self.home), result.stderr)
        self.assertNotIn("synthetic test bytes", result.stderr)

    def test_blocked_certutil_is_terminated_by_the_per_command_deadline(self):
        started = time.monotonic()
        result = self.enroll(NSS_TEST_HANG="-A", NSS_COMMAND_TIMEOUT_SECONDS="1")
        elapsed = time.monotonic() - started
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("LAN_BROWSER_NSS_FAILURE certificate_import timeout", result.stderr)
        self.assertLess(elapsed, 4)

    def test_home_and_certificate_must_remain_in_the_disposable_stage(self):
        external_home = self.root.parent / f"{self.root.name}-outside"
        external_home.mkdir(mode=0o700)
        try:
            result = subprocess.run(
                ["bash", str(ENROLL), str(external_home), str(self.root), str(self.certificate),
                 str(os.getuid()), str(os.getgid())],
                capture_output=True,
                text=True,
                env=self.environment(),
                check=False,
                timeout=3,
            )
        finally:
            external_home.rmdir()
        self.assertEqual(result.returncode, 2)
        self.assertIn("LAN_BROWSER_NSS_FAILURE preflight isolated_home", result.stderr)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
