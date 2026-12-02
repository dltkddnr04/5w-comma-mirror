"""Verify visible output, freshness timeout and automatic recovery on Android."""
import io
import re
import subprocess
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import contextmanager

from comma.frame_sender import LatestFrame, PublisherServer, ViewerServer

from PIL import Image

APP = "io.github.dltkddnr04.commamirror"
TOKEN = "EmulatorOnlyToken12345"
PUBLISH_TOKEN = "EmulatorPublisherToken12345"


def adb(*args):
    return subprocess.check_output(("adb", *args), timeout=25)


def dump_ui():
    adb("shell", "uiautomator", "dump", "/sdcard/mirror-ui.xml")
    return ET.fromstring(adb("shell", "cat", "/sdcard/mirror-ui.xml"))


def tap_id(name):
    node = next(node for node in dump_ui().iter("node")
                if node.get("resource-id", "").endswith(":id/" + name))
    x1, y1, x2, y2 = map(int, re.findall(r"\d+", node.attrib["bounds"]))
    adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))


def wait_color(expected):
    deadline = time.monotonic() + 15
    consecutive = 0
    while time.monotonic() < deadline:
        png = adb("exec-out", "screencap", "-p")
        with Image.open(io.BytesIO(png)) as image:
            pixels = image.convert("RGB").getdata()
            green = sum(1 for r, g, b in pixels if g > 200 and r < 60 and b < 60)
        consecutive = consecutive + 1 if (green > 1500) == expected else 0
        if consecutive == 3:
            return
        time.sleep(0.3)
    raise AssertionError(f"Expected fixture visible={expected}, saw {green} green pixels")


@contextmanager
def mock_stream(jpeg, viewer_port):
    frames = LatestFrame()
    with ViewerServer(("127.0.0.1", viewer_port), frames, TOKEN) as viewer, \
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
                        upload = urllib.request.Request(url + "/v1/capture", jpeg, headers)
                        with opener.open(upload, timeout=2) as result:
                            if result.status != 201:
                                raise RuntimeError(f"Unexpected publish result {result.status}")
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


def main():
    jpeg = io.BytesIO()
    Image.new("RGB", (160, 90), (8, 250, 10)).save(jpeg, format="JPEG")
    data = jpeg.getvalue()

    subprocess.run(("adb", "install", "-r", "out/CommaMirror.apk"), check=True, timeout=60)
    with mock_stream(data, 0) as port:
        adb("reverse", f"tcp:{port}", f"tcp:{port}")
        adb("shell", "am", "start", "-n", f"{APP}/com.nemesis.viewer.MainActivity")
        time.sleep(1)
        for name, value in (("server_host", "127.0.0.1"),
                            ("server_port", str(port)), ("bearer_token", TOKEN)):
            tap_id(name)
            adb("shell", "input", "keyevent", "KEYCODE_MOVE_END")
            if name != "bearer_token":
                adb("shell", "input", "keyevent", *(["KEYCODE_DEL"] * 16))
            adb("shell", "input", "text", value)
            adb("shell", "input", "keyevent", "KEYCODE_BACK")
        tap_id("parked_confirmation")
        tap_id("connect_toggle")
        wait_color(True)
    wait_color(False)
    with mock_stream(data, port):
        wait_color(True)
    print("Emulator displayed JPEG, cleared stale output and recovered after sender restart")


if __name__ == "__main__":
    main()
