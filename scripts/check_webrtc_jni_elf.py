"""Check the maintained shared JNI receiver against the API 19 NDK stubs."""

import argparse
from pathlib import Path
import re
import runpy
import subprocess

from scripts.check_webrtc_aar import MACHINES, native_api
from scripts.stage_webrtc_jni_evidence import sha256


REFERENCE = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                               "android/native-receiver-probe/check-android-elf.py"))
TRIPLES = {"armeabi-v7a": "arm-linux-androideabi", "x86": "i686-linux-android"}
JNI_PREFIX = "Java_com_nemesis_viewer_diagnostic_NativeReceiver_"


def inspect(binary, ndk, abi):
    toolchain = ndk / "toolchains/llvm/prebuilt/linux-x86_64"
    readelf = toolchain / "bin/llvm-readelf"
    api_libs = toolchain / "sysroot/usr/lib" / TRIPLES[abi] / "19"
    if binary.stat().st_size > 64 * 1024 * 1024 or native_api(binary.read_bytes(), abi) != 19:
        raise ValueError("JNI library must declare exactly API 19")
    run = REFERENCE["run"]
    symbols = REFERENCE["symbols"]
    if re.search(r"\bINTERP\b", run(readelf, "-l", binary)):
        raise ValueError("JNI shared library contains a program interpreter")
    dynamic = run(readelf, "--dynamic", binary)
    needed = re.findall(r"\(NEEDED\).*\[([^\]]+)\]", dynamic)
    if not needed or not set(needed) <= {"libc.so", "libdl.so", "libm.so", "liblog.so"}:
        raise ValueError(f"Unexpected Android dependencies: {needed}")
    if "(HASH)" not in dynamic or re.search(r"\((?:RPATH|RUNPATH|TEXTREL)\)|\bTEXTREL\b", dynamic):
        raise ValueError("Invalid hash or relocation policy for API 19")
    available = set().union(*(symbols(readelf, api_libs / lib, undefined=False) for lib in needed))
    missing = symbols(readelf, binary, undefined=True) - available
    optional = missing & REFERENCE["optional_android_imports"](readelf, binary)
    if missing - optional:
        raise ValueError(f"Unsupported API 19 symbols: {sorted(missing - optional)}")
    expected = {JNI_PREFIX + name for name in ("open", "offer", "answer", "poll", "destroy")}
    exports = {name for name in symbols(readelf, binary, undefined=False)
               if name.startswith("Java_")}
    if exports != expected:
        raise ValueError(f"Unexpected JNI exports: {sorted(exports)}")
    return {"abi": abi, "native_api": 19, "sha256": sha256(binary), "needed": sorted(needed),
            "optional_weak_imports": sorted(optional), "jni_exports": sorted(exports)}


if __name__ == "__main__":
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("ndk", type=Path)
    parser.add_argument("abi", choices=MACHINES)
    args = parser.parse_args()
    try:
        print(json.dumps(inspect(args.binary, args.ndk, args.abi), indent=2, sort_keys=True))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(2, f"JNI ELF rejected: {error}\n")
