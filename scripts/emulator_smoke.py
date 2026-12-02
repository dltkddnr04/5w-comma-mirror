"""Verify visible output, freshness timeout and automatic recovery on Android."""
import io
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image

APP = "io.github.dltkddnr04.commamirror"
TOKEN = "EmulatorOnlyToken12345"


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


def main():
    stream = threading.Event()
    stream.set()
    jpeg = io.BytesIO()
    Image.new("RGB", (160, 90), (8, 250, 10)).save(jpeg, format="JPEG")
    data = jpeg.getvalue()

    class Handler(BaseHTTPRequestHandler):
        sequence = 0
        epoch = "before-restart"

        def do_GET(self):
            if self.path != "/v1/frame" or self.headers.get("Authorization") != "Bearer " + TOKEN:
                self.send_error(403)
                return
            if not stream.is_set():
                self.send_response(204)
                self.end_headers()
                return
            Handler.sequence += 1
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Frame-Sequence", str(Handler.sequence))
            self.send_header("X-Frame-Epoch", Handler.epoch)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    subprocess.run(("adb", "install", "-r", "out/CommaMirror.apk"), check=True, timeout=60)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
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
            stream.clear()
            wait_color(False)
            Handler.sequence = 0
            Handler.epoch = "after-restart"
            stream.set()
            wait_color(True)
            print("Emulator displayed JPEG, cleared stale output and recovered")
        finally:
            server.shutdown()


if __name__ == "__main__":
    main()
