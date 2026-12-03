"""Self-contained browser UI for the parked network viewer."""

VIEWER_HTML = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="dark">
<title>Comma Mirror</title>
<style>
:root{color-scheme:dark;font:14px/1.45 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#090a0c;color:#f2f3f5;--panel:#111317;--line:#272b32;--muted:#9299a5;--green:#77e0ad;--amber:#f3c875}
*{box-sizing:border-box}html,body{width:100%;min-height:100%;margin:0;background:#090a0c}body{min-height:100dvh;padding:env(safe-area-inset-top) 0 env(safe-area-inset-bottom)}button{font:inherit;color:inherit}
#app{width:min(1600px,100%);min-height:100dvh;margin:0 auto;padding:clamp(14px,2.5vw,30px);display:flex;flex-direction:column;gap:20px}
header{display:flex;align-items:center;gap:16px;min-height:46px}.brand{display:flex;align-items:center;gap:11px;min-width:0}.mark{width:28px;height:28px;border:2px solid #d7dbe2;border-radius:50%;position:relative;flex:none}.mark:after{content:"";position:absolute;width:6px;height:6px;border-radius:50%;background:var(--green);right:-2px;bottom:0;border:2px solid #090a0c}.brand h1{font-size:15px;letter-spacing:.02em;margin:0;font-weight:650}.brand p{margin:1px 0 0;color:var(--muted);font-size:12px}.header-spacer{flex:1}.connection{display:inline-flex;align-items:center;gap:8px;padding:7px 11px;border:1px solid var(--line);border-radius:999px;color:#c4c9d1;font-size:12px;white-space:nowrap}.dot{width:7px;height:7px;border-radius:50%;background:#737a84}.connection[data-state="ready"] .dot{background:var(--green);box-shadow:0 0 9px #77e0ad55}.connection[data-state="error"] .dot{background:#ef7373}
.tools{display:flex;gap:8px}.icon-button,.layout-button{min-height:38px;padding:0 12px;border:1px solid var(--line);border-radius:9px;background:#14161a;color:#d4d8de;cursor:pointer}.icon-button{width:40px;padding:0;font-size:17px}.icon-button:hover,.layout-button:hover{background:#1d2025;border-color:#414752}.icon-button:focus-visible,.layout-button:focus-visible{outline:2px solid var(--green);outline-offset:2px}
.intro{display:flex;align-items:end;gap:18px}.intro-copy{flex:1}.eyebrow{color:var(--green);font-size:10px;letter-spacing:.16em;text-transform:uppercase;font-weight:700}.intro h2{margin:5px 0 4px;font-size:clamp(22px,3vw,34px);line-height:1.15;letter-spacing:-.035em;font-weight:600}.intro p{margin:0;color:var(--muted);font-size:13px}.intro-hint{color:var(--muted);font-size:12px;padding-bottom:3px}
#feed-grid{display:grid;grid-template-columns:minmax(0,1.65fr) minmax(260px,1fr);gap:12px;flex:1;min-height:440px}#primary-slot{min-width:0;min-height:0}#secondary-list{display:flex;flex-direction:column;gap:12px;min-width:0;min-height:0;overflow:auto}.feed-card{position:relative;overflow:hidden;display:flex;flex-direction:column;min-width:0;min-height:0;border:1px solid var(--line);border-radius:13px;background:var(--panel)}.feed-card[data-primary="true"]{height:100%;min-height:300px}.feed-head{display:flex;align-items:center;gap:10px;padding:12px 14px;min-height:52px}.feed-name{font-weight:600;font-size:13px}.feed-subtitle{display:block;color:var(--muted);font-size:11px;margin-top:1px}.feed-state{margin-left:auto;display:flex;align-items:center;gap:6px;color:var(--muted);font-size:11px;white-space:nowrap}.feed-state .dot{width:6px;height:6px}.feed-card[data-state="ready"] .feed-state{color:var(--green)}.feed-card[data-state="ready"] .feed-state .dot{background:var(--green)}.feed-card[data-state="error"] .feed-state .dot{background:#ef7373}
.feed-screen{position:relative;display:grid;place-items:center;flex:1;min-height:0;overflow:hidden;background:#050607;border-top:1px solid #191c21}.feed-frame{display:block;width:100%;height:100%;object-fit:contain;background:#050607}.feed-frame[hidden],.feed-empty[hidden]{display:none}.feed-empty{position:absolute;inset:0;display:grid;align-content:center;justify-items:center;gap:6px;padding:20px;text-align:center;color:var(--muted)}.feed-empty strong{font-size:13px;font-weight:550;color:#d9dde3}.feed-empty span{font-size:11px;max-width:280px}.feed-placeholder-mark{width:38px;height:38px;border:1px solid #343942;border-radius:50%;display:grid;place-items:center;margin-bottom:4px;color:#737b87;font-size:19px}.feed-meta{display:flex;justify-content:space-between;gap:12px;padding:8px 12px;color:#818894;font:10px/1.2 ui-monospace,SFMono-Regular,Menlo,monospace;background:#111317}.feed-meta span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.feed-card[data-feed="driver"][data-state="unavailable"] .feed-screen{background:radial-gradient(ellipse at center,#101318 0,#08090b 70%)}
#viewer-status{position:fixed;left:12px;bottom:12px;z-index:4;max-width:calc(100vw - 100px);padding:6px 10px;border:1px solid #30343b;border-radius:7px;background:#111d;color:#cfd4dc;font:11px/1.25 ui-monospace,monospace;backdrop-filter:blur(8px)}#viewer-status[data-state="ready"]{opacity:.45;transition:opacity .2s}#viewer-status[data-state="ready"]:hover{opacity:1}
#viewer-diagnostics{position:fixed;right:12px;top:62px;z-index:8;width:min(440px,calc(100vw - 24px));max-height:55vh;overflow:auto;padding:14px;border:1px solid #3b414a;border-radius:10px;background:#111e;color:#d8dde5;font:11px/1.55 ui-monospace,monospace;white-space:pre-wrap;backdrop-filter:blur(12px)}#viewer-diagnostics[hidden]{display:none}
#secondary-list>.feed-card{min-height:145px;flex:1 0 145px}.feed-card{cursor:pointer}.feed-card:hover{border-color:#49515c}.feed-card:focus-visible{outline:2px solid var(--green);outline-offset:2px}.feed-card[data-primary="true"]{border-color:#424953}.feed-card:fullscreen{width:100vw;height:100dvh;min-height:100dvh;border:0;border-radius:0;background:#050607}.feed-card:fullscreen .feed-screen{flex:1}.feed-card:fullscreen .feed-frame{max-height:calc(100dvh - 54px)}
@media(max-width:700px){#app{gap:14px;padding:14px 12px 54px}.intro{align-items:stretch;flex-direction:column;gap:12px}#feed-grid{grid-template-columns:minmax(0,1fr);grid-template-rows:minmax(55vw,1fr) auto;min-height:0}#primary-slot{min-height:250px}#secondary-list{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));grid-auto-rows:minmax(175px,42vw);overflow:visible}.feed-card[data-primary="true"]{min-height:250px}.connection{font-size:11px;padding:6px 9px}}
@media(max-width:420px){header{gap:8px}.brand{gap:8px}.brand p{display:none}.brand h1{font-size:14px}.mark{width:25px;height:25px}.tools{gap:5px}.icon-button{width:36px;min-height:36px}.feed-head{padding:10px 11px;min-height:47px}#secondary-list{grid-template-columns:minmax(0,1fr);grid-auto-rows:minmax(185px,54vw)}}
@media(prefers-reduced-motion:reduce){*{scroll-behavior:auto!important;transition:none!important}}
</style>
</head>
<body data-layout="wide">
<div id="app">
  <header>
    <div class="brand"><span class="mark" aria-hidden="true"></span><div><h1>Comma Mirror</h1><p>Parked evaluation viewer</p></div></div>
    <span class="header-spacer"></span>
    <div id="connection" class="connection" data-state="waiting"><span class="dot"></span><span id="connection-label">Connecting to sender</span></div>
    <div class="tools">
      <button id="viewer-info" class="icon-button" type="button" aria-label="Toggle diagnostics" title="Diagnostics">ⓘ</button>
      <button id="viewer-fullscreen" class="icon-button" type="button" aria-label="Toggle fullscreen" title="Fullscreen">⛶</button>
    </div>
  </header>
  <section class="intro" aria-label="Viewer overview">
    <div class="intro-copy"><div class="eyebrow">Read only · Private network</div><h2>Render monitor</h2><p>Fresh display feeds from the parked device.</p></div>
    <span class="intro-hint">Select a feed to make it primary</span>
  </section>
  <main id="feed-grid" aria-label="Live display feeds"><section id="primary-slot" aria-label="Primary feed">
    <article class="feed-card" data-feed="ui" data-state="waiting">
      <div class="feed-head"><div><span class="feed-name">Canonical UI</span><span class="feed-subtitle">Final rendered interface</span></div><span class="feed-state"><i class="dot"></i><span class="feed-state-label">Waiting</span></span></div>
      <div class="feed-screen"><img id="viewer-frame" class="feed-frame" alt="Latest canonical display frame" hidden><div class="feed-empty" id="empty"><span class="feed-placeholder-mark" aria-hidden="true">◌</span><strong>Waiting for a fresh frame</strong><span>Keep the source active to begin streaming.</span></div></div>
      <div class="feed-meta"><span class="feed-sequence">No frame</span><span class="feed-age">—</span></div>
    </article>
    </section><section id="secondary-list" aria-label="Other feeds">
    <article class="feed-card" data-feed="wide" data-state="waiting">
      <div class="feed-head"><div><span class="feed-name">Wide Road</span><span class="feed-subtitle">Wide display variant</span></div><span class="feed-state"><i class="dot"></i><span class="feed-state-label">Waiting</span></span></div>
      <div class="feed-screen"><img class="feed-frame" alt="Latest wide display frame" hidden><div class="feed-empty"><span class="feed-placeholder-mark" aria-hidden="true">◌</span><strong>Waiting for this feed</strong><span>It appears here when the sender provides a fresh image.</span></div></div>
      <div class="feed-meta"><span class="feed-sequence">No frame</span><span class="feed-age">—</span></div>
    </article>
    <article class="feed-card" data-feed="narrow" data-state="waiting">
      <div class="feed-head"><div><span class="feed-name">Narrow Road</span><span class="feed-subtitle">Narrow display variant</span></div><span class="feed-state"><i class="dot"></i><span class="feed-state-label">Waiting</span></span></div>
      <div class="feed-screen"><img class="feed-frame" alt="Latest narrow display frame" hidden><div class="feed-empty"><span class="feed-placeholder-mark" aria-hidden="true">◌</span><strong>Waiting for this feed</strong><span>It appears here when the sender provides a fresh image.</span></div></div>
      <div class="feed-meta"><span class="feed-sequence">No frame</span><span class="feed-age">—</span></div>
    </article>
    <article class="feed-card" data-feed="driver" data-state="unavailable">
      <div class="feed-head"><div><span class="feed-name">Driver Monitoring</span><span class="feed-subtitle">Private feed</span></div><span class="feed-state"><i class="dot"></i><span class="feed-state-label">Unavailable</span></span></div>
      <div class="feed-screen"><img class="feed-frame" alt="Latest private driver display frame" hidden><div class="feed-empty"><span class="feed-placeholder-mark" aria-hidden="true">⌁</span><strong>Private driver view unavailable</strong><span>This view stays private and appears only when the sender explicitly provides it.</span></div></div>
      <div class="feed-meta"><span class="feed-sequence">No frame</span><span class="feed-age">Private</span></div>
    </article>
    </section>
  </main>
</div>
<div id="viewer-status" data-state="waiting" role="status">Waiting for sender</div>
<pre id="viewer-diagnostics" hidden></pre>
<script>
(() => {
  const status = document.getElementById('viewer-status');
  const diagnostics = document.getElementById('viewer-diagnostics');
  const connection = document.getElementById('connection');
  const connectionLabel = document.getElementById('connection-label');
  const primarySlot = document.getElementById('primary-slot');
  const secondaryList = document.getElementById('secondary-list');
  const canonicalOrder = ['ui','wide','narrow','driver'];
  const cardNodes = new Map([...document.querySelectorAll('.feed-card')].map(node => { node.tabIndex = 0; node.setAttribute('role','button'); node.setAttribute('aria-pressed', String(node.dataset.feed === 'ui')); return [node.dataset.feed, node]; }));
  let selectedId = 'ui';
  function choosePrimary(id) {
    if (!cardNodes.has(id)) return;
    selectedId = id;
    const ordered = canonicalOrder.filter(key => cardNodes.has(key));
    primarySlot.replaceChildren(cardNodes.get(id));
    secondaryList.replaceChildren(...ordered.filter(key => key !== id).map(key => cardNodes.get(key)));
    for (const [key, card] of cardNodes) {
      const active = key === id; card.dataset.primary = String(active); card.setAttribute('aria-pressed', String(active));
    }
  }
  choosePrimary(selectedId);
  for (const [id, card] of cardNodes) {
    card.addEventListener('click', () => choosePrimary(id));
    card.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); choosePrimary(id); } });
  }
  const feeds = new Map();
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const now = () => Date.now();
  async function fetchTimed(url, options = {}, timeoutMs = 1200) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    try { return await fetch(url, {...options, signal:controller.signal, cache:'no-store', credentials:'omit'}); }
    finally { clearTimeout(timeout); }
  }
  function normFeed(raw) {
    if (typeof raw === 'string') return {id:raw};
    return raw && typeof raw === 'object' ? raw : {};
  }
  function feedId(feed) { return String(feed.id ?? feed.key ?? feed.name ?? 'ui').toLowerCase().replace(/[^a-z0-9_-]/g,''); }
  function markUnavailable(id, message) {
    const card = cardNodes.get(id);
    const state = feeds.get(id);
    if (!card) return;
    if (state?.url) URL.revokeObjectURL(state.url);
    feeds.set(id, {...state, url:null, etag:null, sequence:null, epoch:null, lastFreshAt:0, available:false});
    const img = card.querySelector('.feed-frame');
    img.removeAttribute('src'); img.hidden = true;
    card.querySelector('.feed-empty strong').textContent = id === 'driver' ? 'Private driver view unavailable' : message;
    card.querySelector('.feed-empty span:last-child').textContent = id === 'driver' ? 'This view stays private and appears only when the sender explicitly provides it.' : 'Waiting for a fresh image from the sender.';
    card.querySelector('.feed-state-label').textContent = id === 'driver' ? 'Unavailable' : 'Waiting';
    card.querySelector('.feed-sequence').textContent = 'No frame';
    card.querySelector('.feed-age').textContent = id === 'driver' ? 'Private' : '—';
    card.dataset.state = id === 'driver' ? 'unavailable' : 'waiting';
  }
  function displayFrame(id, blob, headers, fallbackTtl) {
    const card = cardNodes.get(id);
    if (!card) return;
    const nextUrl = URL.createObjectURL(blob);
    const old = feeds.get(id)?.url;
    const image = card.querySelector('.feed-frame');
    image.onload = () => { if (old) URL.revokeObjectURL(old); };
    image.onerror = () => markUnavailable(id, 'Invalid frame');
    image.src = nextUrl; image.hidden = false;
    card.querySelector('.feed-empty').hidden = true;
    const sequence = headers.get('X-Frame-Sequence') || '—';
    const epoch = headers.get('X-Frame-Epoch');
    const age = Number(headers.get('X-Frame-Age-Ms') || 0);
    const ttl = Number(headers.get('X-Frame-Ttl-Ms') || fallbackTtl || 2000);
    const role = headers.get('X-Feed-Role');
    feeds.set(id, {url:nextUrl, etag:headers.get('ETag'), sequence, epoch, lastFreshAt:now() - age, ttl, available:true, role});
    if (role) card.dataset.role = role;
    card.dataset.state = 'ready';
    card.querySelector('.feed-state-label').textContent = 'Live';
    card.querySelector('.feed-sequence').textContent = `Frame ${sequence}`;
    card.querySelector('.feed-age').textContent = `Age ${age} ms`;
    if (id === 'ui') {
      status.dataset.state = 'ready';
      status.textContent = `Live · ${epoch ? epoch.slice(0,8) : 'sender'} · frame ${sequence}`;
    }
  }
  async function pollFeed(id) {
    const advertised = feeds.get(id) || {};
    if (id === 'driver' || advertised.private) { markUnavailable(id, 'Unavailable'); return; }
    const card = cardNodes.get(id);
    if (!card) return;
    const state = feeds.get(id) || {};
    const endpoint = state.frameUrl || `/v2/frame/${encodeURIComponent(id)}`;
    try {
      const headers = {'X-Feed-Role': id === selectedId ? 'primary' : 'secondary'};
      if (state.etag) headers['If-None-Match'] = state.etag;
      const response = await fetchTimed(endpoint, {headers});
      if (response.status === 200) {
        const age = Number(response.headers.get('X-Frame-Age-Ms') || '0');
        const ttl = Number(response.headers.get('X-Frame-Ttl-Ms') || state.ttl || 2000);
        const blob = await response.blob();
        if (!blob.type.startsWith('image/') || !blob.size || !Number.isFinite(age) || age >= ttl) { markUnavailable(id, 'Stale or invalid frame'); return; }
        displayFrame(id, blob, response.headers, ttl);
      } else if (response.status === 304 && state.available) {
        const age = Number(response.headers.get('X-Frame-Age-Ms') || '0');
        const ttl = Number(response.headers.get('X-Frame-Ttl-Ms') || state.ttl || 2000);
        if (!Number.isFinite(age) || age >= ttl) { markUnavailable(id, 'Frame expired'); return; }
        state.lastFreshAt = now() - age; state.ttl = ttl;
        card.querySelector('.feed-age').textContent = `Age ${age} ms`;
      } else if (response.status === 204 || response.status === 404) {
        if (id === 'driver') markUnavailable(id, 'Unavailable');
        else markUnavailable(id, 'Waiting for a fresh frame');
      } else { markUnavailable(id, `Sender returned HTTP ${response.status}`); }
    } catch (_) { markUnavailable(id, 'Sender unavailable'); }
  }
  function updateFeeds(data) {
    const items = Array.isArray(data) ? data : Array.isArray(data.feeds) ? data.feeds : [];
    const seen = new Set();
    for (const input of items) {
      const feed = normFeed(input);
      const id = feedId(feed);
      if (!cardNodes.has(id)) continue;
      seen.add(id);
      const previous = feeds.get(id) || {};
      const endpointId = String(feed.id ?? id);
      const feedUrl = feed.frame_url || feed.url || `/v2/frame/${encodeURIComponent(endpointId)}`;
      const advertisedAvailable = feed.available ?? feed.frame_available;
      feeds.set(id, {...previous, frameUrl:feedUrl, private:feed.private === true, ttl:Number(feed.frame_ttl_ms || previous.ttl || 2000)});
      if (advertisedAvailable === false && !previous.available) markUnavailable(id, 'Waiting for a fresh frame');
      if (feed.label && cardNodes.get(id).querySelector('.feed-name')) cardNodes.get(id).querySelector('.feed-name').textContent = feed.label;
      if (feed.description && cardNodes.get(id).querySelector('.feed-subtitle')) cardNodes.get(id).querySelector('.feed-subtitle').textContent = feed.description;
    }
    for (const id of cardNodes.keys()) {
      if (!seen.has(id)) {
        if (id === 'driver') markUnavailable(id, 'Unavailable');
        else { const state = feeds.get(id) || {}; feeds.set(id, {...state, frameUrl:`/v2/frame/${encodeURIComponent(id)}`}); }
      }
    }
    connection.dataset.state = 'ready'; connectionLabel.textContent = 'Sender connected';
  }
  async function pollFeeds() {
    try {
      const response = await fetchTimed('/v2/feeds');
      if (!response.ok) throw new Error('feeds');
      updateFeeds(await response.json());
      await Promise.all([...feeds.keys()].map(pollFeed));
    } catch (_) {
      connection.dataset.state = 'error'; connectionLabel.textContent = 'Sender unavailable';
      status.dataset.state = 'waiting'; status.textContent = 'Sender unavailable';
      for (const id of cardNodes.keys()) markUnavailable(id, 'Sender unavailable');
      diagnostics.textContent = 'Feed list endpoint unavailable';
    }
  }
  async function pollDiagnostics() {
    try {
      const response = await fetchTimed('/v1/status');
      if (!response.ok) return;
      const data = await response.json();
      const lines = [`sender: ${data.status ?? 'ready'}`, `feeds: ${[...feeds.keys()].join(', ') || 'none'}`, `selected feed: ${selectedId}`, ...[...feeds.entries()].map(([id, feed]) => `${id}: ${feed.role ?? (id === selectedId ? 'primary' : 'secondary')} · frame ${feed.sequence ?? '—'} · ${feed.available ? 'fresh' : 'waiting'}`)];
      const capture = data.diagnostics;
      if (capture) lines.push('', `capture error: ${capture.error_code}`, `frames: ${capture.captures} captured / ${capture.encoded} encoded / ${capture.uploaded} uploaded / ${capture.dropped} dropped`, `last JPEG: ${capture.width}×${capture.height}, ${capture.jpeg_bytes} bytes`, `timing ms: copy ${capture.copy_ms}, encode ${capture.encode_ms}, upload ${capture.upload_ms}`, `capture fps: ${capture.capture_fps}`);
      else if (data.status) lines.push('', `frame age: ${data.frame_age_ms ?? '—'} ms`, `frame TTL: ${data.frame_ttl_ms ?? '—'} ms`, `capture interest: ${data.capture_interest ?? '—'}`, '', 'Capture diagnostics not received yet');
      diagnostics.textContent = lines.join('\n');
    } catch (_) { diagnostics.textContent = 'Diagnostics unavailable'; }
  }
  document.getElementById('viewer-fullscreen').addEventListener('click', async () => {
    try { if (!document.fullscreenElement) await cardNodes.get(selectedId).requestFullscreen(); else await document.exitFullscreen(); } catch (_) {}
  });
  document.getElementById('viewer-info').addEventListener('click', () => { diagnostics.hidden = !diagnostics.hidden; });
  document.addEventListener('keydown', event => {
    if (event.key.toLowerCase() === 'd') diagnostics.hidden = !diagnostics.hidden;
    if (event.key === 'Escape' && document.fullscreenElement) document.exitFullscreen().catch(() => {});
    if (event.key.toLowerCase() === 'f') document.getElementById('viewer-fullscreen').click();
  });
  setInterval(() => {
    for (const [id, state] of feeds) if (state.available && state.lastFreshAt && now() - state.lastFreshAt >= state.ttl) markUnavailable(id, 'Frame expired; waiting for a fresh image');
  }, 100);
  async function run() {
    while (true) {
      const started = performance.now();
      await pollFeeds(); await pollDiagnostics();
      await sleep(Math.max(0, 300 - (performance.now() - started)));
    }
  }
  run();
})();
</script>
</body>
</html>'''
