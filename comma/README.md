# JPEG fixture sender

Run the standard-library-only sender with separate viewer and publisher
credentials:

```sh
COMMA_VIEWER_TOKEN='viewer-secret' \
COMMA_PUBLISHER_TOKEN='publisher-secret' \
python3 -m comma.frame_sender --viewer-host 192.168.1.20
```

Use `--viewer-interface wlan0` on Linux when the private Wi-Fi address comes
from DHCP. The server checks that interface every two seconds and rebinds the
viewer endpoint to its new RFC1918 address when it changes. `--viewer-host`
and `--viewer-interface` are mutually exclusive. With neither option, the
viewer binds to `127.0.0.1`. The publisher always binds to `127.0.0.1`.
Add `--discovery` to enable UDP discovery on port `8767`. Discovery replies
contain the viewer HTTP port and an HMAC made with the viewer token; clients
must verify the nonce and the private IPv4 source address before connecting.

The default viewer port is `8765`; the local publisher port is `8766`.
`--viewer-port` and `--publisher-port` change them. Capture hooks use the
publisher URL `http://127.0.0.1:8766` and publisher token. The viewer pulls
`GET /v1/frame` with the viewer token. A successful response is the original
JPEG with `X-Frame-Epoch` and positive `X-Frame-Sequence` headers. Each frame
is served once; an empty or expired slot returns `204`.

For a local fixture, upload a JPEG with:

```sh
curl --fail-with-body -X POST \
  -H "Authorization: Bearer $COMMA_PUBLISHER_TOKEN" \
  -H 'Content-Type: image/jpeg' \
  --data-binary @fixture.jpg \
  http://127.0.0.1:8766/v1/fixture
```

`POST /v1/capture` is the renderer upload route. `GET /v1/capture/interest`
uses the publisher token and returns whether a viewer has recently requested a
frame. The request refreshes a two-second capture-interest lease. Frame uploads
are capped at 8 MiB and expire after two seconds by default; use
`--max-bytes` and `--frame-ttl-seconds` to lower or tune those limits. At most
eight HTTP requests run concurrently, and each request has a three-second
socket timeout.

The viewer bind accepts only loopback or RFC1918 IPv4 addresses. Configure
different viewer and publisher tokens; startup rejects identical values.
