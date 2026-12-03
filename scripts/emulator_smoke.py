"""Verify visible output, freshness timeout and automatic recovery on Android."""
import io
import re
import subprocess
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path

from comma.frame_sender import LatestFrame, PublisherServer, ViewerServer

from PIL import Image, ImageChops

APP = "io.github.dltkddnr04.commamirror"
PUBLISH_TOKEN = "EmulatorPublisherToken12345"


def adb(*args):
    return subprocess.check_output(("adb", *args), timeout=25)


def dump_ui():
    adb("shell", "rm", "-f", "/sdcard/mirror-ui.xml")
    adb("shell", "uiautomator", "dump", "/sdcard/mirror-ui.xml")
    return ET.fromstring(adb("shell", "cat", "/sdcard/mirror-ui.xml"))


def node_id(name):
    deadline = time.monotonic() + 18
    while time.monotonic() < deadline:
        root = dump_ui()
        node = next((item for item in root.iter("node")
                     if item.get("resource-id", "").endswith(":id/" + name)), None)
        if node is not None:
            break
        if any(item.get("resource-id") == "android:id/immersive_cling_title"
               for item in root.iter("node")):
            acknowledge = next((item for item in root.iter("node")
                                if item.get("resource-id") == "android:id/ok"), None)
            if acknowledge is not None:
                tap_node(acknowledge)
        time.sleep(0.2)
    else:
        print(ET.tostring(root, encoding="unicode"))
        raise AssertionError(f"Android control unavailable: {name}")
    return node


def tap_id(name):
    tap_node(node_id(name))


def tap_node(node):
    x1, y1, x2, y2 = map(int, re.findall(r"\d+", node.attrib["bounds"]))
    adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))


def screenshot():
    return adb("exec-out", "screencap", "-p")


def green_bounds(png):
    with Image.open(io.BytesIO(png)) as image:
        r, g, b = image.convert("RGB").split()
        mask = ImageChops.multiply(r.point(lambda x: 255 if x < 60 else 0),
                                  g.point(lambda x: 255 if x > 200 else 0))
        return ImageChops.multiply(mask, b.point(lambda x: 255 if x < 60 else 0)).getbbox()


def wait_color(expected, ratio=None):
    deadline = time.monotonic() + 24
    consecutive = 0
    while time.monotonic() < deadline:
        png = screenshot()
        bounds = green_bounds(png)
        visible = bool(bounds and (bounds[2] - bounds[0]) * (bounds[3] - bounds[1]) > 1500)
        consecutive = consecutive + 1 if visible == expected else 0
        if consecutive == 3:
            if ratio is not None:
                measured = (bounds[2] - bounds[0]) / (bounds[3] - bounds[1])
                if abs(measured / ratio - 1) > 0.03:
                    raise AssertionError(f"Displayed aspect ratio {measured:.3f}, expected {ratio:.3f}")
            return png
        time.sleep(0.3)
    raise AssertionError(f"Expected fixture visible={expected}, last region={bounds}")


@contextmanager
def mock_stream(ui_jpeg, viewer_port):
    frames = LatestFrame()
    road_fixtures = {
        "wide": jpeg(320, 180, (245, 15, 15)),
        "narrow": jpeg(240, 160, (15, 15, 245)),
    }
    with ViewerServer(("127.0.0.1", viewer_port), frames) as viewer, \
            PublisherServer(("127.0.0.1", 0), frames, PUBLISH_TOKEN) as publisher:
        servers = (viewer, publisher)
        threads = [threading.Thread(target=server.serve_forever, daemon=True)
                   for server in servers]
        for thread in threads:
            thread.start()
        stop = threading.Event()
        errors = []

        def publish():
            url = f"http://127.0.0.1:{publisher.server_port}"
            headers = {"Authorization": "Bearer " + PUBLISH_TOKEN,
                       "Content-Type": "image/jpeg"}
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                while not stop.is_set():
                    poll = urllib.request.Request(url + "/v1/capture/interest", headers=headers)
                    with opener.open(poll, timeout=2) as result:
                        interested = b"true" in result.read()
                    if interested:
                        upload = urllib.request.Request(url + "/v1/capture", ui_jpeg, headers)
                        with opener.open(upload, timeout=2) as result:
                            if result.status != 201:
                                raise RuntimeError(f"Unexpected publish result {result.status}")
                    for feed, image in road_fixtures.items():
                        frames.publish(image, feed_id=feed)
                    stop.wait(0.09)
            except Exception as error:
                errors.append(error)

        worker = threading.Thread(target=publish, daemon=True)
        worker.start()
        try:
            yield viewer.server_port
        finally:
            stop.set()
            worker.join(timeout=3)
            for server in servers:
                server.shutdown()
            if errors:
                raise errors[0]


def jpeg(width, height, rgb=(8, 250, 10)):
    result = io.BytesIO()
    Image.new("RGB", (width, height), rgb).save(result, format="JPEG")
    return result.getvalue()


def launch():
    result = adb("shell", "am", "start", "-W", "-n", f"{APP}/com.nemesis.viewer.MainActivity")
    print(result.decode(errors="replace").strip(), flush=True)
    if b"Error:" in result:
        raise AssertionError("Android activity could not be started")


def set_field(name, value):
    tap_id(name)
    adb("shell", "input", "keyevent", "KEYCODE_MOVE_END")
    adb("shell", "input", "keyevent", *(["KEYCODE_DEL"] * 16))
    adb("shell", "input", "text", value)
    adb("shell", "input", "keyevent", "KEYCODE_BACK")


SECONDARY_ROWS = (0.14, 0.47, 0.80)


def tap_screen(x, y):
    with Image.open(io.BytesIO(screenshot())) as image:
        adb("shell", "input", "tap", str(int(image.width * x)), str(int(image.height * y)))


def rendered_feed(image, x, y):
    rgb = image.getpixel((int(image.width * x), int(image.height * y)))
    for channel, feed in enumerate(("wide", "ui", "narrow")):
        if rgb[channel] > 200 and all(rgb[other] < 65 for other in range(3) if other != channel):
            return feed
    return "placeholder"


def assert_multiview(primary, secondaries):
    expected = tuple("placeholder" if feed == "driver" else feed
                     for feed in (primary, *secondaries))
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        png = screenshot()
        with Image.open(io.BytesIO(png)) as screenshot_image:
            image = screenshot_image.convert("RGB")
            actual = (rendered_feed(image, 0.39, 0.42),
                      *(rendered_feed(image, 0.88, y) for y in SECONDARY_ROWS))
        if actual == expected:
            return png
        time.sleep(0.25)
    raise AssertionError(f"Visible primary and secondaries {actual} differ from {expected}")


def configure_connection(port):
    tap_id("open_settings")
    set_field("server_host", "127.0.0.1")
    set_field("server_port", str(port))
    tap_id("save_settings")


def main():
    evidence = Path("emulator-evidence")
    evidence.mkdir(exist_ok=True)
    adb("shell", "wm", "size", "1920x720")
    adb("shell", "wm", "density", "160")
    adb("shell", "settings", "put", "system", "accelerometer_rotation", "0")
    adb("shell", "settings", "put", "system", "user_rotation", "0")

    with mock_stream(jpeg(160, 90), 0) as port:
        adb("reverse", f"tcp:{port}", f"tcp:{port}")
        previous_apk = Path("previous/CommaMirror.apk")
        if previous_apk.is_file():
            subprocess.run(("adb", "install", "-r", str(previous_apk)), check=True, timeout=60)
            launch()
            configure_connection(port)
            (evidence / "preview-4.png").write_bytes(wait_color(True, 160 / 90))
            adb("shell", "am", "force-stop", APP)

        subprocess.run(("adb", "install", "-r", "out/CommaMirror.apk"), check=True, timeout=60)
        launch()
        if not previous_apk.is_file():
            configure_connection(port)
        wait_color(True, 160 / 90)
        secondaries = ("wide", "narrow", "driver")
        (evidence / "multiview-ui.png").write_bytes(assert_multiview("ui", secondaries))
        for feed, next_secondaries in (
            ("wide", ("ui", "narrow", "driver")),
            ("narrow", ("ui", "wide", "driver")),
            ("driver", ("ui", "wide", "narrow")),
            ("ui", ("wide", "narrow", "driver")),
        ):
            tap_screen(0.88, SECONDARY_ROWS[secondaries.index(feed)])
            png = assert_multiview(feed, next_secondaries)
            if feed != "ui":
                (evidence / ("multiview-" + feed + ".png")).write_bytes(png)
            secondaries = next_secondaries
        tap_screen(0.021, 0.047)
        (evidence / "multiview-fullscreen.png").write_bytes(wait_color(True, 160 / 90))
        tap_screen(0.021, 0.047)
        assert_multiview("ui", ("wide", "narrow", "driver"))
        adb("shell", "am", "force-stop", APP)
        launch()
        wait_color(True, 160 / 90)
    wait_color(False)
    with mock_stream(jpeg(240, 80), port):
        png = wait_color(True, 3)
        (evidence / "multiview-recovered.png").write_bytes(png)
    print("Emulator persisted and autoconnected, preserved two aspect ratios, cleared stale output and recovered after sender restart")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print(adb("logcat", "-b", "crash", "-d", "-t", "80").decode(errors="replace"), flush=True)
        raise
