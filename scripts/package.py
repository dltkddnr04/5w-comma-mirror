"""Build and verify the v1.16.9 APK-only Manager and USB archives."""
import argparse
import configparser
import hashlib
import io
from pathlib import Path
import re
import zipfile

ROOT = Path(__file__).resolve().parents[1]
APK_PATH = "app/CommaMirror.apk"
PACKAGE_PATH = "packages/comma.mirror.zip"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def checked_zip(data, names):
    archive = zipfile.ZipFile(io.BytesIO(data))
    require(archive.namelist() == names, "Unexpected ZIP layout")
    require(archive.testzip() is None, "Invalid ZIP entry checksum")
    return archive


def verify(apk, package, usb):
    with zipfile.ZipFile(io.BytesIO(apk)) as archive:
        require({"AndroidManifest.xml", "classes.dex"} <= set(archive.namelist()),
                "APK is missing its Android manifest or DEX")
        require(archive.testzip() is None, "Invalid APK entry checksum")
    with checked_zip(package, ["NEMESIS.data", APK_PATH]) as archive:
        config = configparser.ConfigParser()
        config.read_string(archive.read("NEMESIS.data").decode("utf-8"))
        require(config.sections() == ["nemesis", "app.0"], "Expected only one APK app")
        require(config["nemesis"]["version"] == "1.1", "Unsupported descriptor")
        require(config["app.0"]["kind"] == "apk" and config["app.0"]["path"] == APK_PATH,
                "Descriptor does not point to its APK")
        require(archive.read(APK_PATH) == apk, "Packaged APK differs")
    with checked_zip(usb, ["NEMESIS.data", PACKAGE_PATH]) as archive:
        config = configparser.ConfigParser()
        config.read_string(archive.read("NEMESIS.data").decode("utf-8"))
        require(config["nemesis"]["type"] == "install" and
                config["nemesis"]["path"] == PACKAGE_PATH, "Invalid USB descriptor")
        require(archive.read(PACKAGE_PATH) == package, "USB package differs")


def build_zip(files):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, payload in files.items():
            archive.writestr(zipfile.ZipInfo(path), payload, zipfile.ZIP_DEFLATED)
    return result.getvalue()


def versioned_descriptor(descriptor, package_version):
    if package_version is None:
        return descriptor
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){3}", package_version):
        raise ValueError("Invalid NEMESIS package version (expected four numeric components)")
    text = descriptor.decode("utf-8")
    replaced, found = re.subn(r"(?m)^package-version=[^\r\n]+$", "package-version=" + package_version, text)
    require(found == 1, "Expected one NEMESIS package-version field")
    return replaced.encode("utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("apk", type=Path)
    parser.add_argument("--out", type=Path, default=ROOT / "out")
    parser.add_argument("--package-version", help="Version to set on the Manager descriptor")
    args = parser.parse_args()
    apk = args.apk.read_bytes()
    descriptor = versioned_descriptor((ROOT / "nemesis/NEMESIS.data").read_bytes(), args.package_version)
    package = build_zip({"NEMESIS.data": descriptor, APK_PATH: apk})
    usb = build_zip({"NEMESIS.data": (ROOT / "nemesis/USB.data").read_bytes(),
                     PACKAGE_PATH: package})
    verify(apk, package, usb)
    args.out.mkdir(parents=True, exist_ok=True)
    files = {"CommaMirror.apk": apk, "comma.mirror.zip": package, "comma.mirror-usb.zip": usb}
    checksums = []
    for name, payload in files.items():
        (args.out / name).write_bytes(payload)
        checksums.append(f"{hashlib.sha256(payload).hexdigest()}  {name}\n")
    (args.out / "SHA256SUMS").write_text("".join(checksums), encoding="ascii")


if __name__ == "__main__":
    main()
