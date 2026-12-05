"""Run the existing authenticated Surface fixture entirely inside an API 19 guest."""

import argparse
import ipaddress
from contextlib import ExitStack
import os
from pathlib import Path
import re
import secrets
import shlex
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

from lan_fixture import PACKAGE, RESULT, ROOT, command, network, prepare, record, terminate

SOURCE = Path(__file__).resolve().parent
HOST = "192.168.240.1"
GUEST = "192.168.240.2"
STATUS = "COMMA_GUEST_COMMAND_STATUS="


def static_i386(path):
    with path.open("rb") as source:
        header = source.read(52)
        if header[:7] != b"\x7fELF\x01\x01\x01" or len(header) != 52:
            raise ValueError("Expected a little-endian ELF32 guest executable")
        kind, machine = struct.unpack_from("<HH", header, 16)
        offset = struct.unpack_from("<I", header, 28)[0]
        size, count = struct.unpack_from("<HH", header, 42)
        if kind != 2 or machine != 3 or size != 32 or not 1 <= count <= 128:
            raise ValueError("Expected a Linux i386 executable")
        source.seek(offset)
        for _ in range(count):
            entry = source.read(size)
            if len(entry) != size or struct.unpack_from("<I", entry)[0] in (2, 3):
                raise ValueError("Dynamic linking or ELF interpreter is not allowed")


def build(stage):
    env = dict(os.environ, GOOS="linux", GOARCH="386", GO386="sse2", CGO_ENABLED="0")
    for name, source in (("mirror-integration", "./cmd/mirror-integration"),
                         ("guest-publisher", str(SOURCE / "guest_publisher.go")),
                         ("mici-fixture", str(SOURCE / "mici_fixture.go"))):
        path = stage / name
        subprocess.run(["go", "build", "-trimpath", "-mod=readonly", "-o", str(path), source],
                       cwd=ROOT / "webrtc", env=env, check=True)
        static_i386(path)
        print(f"GUEST_ELF_PASS {name} linux/386 static", flush=True)
    (stage / "fixture.cmip").write_bytes(record(1))


class Emulator:
    def __init__(self, serial):
        if not re.fullmatch(r"emulator-[0-9]+", serial):
            raise ValueError("Only an explicit emulator serial is accepted")
        self.adb = ["adb", "-s", serial]
        if (self.shell("getprop ro.kernel.qemu") != "1" or
                self.shell("getprop ro.build.version.sdk") != "19" or
                self.shell("getprop ro.product.cpu.abi") != "x86" or
                self.shell("getprop sys.boot_completed") != "1"):
            raise ValueError("Expected a booted Android API 19 x86 emulator")
        if not re.match(r"^uid=0(?:\(|\s|$)", self.shell("id")):
            raise ValueError("Disposable emulator must already have root ADB for the isolated dummy link")
        kernel = self.shell("cat /proc/sys/kernel/osrelease")
        version = re.match(r"^(\d+)\.(\d+)", kernel)
        if not version or tuple(map(int, version.groups())) < (3, 2):
            raise ValueError(f"Linux/386 Go requires guest kernel 3.2 or later, observed {kernel}")
        print(f"Guest kernel {kernel}", flush=True)

    def shell(self, script, *, check=True, timeout=10):
        # Android 4.4 shell protocol does not reliably return the remote status.
        remote = f'({script}); result=$?; echo; echo "{STATUS}$result"'
        output = command(self.adb + ["shell", remote], timeout=timeout)
        text = output.decode("utf-8", "replace").replace("\r", "")
        body, marker, status = text.rpartition("\n" + STATUS)
        if not marker or not status.strip().isdigit():
            raise ValueError("Guest shell did not return its status sentinel")
        code = int(status.strip())
        if check and code:
            raise ValueError(f"Guest command failed with status {code}: {body.strip()}")
        return (body.strip(), code) if not check else body.strip()

    def start(self, remote, binary, arguments, log, cleanup):
        executable = f"{remote}/{binary}"
        pid_file = f"{remote}/{binary}.pid"
        script = f"echo $$ > {pid_file}; exec " + shlex.join([executable, *arguments])
        process = subprocess.Popen(self.adb + ["shell", script], stdout=log, stderr=log)
        cleanup.callback(terminate, process)
        cleanup.callback(self.stop, executable, pid_file)
        return process

    def stop(self, executable, pid_file):
        body, _ = self.shell(f"cat {pid_file}", check=False)
        if body.isascii() and body.isdigit() and int(body) > 1:
            identity, _ = self.shell(f"readlink /proc/{body}/exe", check=False)
            if identity == executable:
                self.shell(f"kill {body}", check=False)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    identity, _ = self.shell(f"readlink /proc/{body}/exe", check=False)
                    if identity != executable:
                        return
                    time.sleep(0.1)
                identity, _ = self.shell(f"readlink /proc/{body}/exe", check=False)
                if identity == executable:
                    self.shell(f"kill -9 {body}", check=False)


def make_link(guest, interface, cleanup, legacy=False):
    addresses = guest.shell("ip -4 addr show")
    if any(re.search(rf"\binet\s+{re.escape(addr)}/", addresses) for addr in (HOST, GUEST)):
        raise ValueError("Fixture addresses already present on the guest")
    if legacy:
        # Android 4.4 reference QEMU kernel has no dummy/veth. Use secondary
        # addresses only on its verified synthetic NAT interface, never on a device.
        if interface != "eth0" or not re.search(
                r"\binet\s+10\.0\.2\.15/24(?:\s|$)", guest.shell("ip -4 addr show dev eth0")):
            raise ValueError("Expected disposable QEMU NAT eth0 at 10.0.2.15/24")
    else:
        if guest.shell(f"ip link show dev {interface}", check=False)[1] == 0:
            raise ValueError("Fixture interface already exists")
        output, status = guest.shell(f"ip link add name {interface} type dummy", check=False)
        if status:
            output, status = guest.shell(
                f"ip link add name {interface} type veth peer name {interface}p", check=False)
            if status:
                raise ValueError(f"Guest kernel or Android ip tool cannot create dummy/veth: {output}")
        cleanup.callback(guest.shell, f"ip link del dev {interface}", check=False)
        guest.shell(f"ip link set dev {interface} up")
    for addr in (HOST, GUEST):
        guest.shell(f"ip addr add {addr}/30 dev {interface}")
        if legacy:
            cleanup.callback(guest.shell, f"ip addr del {addr}/30 dev {interface}", check=False)
    # The two peer sockets share a kernel. Make the exact TLS source IP match
    # the libdatachannel host candidate without editing the Pion ICE filter.
    guest.shell(f"ip route replace local {HOST}/32 dev {interface} src {GUEST} table local")
    route = guest.shell(f"ip route get {HOST}")
    if not re.search(rf"^local\s+{re.escape(HOST)}(?:\s|$)", route) or not re.search(
            rf"\bsrc\s+{re.escape(GUEST)}(?:\s|$)", route):
        raise ValueError("Guest local route did not select the exact viewer source address")


QEMU_PRODUCT_SENDER = "10.0.2.250"
QEMU_PRODUCT_VIEWER = "10.0.2.15"
QEMU_PRODUCT_SCOPE = ipaddress.IPv4Network("10.0.2.0/24")


def make_qemu_product_link(guest, cleanup):
    # API19 Java only identifies the primary IPv4 on this QEMU interface.
    # Keep QEMU networking and ADB intact; only the sender is a new alias.
    eth0 = guest.shell("ip -4 addr show dev eth0")
    all_addresses = guest.shell("ip -4 addr show")
    if not re.search(r"\binet\s+10\.0\.2\.15/24(?:\s|$)", eth0) or re.search(
            rf"\binet\s+{re.escape(QEMU_PRODUCT_SENDER)}/", all_addresses):
        raise ValueError("Expected disposable QEMU NAT eth0 with unused product sender alias")
    guest.shell(f"ip addr add {QEMU_PRODUCT_SENDER}/24 dev eth0")
    cleanup.callback(guest.shell, f"ip addr del {QEMU_PRODUCT_SENDER}/24 dev eth0", check=False)
    guest.shell(f"ip route replace local {QEMU_PRODUCT_SENDER}/32 dev eth0 src {QEMU_PRODUCT_VIEWER} table local")
    route = guest.shell(f"ip route get {QEMU_PRODUCT_SENDER}")
    if not re.search(rf"^local\s+{re.escape(QEMU_PRODUCT_SENDER)}(?:\s|$)", route) or not re.search(
            rf"\bsrc\s+{re.escape(QEMU_PRODUCT_VIEWER)}(?:\s|$)", route):
        raise ValueError("QEMU product fixture requires its exact primary source")


def wait_marker(process, log, marker, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        output = log.read_text(errors="replace").replace("\r", "")
        if marker in output.splitlines():
            return
        if process.poll() is not None:
            raise ValueError(f"Guest process stopped before {marker}: {output[-1000:]}")
        time.sleep(0.1)
    raise ValueError(f"Guest process timed out before {marker}")


def check_test_package(metadata, package, *, product_ui):
    lines = metadata.splitlines()
    if not metadata.startswith(f"package: name='{package}' ") or "application-debuggable" not in lines:
        raise ValueError("APK does not have the expected debuggable fixture package")
    if product_ui and (re.findall(r"^(?:minSdkVersion|sdkVersion):'(\d+)'$", metadata, re.M) != ["19"]
                       or "native-code: 'x86'" not in lines
                       or any(line.startswith("native-code:") and line != "native-code: 'x86'" for line in lines)):
        raise ValueError("Expected the API 19 x86 product UI smoke APK")


def run(args, stage, *, product_ui=False, three_feeds=False, simultaneous_thumbnails=False):
    if simultaneous_thumbnails and (not product_ui or not three_feeds):
        raise ValueError("Simultaneous thumbnails require the isolated three-feed product UI fixture")
    package = "io.github.dltkddnr04.commamirror.productuismoke" if product_ui else PACKAGE
    runner = ("com.nemesis.viewer.diagnostic.ProductUiInstrumentation" if product_ui else
              "com.nemesis.viewer.diagnostic.LanSurfaceInstrumentation")
    expected = "ANDROID_PRODUCT_UI_PASS" if product_ui else RESULT
    guest = Emulator(args.serial)
    tools = Path(args.sdk) / "build-tools/35.0.0"
    metadata = command([str(tools / "aapt2"), "dump", "badging", args.apk]).decode()
    check_test_package(metadata, package, product_ui=product_ui)
    command([str(tools / "apksigner"), "verify", "--min-sdk-version", "19", args.apk])
    if "package:" in guest.shell(f"pm path {package}", check=False)[0]:
        raise ValueError("Refusing to overwrite an existing diagnostic installation")
    tag = secrets.token_hex(4)
    remote = f"/data/local/tmp/comma-lan-{tag}"
    interface = "eth0" if args.legacy_qemu_eth0 else f"cm{tag}"
    qemu_product = product_ui and args.legacy_qemu_eth0
    host, viewer, scope = ((QEMU_PRODUCT_SENDER, QEMU_PRODUCT_VIEWER, QEMU_PRODUCT_SCOPE)
                           if qemu_product else (HOST, GUEST, network(HOST, GUEST)))
    lan, enrollment = prepare(stage, SimpleNamespace(host=host, guest=viewer, interface=interface),
                              scope, runtime_dir=remote)
    with ExitStack() as cleanup:
        guest.shell(f"umask 077; mkdir {remote}; mkdir -m 700 {remote}/private")
        cleanup.callback(guest.shell, f"rm -rf {remote}", check=False)
        paths = [stage / name for name in
                 ("mirror-integration", "guest-publisher", "fixture.cmip", "comma-fixture.pem", "comma-fixture.key")]
        if three_feeds:
            paths.extend(stage / f"fixture-{feed}.cmip" for feed in ("wide", "narrow"))
            paths.extend(stage / f"fixture-secondary-{feed}.cmip" for feed in ("ui", "wide", "narrow"))
        paths.append(stage / "mici-fixture")
        command(guest.adb + ["push", *map(str, paths), str(lan), remote + "/"], timeout=45)
        guest.shell(f"chmod 700 {remote}/mirror-integration {remote}/guest-publisher {remote}/mici-fixture")
        guest.shell(f"chmod 600 {remote}/lan.json {remote}/comma-fixture.key")
        if guest.shell(f"{remote}/guest-publisher -preflight") != "GO_GUEST_SOCKET_PASS":
            raise ValueError("Go i386 TCP preflight did not report success")
        print("GO_GUEST_SOCKET_PASS", flush=True)
        if qemu_product:
            make_qemu_product_link(guest, cleanup)
        else:
            make_link(guest, interface, cleanup, legacy=args.legacy_qemu_eth0)

        server_path = stage / "sender.log"
        with server_path.open("wb") as log:
            server = guest.start(remote, "mirror-integration", ["--lan-config", f"{remote}/lan.json",
                                      "--mici-socket", f"{remote}/private/mici.sock"], log, cleanup)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and server.poll() is None:
            ready, code = guest.shell(f"{remote}/guest-publisher -https-ready -fixture-dir {remote}"
                                      + (" -qemu-product" if qemu_product else ""), check=False)
            if code == 0 and ready == "GUEST_HTTPS_READY":
                break
            time.sleep(0.15)
        else:
            raise ValueError("Guest HTTPS readiness failed: " + server_path.read_text(errors="replace")[-1000:])
        pin_output = guest.shell(f"{remote}/mici-fixture -issue-test-pairing {remote}/private/mici.sock")
        pin_match = re.fullmatch(r"PRODUCT_UI_PAIR_PIN=([0-9]{4}-[0-9]{4})", pin_output)
        if not pin_match:
            raise ValueError("Isolated Mici pairing fixture did not return one bounded PIN")
        pairing_pin = pin_match.group(1)
        digits = pairing_pin.replace("-", "")
        wrong_digits = ("1" if digits[0] != "1" else "2") + digits[1:]
        enrollment_value = json.loads(enrollment)
        enrollment_value["pairing_pin"] = pairing_pin
        enrollment_value["wrong_pairing_pin"] = wrong_digits[:4] + "-" + wrong_digits[4:]
        enrolled = stage / "enrollment.json"
        fd = os.open(enrolled, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as output:
            json.dump(enrollment_value, output, separators=(",", ":"))
        command(guest.adb + ["push", str(enrolled), remote + "/"], timeout=20)
        guest.shell(f"chmod 600 {remote}/enrollment.json")
        installed = command(guest.adb + ["install", args.apk], timeout=60).decode()
        if "Success" not in installed.splitlines():
            raise ValueError("Diagnostic installation failed")
        cleanup.callback(subprocess.run, guest.adb + ["uninstall", package],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        guest.shell(f"run-as {package} sh -c 'umask 077; mkdir -p files; cat > files/lan-fixture.json'"
                    f" < {remote}/enrollment.json")
        guest.shell(f"run-as {package} sh -c 'test -s files/lan-fixture.json'")
        guest.shell(f"rm {remote}/enrollment.json")
        publisher_path = stage / "publisher.log"
        with publisher_path.open("wb") as log:
            publisher = guest.start(remote, "guest-publisher", ["-fixture-dir", remote]
                                    + (["-three-public-feeds"] if three_feeds else []), log, cleanup)
        wait_marker(publisher, publisher_path, "GUEST_PUBLISHER_READY", 8)
        with (stage / "instrumentation.log").open("w+b") as log:
            command_line = guest.adb + ["shell", "am", "instrument", "-r", "-w"]
            if simultaneous_thumbnails:
                command_line += ["-e", "simultaneous", "true"]
            command_line += [package + "/" + runner]
            instrumentation = subprocess.Popen(command_line, stdout=log, stderr=log)
            cleanup.callback(terminate, instrumentation)
            deadline = time.monotonic() + (190 if simultaneous_thumbnails else (110 if product_ui else 85))
            signaled = set()
            controls = ("pause", "resume", "pause-ui", "resume-ui", "pause-wide", "resume-wide",
                        "pause-narrow", "resume-narrow", "background", "foreground")
            while instrumentation.poll() is None:
                if time.monotonic() >= deadline or publisher.poll() is not None or server.poll() is not None:
                    raise ValueError("Guest LAN test timed out or lost a fixture process")
                for control in controls:
                    if control not in signaled and guest.shell(
                            f"run-as {package} sh -c 'test -f files/lan-{control}'", check=False)[1] == 0:
                        if control == "background":
                            guest.shell("input keyevent KEYCODE_HOME")
                        elif control == "foreground":
                            launched = guest.shell("am start --activity-clear-top --activity-single-top "
                                                   "-n io.github.dltkddnr04.commamirror.productuismoke/com.nemesis.viewer.MainActivity")
                            if "Starting: Intent" not in launched:
                                raise ValueError("Could not foreground the existing product UI smoke Activity")
                        else:
                            guest.shell(f"touch {remote}/{control}")
                        signaled.add(control)
                time.sleep(0.15)
            log.seek(0)
            output = log.read().decode("utf-8", "replace").replace("\r", "")
        print(output, end="")
        markers = {"INSTRUMENTATION_CODE: -1"}
        if product_ui and not simultaneous_thumbnails:
            markers.add("ANDROID_PRODUCT_UI_PASS")
        if three_feeds:
            markers.add("ANDROID_PRODUCT_UI_THREE_FEEDS_PASS")
        if simultaneous_thumbnails:
            markers.add("ANDROID_PRODUCT_UI_SIMULTANEOUS_THREE_SURFACES_PASS")
        elif not product_ui:
            markers.add(expected)
        if instrumentation.returncode or not markers.issubset(output.splitlines()):
            raise ValueError("Guest Android instrumentation did not pass")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="cross-build and inspect both guest binaries")
    parser.add_argument("--legacy-qemu-eth0", action="store_true", help="API19 reference QEMU only, where dummy and veth are missing")
    parser.add_argument("--serial")
    parser.add_argument("--apk")
    parser.add_argument("--sdk")
    args = parser.parse_args()
    if not args.dry_run and not all((args.serial, args.apk, args.sdk)):
        parser.error("Pass --serial, --apk and --sdk, or opt into --dry-run")
    if not args.dry_run and not re.fullmatch(r"emulator-[0-9]+", args.serial):
        parser.error("Only an explicit emulator serial is accepted")
    try:
        with tempfile.TemporaryDirectory(prefix="comma-guest-lan-") as directory:
            stage = Path(directory)
            build(stage)
            if args.dry_run:
                prepare(stage, SimpleNamespace(host=HOST, guest=GUEST, interface="cmfixture"),
                        network(HOST, GUEST), runtime_dir="/data/local/tmp/comma-guest-fixture")
                print("GUEST_LAN_DRY_RUN_PASS")
            else:
                run(args, stage)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Guest LAN fixture failed: {error}")


if __name__ == "__main__":
    main()
