"""Self-contained browser UI for the parked network viewer."""

VIEWER_HTML = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<meta name="color-scheme" content="dark">
<title>Comma Mirror</title>
<style>
:root { color-scheme: dark; font: 14px/1.4 system-ui, sans-serif; background:#000; color:#eee }
* { box-sizing:border-box }
html,body { width:100%;height:100%;margin:0;overflow:hidden;background:#000 }
#viewer { position:fixed;inset:0;display:grid;place-items:center;background:#000 }
#viewer-frame { display:block;max-width:100vw;max-height:100vh;width:100%;height:100%;object-fit:contain }
#empty { position:absolute;inset:0;display:grid;place-content:center;gap:10px;text-align:center;color:#aaa;background:#000 }
#empty[hidden] { display:none }
#empty strong { color:#eee;font-size:clamp(18px,4vw,30px);font-weight:500 }
#viewer-status { position:fixed;left:14px;bottom:12px;padding:6px 10px;border-radius:6px;background:#111c;color:#ddd;font:12px/1.3 ui-monospace,monospace;max-width:calc(100vw - 100px) }
#viewer-status[data-state="ready"] { opacity:.18;transition:opacity .2s }
#viewer-status[data-state="ready"]:hover { opacity:1 }
#viewer-info,#viewer-fullscreen { position:fixed;top:12px;width:42px;height:42px;border:1px solid #555;border-radius:8px;background:#111c;color:white;font-size:19px;cursor:pointer }
#viewer-info { right:62px }
#viewer-fullscreen { right:12px }
#viewer-diagnostics { position:fixed;right:12px;top:62px;max-width:min(440px,calc(100vw - 24px));max-height:45vh;overflow:auto;padding:12px;border:1px solid #555;border-radius:8px;background:#111e;color:#ddd;font:12px/1.5 ui-monospace,monospace;white-space:pre-wrap }
#viewer-diagnostics[hidden] { display:none }
</style>
</head>
<body>
<main id="viewer" aria-label="Live frame viewer">
  <img id="viewer-frame" alt="Latest captured frame" hidden>
  <div id="empty"><strong>Waiting for a fresh frame</strong><span>Keep the source active to begin streaming.</span></div>
</main>
<div id="viewer-status" data-state="waiting" role="status">Waiting for sender</div>
<button id="viewer-info" type="button" aria-label="Toggle diagnostics" title="Toggle diagnostics">ⓘ</button>
<button id="viewer-fullscreen" type="button" aria-label="Toggle fullscreen" title="Toggle fullscreen">⛶</button>
<pre id="viewer-diagnostics" hidden></pre>
<script>
(() => {
  const frame = document.getElementById('viewer-frame');
  const empty = document.getElementById('empty');
  const status = document.getElementById('viewer-status');
  const diagnostics = document.getElementById('viewer-diagnostics');
  let etag = null;
  let epoch = null;
  let sequence = null;
  let objectUrl = null;
  let connected = false;
  let lastFreshAt = 0;
  let frameTtlMs = 2000;
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  async function fetchTimed(url, options = {}, timeoutMs = 1200) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    try {
      return await fetch(url, {...options, signal:controller.signal});
    } finally {
      clearTimeout(timeout);
    }
  }

  function clearFrame(message) {
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    objectUrl = null;
    frame.removeAttribute('src');
    frame.hidden = true;
    empty.hidden = false;
    etag = null;
    epoch = null;
    sequence = null;
    status.dataset.state = 'waiting';
    status.textContent = message;
  }

  async function pollFrame() {
    const headers = etag ? {'If-None-Match': etag} : {};
    try {
      const response = await fetchTimed('/v1/frame', {headers, cache:'no-store', credentials:'omit'});
      connected = true;
      if (response.status === 200) {
        const nextEpoch = response.headers.get('X-Frame-Epoch');
        const nextSequence = response.headers.get('X-Frame-Sequence');
        const nextEtag = response.headers.get('ETag');
        const frameAge = Number(response.headers.get('X-Frame-Age-Ms') || '0');
        if (!nextEpoch || !nextSequence || !nextEtag || !/^\d+$/.test(nextSequence)) {
          clearFrame('Invalid frame metadata');
          return;
        }
        const blob = await response.blob();
        if (blob.type !== 'image/jpeg' || blob.size === 0) {
          clearFrame('Invalid JPEG frame');
          return;
        }
        if (!Number.isFinite(frameAge) || frameAge >= frameTtlMs) {
          clearFrame('Received frame is already stale');
          return;
        }
        const nextUrl = URL.createObjectURL(blob);
        const previousUrl = objectUrl;
        frame.onload = () => { if (previousUrl) URL.revokeObjectURL(previousUrl); };
        frame.src = nextUrl;
        objectUrl = nextUrl;
        etag = nextEtag;
        epoch = nextEpoch;
        sequence = nextSequence;
        lastFreshAt = Date.now() - frameAge;
        frame.hidden = false;
        empty.hidden = true;
        status.dataset.state = 'ready';
        status.textContent = `Live · ${epoch.slice(0,8)} · frame ${sequence}`;
      } else if (response.status === 304) {
        const frameAge = Number(response.headers.get('X-Frame-Age-Ms') || '0');
        lastFreshAt = Date.now() - frameAge;
        status.dataset.state = 'ready';
        status.textContent = `Live · ${epoch ? epoch.slice(0,8) : 'sender'} · frame ${sequence || ''}`;
      } else if (response.status === 204) {
        clearFrame('Waiting for a fresh frame');
      } else {
        clearFrame(`Sender returned HTTP ${response.status}`);
      }
    } catch (_) {
      connected = false;
      clearFrame('Sender unavailable');
    }
  }

  async function pollStatus() {
    try {
      const response = await fetchTimed('/v1/status', {cache:'no-store', credentials:'omit'});
      if (!response.ok) throw new Error('status');
      const data = await response.json();
      if (Number.isFinite(data.frame_ttl_ms) && data.frame_ttl_ms > 0) frameTtlMs = data.frame_ttl_ms;
      const capture = data.diagnostics;
      const detail = capture ? [
        `capture error: ${capture.error_code}`,
        `frames: ${capture.captures} captured / ${capture.encoded} encoded / ${capture.uploaded} uploaded / ${capture.dropped} dropped`,
        `last JPEG: ${capture.width}×${capture.height}, ${capture.jpeg_bytes} bytes`,
        `timing ms: copy ${capture.copy_ms}, encode ${capture.encode_ms}, upload ${capture.upload_ms}`,
        `capture fps: ${capture.capture_fps}`,
      ].join('\n') : 'Capture diagnostics not received yet';
      diagnostics.textContent = [
        `sender: ${data.status}`,
        `frame available: ${data.frame_available}`,
        `sequence: ${data.frame_sequence ?? '—'}`,
        `frame age: ${data.frame_age_ms ?? '—'} ms / TTL ${data.frame_ttl_ms} ms`,
        `capture interest: ${data.capture_interest}`,
        `diagnostics age: ${data.diagnostics_age_ms ?? '—'} ms`,
        '', detail,
      ].join('\n');
      if (!connected && data.status === 'ready') status.textContent = 'Sender ready';
    } catch (_) {
      diagnostics.textContent = 'Status endpoint unavailable';
    }
  }

  async function run() {
    while (true) {
      const started = performance.now();
      await pollFrame();
      await pollStatus();
      await sleep(Math.max(0, 250 - (performance.now() - started)));
    }
  }

  document.getElementById('viewer-fullscreen').addEventListener('click', async () => {
    try {
      if (!document.fullscreenElement) await document.documentElement.requestFullscreen();
      else await document.exitFullscreen();
    } catch (_) {}
  });
  document.getElementById('viewer-info').addEventListener('click', () => {
    diagnostics.hidden = !diagnostics.hidden;
  });
  document.addEventListener('keydown', event => {
    if (event.key.toLowerCase() === 'd') diagnostics.hidden = !diagnostics.hidden;
    if (event.key.toLowerCase() === 'f') document.getElementById('viewer-fullscreen').click();
  });
  setInterval(() => {
    if (!frame.hidden && lastFreshAt && Date.now() - lastFreshAt >= frameTtlMs) {
      clearFrame('Frame expired; waiting for a fresh image');
    }
  }, 100);
  run();
})();
</script>
</body>
</html>'''
