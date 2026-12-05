"""Run the authenticated Surface acceptance test on an isolated Linux LAN."""

import argparse
import base64
from contextlib import ExitStack
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from comma.media_contract import PRIMARY
from comma.media_ipc_v3 import EncodedEnvelope

PACKAGE = "io.github.dltkddnr04.commamirror.receiversurfacesmoke"
RESULT = "ANDROID_LAN_SURFACE_PASS TLS_REJECT PIN_REJECT AUTH_REJECT RENDER STALE RECONNECT"
PORT = 8769
CONFIG = bytes.fromhex("000000016742c00adc47b011000003000100000300280f1227800000000168ce0f2c80")
IDR = bytes.fromhex("00000165888404bc98a00038a327e1fff87a28000afa793aebaebaebaebc")


def command(args, *, data=None, timeout=10):
    return subprocess.run(args, input=data, capture_output=True, check=True,
                          timeout=timeout).stdout


def network(host_text, guest_text):
    host, guest = map(ipaddress.IPv4Address, (host_text, guest_text))
    scope = ipaddress.IPv4Network(f"{host}/30", strict=False)
    allowed = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
    if not any(scope.subnet_of(block) for block in allowed) or {host, guest} != set(scope.hosts()):
        raise ValueError("Use both host addresses of an isolated RFC 1918 /30")
    return scope


def certificate(stage, name, host):
    pem = stage / f"{name}.pem"
    key = stage / f"{name}.key"
    command(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", f"/CN={name}", "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", f"subjectAltName=IP:{host}",
             "-keyout", str(key), "-out", str(pem)])
    command(["openssl", "verify", "-CAfile", str(pem), str(pem)])
    text = command(["openssl", "x509", "-in", str(pem), "-noout", "-text"]).decode("ascii", "strict")
    san = re.search(r"X509v3 Subject Alternative Name:\s*\n\s*([^\n]+)", text)
    if san is None or san.group(1).strip() != f"IP Address:{host}":
        raise ValueError("Synthetic certificate does not carry the expected IP subjectAltName")
    key.chmod(0o600)
    return pem, key, ssl.PEM_cert_to_DER_cert(pem.read_text())


def prepare(stage, args, scope, runtime_dir=None):
    pem, key, enrolled = certificate(stage, "comma-fixture", args.host)
    other_pem, _, unrelated = certificate(stage, "comma-unrelated", args.host)
    wrong_trust = subprocess.run(["openssl", "verify", "-CAfile", str(other_pem),
                                  "-verify_ip", args.host, str(pem)], capture_output=True, timeout=5)
    if wrong_trust.returncode == 0:
        raise ValueError("Unrelated certificate unexpectedly validated")
    bind = f"{args.host}:{PORT}"
    lan = stage / "lan.json"
    runtime = stage if runtime_dir is None else Path(runtime_dir)
    descriptor = os.open(lan, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as output:
        json.dump({"bind": bind, "scope": str(scope), "interface": args.interface,
                   "certificate": str(runtime / pem.name), "private_key": str(runtime / key.name),
                   "browser_viewer": False}, output)
    if enrolled == unrelated:
        raise ValueError("Invalid synthetic credentials")
    return lan, json.dumps({
        "endpoint": f"https://{bind}/v1/offer", "pairing_endpoint": f"https://{bind}/v1/pair",
        "local": args.guest,
        "cert": base64.b64encode(enrolled).decode("ascii"),
        "unrelated_cert": base64.b64encode(unrelated).decode("ascii"),
    }).encode("ascii")

def record(sequence):
    return EncodedEnvelope("ui", PRIMARY, "idr", "monotonic_ns", "synthetic-lan",
                           sequence, time.monotonic_ns(), CONFIG, IDR).encode()


def publish(stage):
    pause = stage / "pause"
    resume = stage / "resume"
    with socket.create_connection(("127.0.0.1", 8768), timeout=4) as publisher:
        sequence = 0
        while True:
            if not pause.exists() or resume.exists():
                sequence += 1
                publisher.sendall(record(sequence))
            time.sleep(0.05)


def terminate(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def run(args, stage, lan, enrolled):
    if sys.platform != "linux":
        raise ValueError("Runtime requires Linux with a dedicated sender namespace and routed API 19 emulator")
    if not args.apk or not args.serial or not re.fullmatch(r"emulator-[0-9]+", args.serial):
        raise ValueError("Supply a test-signed debug fixture APK and an explicit emulator serial")
    prefix = ["sudo", "-n", "ip", "netns", "exec", args.namespace]
    adb_executable = shutil.which("adb")
    if not adb_executable:
        raise ValueError("ADB executable unavailable")
    adb = (prefix if args.adb_in_namespace else []) + [adb_executable, "-s", args.serial]
    def shell(*arguments, data=None):
        return command(adb + ["shell", "-T", *arguments], data=data).strip()
    if (shell("getprop", "ro.kernel.qemu") != b"1" or
            shell("getprop", "ro.build.version.sdk") != b"19" or
            shell("getprop", "sys.boot_completed") != b"1"):
        raise ValueError("Expected a booted API 19 emulator")
    guest_route = shell("ip", "route", "get", args.host).decode("ascii")
    if not re.search(rf"\bsrc {re.escape(args.guest)}(?:\s|$)", guest_route) or " via " in guest_route:
        raise ValueError("Emulator must have a direct route from the fixture address")
    links = json.loads(command(prefix + ["ip", "-j", "addr"]))
    if {link["ifname"] for link in links} != {"lo", args.interface}:
        raise ValueError("Sender namespace must contain only loopback and the isolated fixture interface")
    interface = next(link for link in links if link["ifname"] == args.interface)
    addresses = [(entry["local"], entry["prefixlen"]) for entry in interface["addr_info"]
                 if entry["family"] == "inet"]
    if addresses != [(args.host, 30)] or "UP" not in interface["flags"]:
        raise ValueError("Sender fixture interface lacks the expected active /30")
    for family in ("-4", "-6"):
        routes = json.loads(command(prefix + ["ip", family, "-j", "route", "show", "table", "all"]))
        if any(route.get("dst") == "default" for route in routes):
            raise ValueError("Sender namespace has a default route")
    sdk = args.sdk
    tools = Path(sdk) / "build-tools/35.0.0"
    metadata = command([str(tools / "aapt2"), "dump", "badging", args.apk]).decode()
    if not metadata.startswith(f"package: name='{PACKAGE}' ") or "application-debuggable" not in metadata:
        raise ValueError("APK is not the debuggable LAN Surface fixture")
    command([str(tools / "apksigner"), "verify", "--min-sdk-version", "19", args.apk])
    if b"package:" in shell("pm", "path", PACKAGE):
        raise ValueError("An existing diagnostic installation would be overwritten")
    sender = stage / "mirror-integration"
    subprocess.run(["go", "build", "-trimpath", "-mod=readonly", "-o", str(sender),
                    "./cmd/mirror-integration"], cwd=ROOT / "webrtc", check=True)
    with ExitStack() as cleanup:
        log = cleanup.enter_context((stage / "sender.log").open("wb"))
        server = subprocess.Popen(prefix + [str(sender), "--lan-config", str(lan)], stdout=log, stderr=log)
        cleanup.callback(terminate, server)
        for _ in range(50):
            if server.poll() is not None:
                raise ValueError("Sender stopped before HTTPS readiness")
            probe = subprocess.run(prefix + ["curl", "--silent", "--noproxy", "*", "--max-time", "1",
                                   "--cacert", str(stage / "comma-fixture.pem"),
                                   "--output", "/dev/null", "--write-out", "%{http_code}",
                                   f"https://{args.host}:{PORT}/v1/offer"], capture_output=True)
            if probe.stdout == b"405":
                break
            time.sleep(0.1)
        else:
            raise ValueError("Sender HTTPS readiness timed out")
        publisher = subprocess.Popen(prefix + [sys.executable, str(Path(__file__).resolve()),
                                     "--publish", str(stage)])
        cleanup.callback(terminate, publisher)
        installed = command(adb + ["install", args.apk], timeout=60)
        if b"Success" not in installed.splitlines():
            raise ValueError("Diagnostic installation failed")
        cleanup.callback(subprocess.run, adb + ["uninstall", PACKAGE],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        shell(f"run-as {PACKAGE} sh -c 'umask 077; mkdir -p files; cat > files/lan-fixture.json'",
              data=enrolled)
        if shell(f"run-as {PACKAGE} sh -c 'test -s files/lan-fixture.json && echo OK'") != b"OK":
            raise ValueError("Private fixture provisioning failed")
        result = cleanup.enter_context((stage / "result").open("w+b"))
        instrumentation = subprocess.Popen(adb + ["shell", "am", "instrument", "-r", "-w",
            PACKAGE + "/com.nemesis.viewer.diagnostic.LanSurfaceInstrumentation"], stdout=result, stderr=result)
        cleanup.callback(terminate, instrumentation)
        deadline = time.monotonic() + 85
        while instrumentation.poll() is None:
            if time.monotonic() >= deadline or publisher.poll() is not None or server.poll() is not None:
                raise ValueError("LAN instrumentation exceeded its runtime budget or a fixture stopped")
            for control in ("pause", "resume"):
                flag = stage / control
                if not flag.exists() and shell(
                        f"run-as {PACKAGE} sh -c 'test -f files/lan-{control} && echo OK'") == b"OK":
                    flag.touch()
            time.sleep(0.15)
        result.seek(0)
        output = result.read().decode("utf-8", "replace")
        print(output, end="")
        if instrumentation.returncode or not {RESULT, "INSTRUMENTATION_CODE: -1"}.issubset(output.splitlines()):
            raise ValueError("Android authenticated LAN Surface test failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--host")
    parser.add_argument("--guest")
    parser.add_argument("--namespace")
    parser.add_argument("--interface")
    parser.add_argument("--apk")
    parser.add_argument("--serial")
    parser.add_argument("--sdk")
    parser.add_argument("--adb-in-namespace", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.publish:
        publish(args.publish)
        return
    if not all(value and re.fullmatch(r"[A-Za-z0-9_-]+", value)
               for value in (args.namespace, args.interface)):
        parser.error("Explicit test namespace and interface required")
    if not args.dry_run and not args.sdk:
        parser.error("Pass --sdk for the emulator run")
    try:
        scope = network(args.host, args.guest)
        with tempfile.TemporaryDirectory(prefix="comma-lan-surface-") as directory:
            stage = Path(directory)
            lan, enrolled = prepare(stage, args, scope)
            if args.dry_run:
                frame = EncodedEnvelope.decode(record(1))
                if frame.payload != IDR or frame.config != CONFIG or frame.feed_id != "ui":
                    raise ValueError("Synthetic CMIP record failed to round trip")
                print("LAN_SURFACE_DRY_RUN_PASS RFC1918 CERTIFICATES TOKEN CMIP")
            else:
                run(args, stage, lan, enrolled)
    except (OSError, ValueError, subprocess.SubprocessError) as failure:
        sys.exit(f"LAN Surface harness failed: {failure}")


if __name__ == "__main__":
    main()
