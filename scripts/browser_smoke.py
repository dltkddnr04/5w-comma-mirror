"""Exercise the real capture, encoding, sender, and browser paths with test pixels."""
from contextlib import contextmanager
import io
import os
from pathlib import Path
import shutil
import threading
import time

import numpy
from PIL import Image
from playwright.sync_api import sync_playwright

from comma.frame_sender import LatestFrame, PublisherServer, ViewerServer
from scripts.emulator_smoke import green_bounds, jpeg
from zoompilot import capture_hook


@contextmanager
def capture_fixture():
    frames = LatestFrame()
    publisher_token = "BrowserFixturePublisherOnly"
    pixels = numpy.zeros((90, 160, 4), dtype=numpy.uint8)
    pixels[:] = (8, 250, 10, 255)
    copies = []
    road_fixtures = {"wide": jpeg(168, 95, (225, 31, 45)),
                     "narrow": jpeg(210, 100, (35, 80, 236))}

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
                for feed, data in road_fixtures.items():
                    frames.publish(data, feed_id=feed, capture_monotonic_ns=time.monotonic_ns())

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
                feed_list = page.request.get(f"{url}/v2/feeds").json()["feeds"]
                assert [item["id"] for item in feed_list] == ["ui", "wide", "narrow", "driver"]
                assert feed_list[-1]["private"] and not feed_list[-1]["available"]
                assert page.request.get(f"{url}/v2/frame/driver").status == 404
            for feed, expected_width in (("wide", 168), ("narrow", 210)):
                first.wait_for_function(
                    "([feed, width]) => document.querySelector('[data-feed=' + feed + '] img')?.naturalWidth === width",
                    arg=[feed, expected_width], timeout=10000,
                )
            visible = first.screenshot(path=str(evidence / "multiview-ui.png"))
            pixels = numpy.asarray(Image.open(io.BytesIO(visible)).convert("RGB"))
            rows, columns = numpy.nonzero((pixels[:, :, 0] > 200) &
                                         (pixels[:, :, 1] < 50) & (pixels[:, :, 2] < 60))
            wide_aspect = (columns.max() - columns.min() + 1) / (rows.max() - rows.min() + 1)
            assert abs(wide_aspect / (168 / 95) - 1) < 0.03, wide_aspect
            ids = ["ui", "wide", "narrow", "driver"]
            for feed in ["wide", "driver", "narrow", "ui"]:
                first.locator(f"[data-feed='{feed}']").click()
                assert first.locator("#primary-slot > [data-feed]").get_attribute("data-feed") == feed
                actual = first.locator("#secondary-list > [data-feed]").evaluate_all(
                    "cards => cards.map(card => card.dataset.feed)"
                )
                assert actual == [candidate for candidate in ids if candidate != feed], actual
                if feed != "ui":
                    first.screenshot(path=str(evidence / f"multiview-{feed}.png"))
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
