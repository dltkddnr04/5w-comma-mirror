"""Check API 19 standalone receiver ELF against the pinned NDK sysroot."""
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile


def run(tool, *arguments):
    return subprocess.check_output([str(tool), *map(str, arguments)], text=True)


def symbols(readelf, binary, undefined):
    result = set()
    for line in run(readelf, "--dyn-syms", "--wide", binary).splitlines():
        fields = line.split()
        if len(fields) < 8 or not re.fullmatch(r"\d+:", fields[0]):
            continue
        if (fields[6] == "UND") != undefined:
            continue
        if not undefined and (fields[4] not in {"GLOBAL", "WEAK"} or fields[5] not in {"DEFAULT", "PROTECTED"}):
            continue
        name = fields[7]
        result.add(name.replace("@@", "@"))
        if not undefined and "@@" in name:
            result.add(name.split("@@", 1)[0])
    return result


def optional_android_imports(readelf, binary):
    # These two pinned upstream dependencies probe for optional libc functions.
    # libc++abi checks the weak destructor hook and uses pthread TLS without it.
    # OpenSSL checks weak getentropy and falls back to OS CSPRNG seeding.
    explicitly_audited = {"__cxa_thread_atexit_impl", "getentropy"}
    audited_weak = set()
    for line in run(readelf, "--dyn-syms", "--wide", binary).splitlines():
        fields = line.split()
        if (len(fields) >= 8 and fields[4] == "WEAK" and fields[6] == "UND"
                and fields[7] in explicitly_audited):
            audited_weak.add(fields[7])
    return audited_weak


def check(tools, api_libs, abi, binary):
    readelf = tools / "llvm-readelf"
    header = run(readelf, "--file-header", binary)
    machine = {"armeabi-v7a": "ARM", "x86": "Intel 80386"}[abi]
    for field, pattern in {"Class": "ELF32", "Machine": machine, "Type": r"DYN\b.*"}.items():
        if not re.search(rf"^\s*{field}:\s*{pattern}\s*$", header, re.MULTILINE):
            raise ValueError(f"unexpected ELF {field} for {abi}")
    if "[Requesting program interpreter: /system/bin/linker]" not in run(readelf, "-l", binary):
        raise ValueError("expected Android 32-bit program interpreter")
    with tempfile.TemporaryDirectory() as directory:
        note = Path(directory) / "note"
        run(tools / "llvm-objcopy", "--dump-section", f".note.android.ident={note}",
            binary, Path(directory) / "copy")
        data = note.read_bytes()
    if len(data) < 24:
        raise ValueError("missing Android identification note")
    namesz, descsz, kind = struct.unpack_from("<III", data)
    if (namesz, kind) != (8, 1) or not 4 <= descsz <= len(data) - 20 or data[12:20] != b"Android\0":
        raise ValueError("invalid Android identification note")
    if struct.unpack_from("<I", data, 20)[0] != 19:
        raise ValueError("Android note does not declare API 19")
    dynamic = run(readelf, "--dynamic", binary)
    if "(HASH)" not in dynamic:
        raise ValueError("missing SysV dynamic symbol hash")
    needed = re.findall(r"\(NEEDED\).*\[([^\]]+)\]", dynamic)
    if not needed or not set(needed) <= {"libc.so", "libdl.so", "libm.so", "liblog.so"}:
        raise ValueError(f"unexpected shared runtime dependencies: {needed}")
    if re.search(r"\((?:RPATH|RUNPATH|TEXTREL)\)|\bTEXTREL\b", dynamic):
        raise ValueError("unexpected runtime search path or text relocations")
    available = set()
    for library in needed:
        available.update(symbols(readelf, api_libs / library, undefined=False))
    missing = symbols(readelf, binary, undefined=True) - available
    optional = missing & optional_android_imports(readelf, binary)
    missing -= optional
    if missing:
        raise ValueError(f"imports absent from API 19 NDK stubs: {', '.join(sorted(missing))}")
    print(f"ANDROID_ELF_CHECK_PASS {abi} API 19 NEEDED={','.join(needed)} OPTIONAL_WEAK={','.join(sorted(optional)) or 'none'}")


if __name__ == "__main__":
    tool_path, libraries, architecture, artifact = sys.argv[1:]
    try:
        check(Path(tool_path), Path(libraries), architecture, Path(artifact))
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"Android receiver ELF rejected: {error}")
