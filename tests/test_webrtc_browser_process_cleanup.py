import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
SMOKE = ROOT / "webrtc/lan-browser-smoke.sh"
REAPER = ROOT / "webrtc/lan-browser-processes.sh"


class BrowserProcessCleanupTests(unittest.TestCase):
    def test_background_wrapper_exec_preserves_pid_reported_by_child(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            setpriv = fake_bin / "setpriv"
            setpriv.write_text(
                "#!/usr/bin/env bash\n"
                "while [[ $# -gt 0 && $1 == --* ]]; do shift; done\n"
                "exec \"$@\"\n",
                encoding="utf-8",
            )
            setpriv.chmod(0o700)
            command = r'''source "$1"
as_user_background "$2" "$3" "$4" python3 -c 'import os; print(os.getpid())' > "$5" &
pid=$!
wait "$pid"
printf '%s %s\n' "$pid" "$(cat "$5")"'''
            env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
            result = subprocess.run(
                ["bash", "-c", command, "browser-pid-test", str(REAPER), str(os.getuid()),
                 str(os.getgid()), str(root), str(root / "child.pid")],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
                env=env,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            reported, executed = map(int, result.stdout.split())
            self.assertEqual(reported, executed)

    def test_actual_reaper_kills_descendant_holding_output_pipe(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = root / "hanging.py"
            pids = root / "pids"
            fixture.write_text(
                """import os
import signal
import sys
import time

os.setsid()
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = os.fork()
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1], 'a', encoding='ascii') as output:
    output.write(f'{os.getpid()} {child}\\n')
while True:
    time.sleep(1)
""",
                encoding="utf-8",
            )
            command = r'''source "$1"
python3 "$2" "$3" &
pid=$!
for ((i=0; i<100; i++)); do
  [[ -s "$3" ]] && break
  sleep 0.01
done
[[ -s "$3" ]]
lan_reap_group "$pid"
echo LAN_BROWSER_REAPER_RETURNED'''
            started = time.monotonic()
            result = subprocess.run(
                ["bash", "-c", command, "browser-cleanup-test", str(REAPER), str(fixture), str(pids)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("LAN_BROWSER_REAPER_RETURNED", result.stdout)
            self.assertEqual(len(pids.read_text(encoding="ascii").splitlines()), 2)
            self.assertLess(elapsed, 4)

    def test_smoke_tracks_and_reaps_each_isolated_workload_group(self):
        smoke = SMOKE.read_text(encoding="utf-8")
        process_helpers = REAPER.read_text(encoding="utf-8")
        self.assertIn("setpriv sudo timeout", smoke)
        self.assertIn('cp webrtc/lan-browser-processes.sh "$stage/lan-browser-processes.sh"', smoke)
        self.assertIn('source "$stage/lan-browser-processes.sh"', smoke)
        self.assertIn('for pid in "$browser_test_pid" "$fixture_pid" "$sender_pid" "$browser_ns_pid"', smoke)
        self.assertIn("as_user_background() {", process_helpers)
        self.assertIn('exec setpriv --reuid="$uid" --regid="$gid"', process_helpers)
        sender_command = ('as_user_background "$uid" "$gid" "$user_home" ./sender \\\n'
                          '    --lan-config lan.json --mici-socket "$stage/private/mici.sock" &')
        self.assertIn(sender_command, smoke)
        self.assertIn("lan_session_exec unshare --net sleep 200 &", smoke)
        self.assertIn("as_browser_background untrusted", smoke)
        self.assertIn("as_browser_background trusted", smoke)
        self.assertIn("python3 -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])'", process_helpers)


if __name__ == "__main__":
    unittest.main()
