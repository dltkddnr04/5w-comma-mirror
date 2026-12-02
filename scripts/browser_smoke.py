"""Exercise the real capture, encoding, sender, and browser paths with test pixels."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import threading
import time

import numpy
from playwright.sync_api import sync_playwright

from comma.frame_sender import LatestFrame, PublisherServer, ViewerServer
from scripts.emulator_smoke import green_bounds
from zoompilot import capture_hook


@contextmanager
def capture_fixture():
    frames = LatestFrame()
    publisher_token = "BrowserFixturePublisherOnly"
    pixels = numpy.zeros((90, 160, 4), dtype=numpy.uint8)
    pixels[:] = (8, 250, 10, 255)
    copies = []

    def read_screen():
        copies.append(1)
        return pixels

    with ViewerServer(("127.0.0.1", 0), frames) as viewer, \
            PublisherServer(("127.0.0.1", 0), frames, publisher_token) as publisher:
        os.environ["ZOOMPILOT_CAPTURE_URL"] = f"http://127.0.0.1:{publisher.server_port}"
        os.environ["ZOOMPILOT_CAPTURE_TOKEN"] = publisher_token
        stop = threading.Event()

        def render():
            while not stop.wait(0.04):
                capture_hook.capture(read_screen)

        servers = (viewer, publisher)
        for server in servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()
        thread = threading.Thread(target=render, daemon=True)
        thread.start()
        try:
            stop.wait(0.6)
            assert not copies, "Idle capture called the framebuffer getter"
            yield viewer.server_port, copies
        finally:
            stop.set()
            thread.join(timeout=5)
            for server in servers:
                server.shutdown()
            os.environ.pop("ZOOMPILOT_CAPTURE_URL", None)
            os.environ.pop("ZOOMPILOT_CAPTURE_TOKEN", None)


def main():
    chrome = os.environ.get("CHROME_BIN") or shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        raise RuntimeError("Google Chrome or Chromium is required")
    evidence = Path("browser-evidence")
    evidence.mkdir(exist_ok=True)
    with capture_fixture() as (port, copies), sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chrome)
        try:
            first = browser.new_page(viewport={"width": 1280, "height": 720})
            second = browser.new_page(viewport={"width": 390, "height": 720})
            url = f"http://127.0.0.1:{port}"
            for page in (first, second):
                response = page.goto(url)
                assert response and response.ok
            for index, page in enumerate((first, second)):
                page.wait_for_function(
                    "() => { const img = document.getElementById('viewer-frame'); "
                    "return img.naturalWidth === 160 && img.naturalHeight === 90 && !img.hidden; }",
                    timeout=15000,
                )
                png = page.screenshot(path=str(evidence / f"viewer-{index + 1}.png"))
                bounds = green_bounds(png)
                assert bounds and (bounds[2] - bounds[0]) * (bounds[3] - bounds[1]) > 1500
                response = page.request.get(f"{url}/v1/status")
                assert response.ok and isinstance(response.json(), dict)
            assert copies, "Viewer demand never reached capture stage"
            for _ in range(40):
                diag = first.request.get(f"{url}/v1/status").json().get("diagnostics") or {}
                if diag.get("uploaded", 0) > 0:
                    break
                time.sleep(0.2)
            assert diag.get("encoded", 0) > 0 and diag.get("uploaded", 0) > 0, diag
            assert (diag.get("width"), diag.get("height")) == (160, 90), diag
            second.locator("#viewer-info").click()
            second.locator("#viewer-diagnostics").wait_for(state="visible")
            first.locator("#viewer-fullscreen").click()
            first.wait_for_function("document.fullscreenElement !== null")
        finally:
            browser.close()
    print("Two browser viewports rendered JPEGs from the actual capture worker with no idle framebuffer copies")


if __name__ == "__main__":
    main()
