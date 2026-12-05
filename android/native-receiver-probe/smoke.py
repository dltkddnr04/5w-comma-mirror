"""Loopback Pion to libdatachannel smoke using a synthetic H.264 frame."""

import concurrent.futures
import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request


def read_offer(pipe):
    lines = []
    for line in iter(pipe.readline, b""):
        if line.strip() == b"END_OFFER":
            return b"".join(lines).decode("ascii")
        lines.append(line)
    raise RuntimeError("native receiver exited before producing an offer")


def smoke(sender_path, receiver_path):
    frame = subprocess.check_output([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:size=64x48:rate=20",
        "-frames:v", "1", "-c:v", "libx264", "-profile:v", "baseline", "-level:v", "3.1", "-f", "h264", "-",
    ], timeout=10)
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        address = f"127.0.0.1:{reserved.getsockname()[1]}"
    origin = f"http://{address}"
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with subprocess.Popen([sender_path, "--listen", address]) as sender:
        with subprocess.Popen([receiver_path], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as receiver:
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                offer = pool.submit(read_offer, receiver.stdout).result(timeout=8)
                deadline = time.monotonic() + 3
                while True:
                    try:
                        with http.open(origin, timeout=1):
                            break
                    except urllib.error.URLError:
                        if sender.poll() is not None or time.monotonic() >= deadline:
                            raise
                        time.sleep(0.05)
                body = json.dumps({"offer": {"type": "offer", "sdp": offer},
                                   "feeds": [{"id": "ui", "profile": "primary"}]}).encode()
                request = urllib.request.Request(origin + "/v1/offer", body,
                                                 {"Content-Type": "application/json", "Origin": origin})
                with http.open(request, timeout=8) as response:
                    answer = json.load(response)["answer"]["sdp"]
                receiver.stdin.write(answer.encode() + b"\nEND_ANSWER\n")
                receiver.stdin.close()
                ingest = urllib.request.Request(origin + "/dev/ingest/ui", frame,
                                                {"Content-Type": "video/h264", "X-Comma-Profile": "primary"})
                deadline = time.monotonic() + 12
                while receiver.poll() is None and time.monotonic() < deadline:
                    with http.open(ingest, timeout=1):
                        pass
                    time.sleep(0.08)
                if receiver.wait(timeout=1) != 0:
                    raise RuntimeError("native receive probe failed")
                access_unit = receiver.stdout.read()
                pixels = subprocess.check_output([
                    "ffmpeg", "-v", "error", "-f", "h264", "-i", "pipe:0",
                    "-frames:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
                ], input=access_unit, timeout=8)
                if len(pixels) != 64 * 48 * 3 or not (pixels[0] > 200 and max(pixels[1:3]) < 30):
                    raise RuntimeError("synthetic frame did not decode to expected pixels")
                print("NATIVE_RECEIVER_PROBE_PASS 64x48")
            finally:
                if receiver.poll() is None:
                    receiver.kill()
                pool.shutdown()
                sender.terminate()


if __name__ == "__main__":
    smoke(*sys.argv[1:])
