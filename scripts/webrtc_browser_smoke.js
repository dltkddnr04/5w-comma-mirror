#!/usr/bin/env node
'use strict';

// Opens an already-running local WebRTC development server in Chrome, then
// verifies browser decode and playback for each active video element.
import { spawn } from 'node:child_process';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';

const url = process.argv[2];
const expected = (process.argv[3] || 'ui,wide,narrow').split(',');
const lanMode = process.env.COMMA_LAN_BROWSER_SMOKE || '';
const lanURL = 'https://192.168.240.2:8769/';
const lan = ['trusted', 'untrusted'].includes(lanMode) && url === lanURL;
if (!lan && (lanMode || !url || !/^http:\/\/(127\.0\.0\.1|localhost):\d+\/$/.test(url))) {
  console.error('usage: node scripts/webrtc_browser_smoke.js http://127.0.0.1:PORT/ [ui,wide,narrow]');
  process.exit(2);
}
if (new Set(expected).size !== expected.length || expected.some(id => !['ui', 'wide', 'narrow'].includes(id))) {
  console.error('Expected feeds must be distinct members of ui,wide,narrow');
  process.exit(2);
}
function lanPhase(name) {
  if (lan) console.log(`LAN_BROWSER_PHASE ${name}`);
}
function isPresenting(result) {
  return Boolean(result) && expected.every(id => result.videos.some(video =>
    video.feed === id && video.width > 0 && video.height > 0 && video.frames > 0 &&
    video.visible && video.tracks.length === 1)) &&
    result.videos.every(video => video.feed !== 'driver' || video.tracks.length === 0);
}
const chrome = process.env.CHROME_BIN || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const profile = await fs.mkdtemp(path.join(os.tmpdir(), '5w-webrtc-chrome-'));
const proc = spawn(chrome, [
  '--headless=new', '--no-first-run', '--no-default-browser-check',
  '--disable-background-networking', '--disable-component-update', '--disable-sync',
  '--disable-extensions', '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
  ...(process.platform === 'linux' ? ['--disable-dev-shm-usage'] : []),
  ...(lan ? ['--no-proxy-server'] : []),
  `--user-data-dir=${profile}`, lan ? 'about:blank' : url,
], { stdio: ['ignore', 'ignore', 'pipe'] });

let stderr = '';
let spawnError;
proc.on('error', error => { spawnError = error; });
proc.stderr.setEncoding('utf8');
proc.stderr.on('data', chunk => { stderr = (stderr + chunk).slice(-8192); });
let ws;
let nextId = 0;
const pending = new Map();
const pairingTransport = new Map();
function observePairingTransport(message) {
  const {method, params} = message;
  if (!params?.requestId) return;
  if (method === 'Network.requestWillBeSent' && pairingTransport.size < 4
      && params.request?.method === 'POST'
      && params.request.url === new URL('/v1/pair', lanURL).href) {
    pairingTransport.set(params.requestId, {status: null, failure: null});
  }
  const entry = pairingTransport.get(params.requestId);
  if (!entry) return;
  if (method === 'Network.responseReceived' && Number.isInteger(params.response?.status)) {
    entry.status = params.response.status;
  }
  if (method === 'Network.loadingFailed') {
    entry.failure = /^net::ERR_[A-Z0-9_]{1,60}$/.test(params.errorText || '')
      ? params.errorText : 'other';
  }
}
const CDP_TIMEOUT_MS = 10000;
function command(method, params = {}) {
  const id = ++nextId;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error(`Chrome DevTools command timed out: ${method}`));
    }, CDP_TIMEOUT_MS);
    pending.set(id, { resolve, reject, timer });
    try {
      ws.send(JSON.stringify({ id, method, params }));
    } catch (error) {
      pending.delete(id);
      clearTimeout(timer);
      reject(error);
    }
  });
}
function failPending(error) {
  for (const item of pending.values()) {
    clearTimeout(item.timer);
    item.reject(error);
  }
  pending.clear();
}
async function waitForDebugger() {
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    if (spawnError) throw spawnError;
    if (proc.exitCode !== null || proc.signalCode !== null) {
      throw new Error(`Chrome exited with ${proc.exitCode ?? proc.signalCode}: ${stderr}`);
    }
    // Chrome writes the port to its fresh private profile; Linux stderr may
    // contain only DBus warnings, even when its debugger is ready.
    try {
      const active = await fs.readFile(path.join(profile, 'DevToolsActivePort'), 'utf8');
      const [port, endpoint] = active.trim().split(/\r?\n/);
      if (/^[0-9]{1,5}$/.test(port) && Number(port) >= 1 && Number(port) <= 65535 &&
          /^\/devtools\/browser\/[0-9a-zA-Z-]+$/.test(endpoint)) {
        return `ws://127.0.0.1:${port}${endpoint}`;
      }
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  throw new Error(`Chrome DevTools endpoint timed out: ${stderr}`);
}
async function evaluate(expression) {
  const response = await command('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
  if (response.exceptionDetails) throw new Error(response.exceptionDetails.text || 'page evaluation failed');
  return response.result.value;
}

async function lanPlaybackSnapshot() {
  const snapshot = await evaluate(`(async () => {
    const pairStatuses = window.__lanPairs || [];
    const lastPairStatus = pairStatuses[pairStatuses.length - 1];
    const statusText = document.querySelector('#status')?.textContent || '';
    const pairingState = new Map([
      ["Enter the sender's pairing PIN", 'idle'],
      ['Pairing over verified HTTPS…', 'pending'],
      ['PIN expired, already used, or rejected', 'rejected'],
      ['Sender pairing is unavailable', 'unavailable'],
      ['Pairing failed; verify sender trust and try again', 'failed'],
      ['Not connected', 'not_connected'],
      ['Connecting…', 'connecting'],
      ['Waiting for video', 'waiting_for_video'],
      ['Receiving video', 'receiving_video'],
    ]).get(statusText) || 'other';
    const safeFeed = value => ['ui','wide','narrow'].includes(value) ? value : 'other';
    const safeState = value => ['new','connecting','connected','disconnected','failed','closed','complete','checking','gathering','completed','stable','have-local-offer','have-remote-offer','have-local-pranswer','have-remote-pranswer'].includes(value) || value === null ? value : 'other';
    const safeMid = value => /^[0-9]{1,3}$/.test(value || '') ? value : 'other';
    const safeCount = value => Number.isSafeInteger(value) && value >= 0 ? value : 0;
    const videoSections = sdp => {
      const sections = [];
      let section = null;
      for (const line of (sdp || '').split(/\\r?\\n/)) {
        if (line.startsWith('m=')) {
          const fields = line.slice(2).split(/\\s+/);
          section = {kind: fields[0], mid: null, direction: null, msid: null};
          sections.push(section);
        } else if (section && line.startsWith('a=mid:')) section.mid = line.slice(6);
        else if (section && line.startsWith('a=') && ['sendrecv','sendonly','recvonly','inactive'].includes(line.slice(2))) section.direction = line.slice(2);
        else if (section && line.startsWith('a=msid:')) {
          const match = /^a=msid:comma-mirror (ui|wide|narrow)$/.exec(line);
          section.msid = match ? match[1] : 'other';
        }
      }
      return sections.filter(item => item.kind === 'video').map(item => ({
        mid: safeMid(item.mid), direction: item.direction || 'missing', msid: item.msid || 'missing'
      }));
    };
    const peers = await Promise.all((window.__mirrorPeers || []).map(async peer => {
      let inboundVideo = [];
      try {
        if (peer.getStats) {
          const reports = await peer.getStats();
          inboundVideo = [...reports.values()].filter(stat => stat.type === 'inbound-rtp' &&
            (stat.kind === 'video' || stat.mediaType === 'video')).map(stat => {
            const codec = reports.get(stat.codecId)?.mimeType;
            return {
              mid: safeMid(stat.mid),
              codec: ['video/H264','video/VP8','video/VP9','video/AV1'].includes(codec) ? codec.slice(6) : 'other',
              packetsReceived: safeCount(stat.packetsReceived), bytesReceived: safeCount(stat.bytesReceived),
              framesReceived: safeCount(stat.framesReceived), framesDecoded: safeCount(stat.framesDecoded),
              keyFramesDecoded: safeCount(stat.keyFramesDecoded)
            };
          });
        }
      } catch {}
      const transceivers = peer.getTransceivers().map(rx => ({
        mid: safeMid(rx.mid),
        direction: ['sendrecv','sendonly','recvonly','inactive'].includes(rx.direction) ? rx.direction : 'other',
        currentDirection: ['sendrecv','sendonly','recvonly','inactive',null].includes(rx.currentDirection) ? rx.currentDirection : 'other',
        receiverKind: rx.receiver?.track?.kind === 'video' ? 'video' : 'other'
      }));
      return {
        feed: safeFeed(peer.__mirrorRequestFeed), connection: safeState(peer.connectionState),
        ice: safeState(peer.iceConnectionState), gathering: safeState(peer.iceGatheringState),
        signaling: safeState(peer.signalingState), answerVideo: videoSections(peer.remoteDescription?.sdp),
        transceivers, inboundVideo
      };
    }));
    return {
      // Pairing status codes and UI control state distinguish a rejected
      // valid-PIN request from a browser that accepted pairing but never
      // began negotiation. Never include the PIN or pairing response body.
      pairRequests: Number.isSafeInteger(pairStatuses.length) ? pairStatuses.length : 0,
      lastPairStatus: [200, 401, 403, 429, 500, 503].includes(lastPairStatus) ? lastPairStatus : 0,
      pairingState,
      connectEnabled: document.querySelector('#connect')?.disabled === false,
      pinCleared: document.querySelector('#access-code')?.value === '',
      offers: (window.__lanOffers || []).map(item => ({
        status: Number.isInteger(item.status) ? item.status : 0, sameOrigin: item.sameOrigin === true,
        feed: safeFeed(item.feeds?.[0]?.id),
        profile: ['primary','secondary'].includes(item.feeds?.[0]?.profile) ? item.feeds[0].profile : 'other'
      })),
      trackEvents: (window.__mirrorTracks || []).map(event => ({
        feed: safeFeed(event.feed), kind: event.kind === 'video' ? 'video' : 'other',
        mid: safeMid(event.mid), expectedMid: safeMid(event.expectedMid),
        expectedTransceiver: event.expectedTransceiver === true,
        expectedReceiver: event.expectedReceiver === true,
        receiverTrack: event.receiverTrack === true,
        trackIdMatchesFeed: event.trackIdMatchesFeed === true
      })),
      peers,
      videos: [...document.querySelectorAll('video')].map(video => ({
        feed: ['ui','wide','narrow','driver'].includes(video.dataset.feed) ? video.dataset.feed : 'other',
        width: safeCount(video.videoWidth), height: safeCount(video.videoHeight),
        readyState: safeCount(video.readyState), frames: safeCount(video.getVideoPlaybackQuality?.().totalVideoFrames ?? 0),
        live: video.parentElement.classList.contains('live'),
        track: video.srcObject?.getVideoTracks().map(item => ({
          state: ['live','ended'].includes(item.readyState) ? item.readyState : 'other', muted: item.muted === true
        })) ?? []
      }))
    };
  })()`);
  return {...snapshot, pairingTransport: [...pairingTransport.values()]};
}
async function testLANViewer() {
  lanPhase(lanMode === 'untrusted' ? 'navigate untrusted HTTPS origin' : 'navigate trusted HTTPS origin');
  let navigation = await command('Page.navigate', {url});
  if (lanMode !== 'untrusted' && navigation.errorText === 'net::ERR_NETWORK_CHANGED') {
    // Chrome's netlink observer can settle just after the fixture namespace
    // starts. Retry this pre-credential navigation once. All later TLS,
    // PIN and actual pixel checks must still pass on the same trusted URL.
    lanPhase('retry trusted navigation after fixture network change');
    await new Promise(resolve => setTimeout(resolve, 250));
    navigation = await command('Page.navigate', {url});
  }
  if (lanMode === 'untrusted') {
    if (navigation.errorText !== 'net::ERR_CERT_AUTHORITY_INVALID') {
      throw new Error('untrusted fixture certificate was not rejected');
    }
    console.log('LAN_BROWSER_UNTRUSTED_CERT_REJECTED');
    return;
  }
  if (navigation.errorText) throw new Error('trusted LAN fixture navigation failed: ' + navigation.errorText);
  const until = async (expr, message) => {
    const deadline = Date.now() + 20000;
    while (Date.now() < deadline) {
      if (await evaluate(expr)) return;
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    throw new Error(message);
  };
  const connect = value => evaluate(`(() => {
    document.querySelector('#access-code').value = ${JSON.stringify(value)};
    document.querySelector('#connect').click();
  })()`);
  await until("document.readyState === 'complete' && !!document.querySelector('#connect')", 'LAN viewer missing');
  if (!await evaluate('window.isSecureContext && window.__mirrorPeers.length === 0')) {
    throw new Error('viewer started a session before credential input');
  }
  const pinFile = process.env.COMMA_LAN_FIXTURE_DIR;
  if (!pinFile || !path.isAbsolute(pinFile)) throw new Error('synthetic pairing fixture path missing');
  const pin = (await fs.readFile(path.join(pinFile, 'pair_pin'), 'utf8')).trim();
  if (!/^[0-9]{8}$/.test(pin)) throw new Error('synthetic pairing fixture PIN is malformed');
  const wrongPin = (pin[0] === '0' ? '1' : '0') + pin.slice(1);
  console.log('LAN_BROWSER_PHASE reject incorrect one-time PIN');
  await connect(wrongPin);
  await until("document.querySelector('#status')?.textContent.startsWith('PIN expired, already used, or rejected')",
    'incorrect PIN did not reach terminal rejection');
  if (!await evaluate(`window.__lanPairs.length === 1 && window.__lanPairs[0] === 401
      && window.__lanOffers.length === 0 && window.__mirrorPeers.length === 0
      && !document.querySelector('#access-code').value
      && ![...document.querySelectorAll('video')].some(v => v.srcObject)`)) {
    throw new Error('incorrect PIN retried or made media visible');
  }
  console.log('LAN_BROWSER_PHASE pair with valid PIN and receive primary pixels');
  await connect(pin);
  try {
    await until('window.__lanPairs.length >= 2', 'valid PIN received no HTTP response');
    if (!await evaluate('window.__lanPairs[1] === 200')) {
      const snapshot = await lanPlaybackSnapshot();
      console.log(`LAN_BROWSER_DIAGNOSTIC ui_playback ${JSON.stringify(snapshot)}`);
      throw new Error('valid PIN was rejected before media negotiation');
    }
    await until(`window.__lanOffers.some(item => item.status === 200 && item.sameOrigin
        && item.feeds?.[0]?.id === 'ui' && item.feeds?.[0]?.profile === 'primary')`,
      'authenticated UI offer was not accepted');
    console.log('LAN_BROWSER_PHASE authenticated UI offer accepted');
    await until("window.__lanColor('ui',0)", 'UI primary playback missing');
  } catch (error) {
    let snapshot;
    try { snapshot = await lanPlaybackSnapshot(); } catch { snapshot = {available: false}; }
    console.log(`LAN_BROWSER_DIAGNOSTIC ui_playback ${JSON.stringify(snapshot)}`);
    throw error;
  }
  await evaluate("window.__scopeTestUITrack = document.querySelector('[data-feed=ui]').srcObject.getVideoTracks()[0]");
  console.log('LAN_BROWSER_PHASE deny road thumbnails for the default UI-only device');
  await evaluate("document.querySelector('#previews').click()");
  await until(`window.__lanOffers.filter(item =>
      (item.feeds?.[0]?.id === 'wide' || item.feeds?.[0]?.id === 'narrow') && item.status === 403).length === 2
      && window.__lanColor('ui',0)
      && document.querySelector('[data-feed=ui]').srcObject?.getVideoTracks()[0]?.readyState === 'live'`,
    'UI-only permission did not deny both road feeds while preserving UI playback');
  const files = process.env.COMMA_LAN_FIXTURE_DIR;
  if (!files || !path.isAbsolute(files)) throw new Error('fixture directory missing');
  await fs.writeFile(path.join(files, 'grant-road'), '', {flag: 'wx', mode: 0o600});
  console.log('LAN_BROWSER_PHASE wait for owner-local road-scope compare-and-set');
  const grantDeadline = Date.now() + 10000;
  let granted = false;
  while (Date.now() < grantDeadline) {
    try {
      const info = await fs.stat(path.join(files, 'road-granted'));
      granted = info.isFile() && (info.mode & 0o077) === 0;
      if (granted) break;
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  if (!granted) throw new Error('owner-local road permission update did not complete');
  // A denied feed is terminal for that attempt. Toggle only the preview
  // subscription so it retries with the newly granted owner policy; UI stays
  // primary and connected throughout.
  await evaluate("document.querySelector('#previews').click()");
  await evaluate("document.querySelector('#previews').click()");
  console.log('LAN_BROWSER_PHASE receive road thumbnails after explicit owner grant');
  await until("window.__lanColor('ui',0) && window.__lanColor('wide',1) && window.__lanColor('narrow',2)",
    'explicitly authorized road secondary feeds did not decode');
  if (!await evaluate(`window.__lanColor('ui',0)
      && document.querySelector('[data-feed=ui]').srcObject.getVideoTracks()[0] === window.__scopeTestUITrack
      && window.__scopeTestUITrack.readyState === 'live'
      && window.__lanOffers.filter(item => item.feeds?.[0]?.id === 'wide' && item.status === 403).length === 1
      && window.__lanOffers.filter(item => item.feeds?.[0]?.id === 'narrow' && item.status === 403).length === 1
      && window.__lanOffers.some(item => item.feeds?.[0]?.id === 'wide' && item.status === 200)
      && window.__lanOffers.some(item => item.feeds?.[0]?.id === 'narrow' && item.status === 200)`)) {
    throw new Error('road grant did not preserve the original UI session and retry only denied feeds');
  }
  lanPhase('keep UI primary when previews are clicked');
  await evaluate(`window.__uiTrack = document.querySelector('[data-feed=ui]').srcObject.getVideoTracks()[0];
    window.__narrowTrack = document.querySelector('[data-feed=narrow]').srcObject.getVideoTracks()[0];
    window.__offersBeforePreviewClicks = window.__lanOffers.length;
    for (const tile of document.querySelectorAll('#tiles .feed')) tile.click()`);
  if (!await evaluate(`document.querySelector('#stage [data-feed=ui]')
      && !document.querySelector('#tiles button, #tiles [role=button], #tiles [tabindex]')
      && [...document.querySelectorAll('#tiles video')].map(video => video.dataset.feed).join(',') === 'wide,narrow'
      && document.querySelector('[data-feed=ui]').srcObject.getVideoTracks()[0] === window.__uiTrack
      && document.querySelector('[data-feed=narrow]').srcObject.getVideoTracks()[0] === window.__narrowTrack
      && window.__lanOffers.length === window.__offersBeforePreviewClicks`)) {
    throw new Error('preview clicks must not change the web primary or reconnect feeds');
  }
  await fs.writeFile(path.join(files, 'pause-wide'), '', {flag: 'wx'});
  try {
    console.log('LAN_BROWSER_PHASE blank stale feed');
    await until(`!window.__lanColor('wide',1) && window.__lanColor('ui',0) && window.__lanColor('narrow',2)
      && document.querySelector('[data-feed=wide]').parentElement.querySelector('.empty').textContent.includes('waiting for fresh frames')`,
    'stale wide was not covered independently');
  } finally {
    await fs.unlink(path.join(files, 'pause-wide'));
  }
  console.log('LAN_BROWSER_PHASE recover fresh feed');
  await until("window.__lanColor('wide',1) && window.__lanColor('narrow',2)", 'wide fresh-frame recovery failed');
  if (!await evaluate(`window.__lanOffers.every(x => x.sameOrigin && x.feeds.length === 1
      && ['ui','wide','narrow'].includes(x.feeds[0].id)
      && x.feeds[0].profile === (x.feeds[0].id === 'ui' ? 'primary' : 'secondary'))
      && ['ui','wide','narrow'].every(id => window.__lanOffers.some(x => x.feeds[0].id === id && x.status === 200))
      && window.__lanOffers.length === window.__offersBeforePreviewClicks
      && window.__mirrorPeers.filter(p => p.connectionState !== 'closed').length === 3
      && !document.querySelector('[data-feed=driver]')`)) {
    throw new Error('LAN session or feed policy mismatch');
  }
  console.log('LAN_BROWSER_PHASE disconnect and clear viewer state');
  await evaluate("document.querySelector('#disconnect').click()");
  if (!await evaluate(`window.__mirrorPeers.every(p => p.connectionState === 'closed')
      && ![...document.querySelectorAll('video')].some(v => v.srcObject)
      && !document.querySelector('#access-code').value`)) {
    throw new Error('disconnect left media or credential input active');
  }
  console.log('LAN_BROWSER_RTP_PIXELS_AUTH_PASS');
}

async function testLoopback() {
  await command('Page.navigate', { url });
  const deadline = Date.now() + 30000;
  let result;
  while (Date.now() < deadline) {
    result = await evaluate(`(() => {
      const status = document.querySelector('#status')?.textContent || '';
      const videos = [...document.querySelectorAll('video')].map(v => ({
        feed: v.dataset.feed,
        visible: getComputedStyle(v).visibility === 'visible',
        width: v.videoWidth,
        height: v.videoHeight,
        frames: v.getVideoPlaybackQuality?.().totalVideoFrames ?? 0,
        ready: v.readyState,
        time: v.currentTime,
        tracks: v.srcObject?.getVideoTracks().map(t => ({ state: t.readyState, muted: t.muted, id: t.id })) ?? [],
      }));
      return { status, videos, tracks: window.__mirrorTracks || [] };
    })()`);
    if (isPresenting(result)) break;
    await new Promise(resolve => setTimeout(resolve, 500));
  }
  if (!isPresenting(result)) {
    throw new Error(`video decode/playback check failed: ${JSON.stringify(result)}`);
  }
  const shot = await command('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
  const screenshot = process.env.COMMA_TEST_SCREENSHOT || path.join(process.cwd(), 'out', 'webrtc-browser-smoke.png');
  await fs.mkdir(path.dirname(screenshot), { recursive: true });
  await fs.writeFile(screenshot, Buffer.from(shot.data, 'base64'));
  console.log(JSON.stringify({ result: 'PASS', status: result.status, videos: result.videos, screenshot }, null, 2));
}

try {
  lanPhase('wait for Chrome DevTools endpoint');
  const endpoint = await waitForDebugger();
  lanPhase('read Chrome page target');
  const port = new URL(endpoint).port;
  const targets = await (await fetch(`http://127.0.0.1:${port}/json/list`, {
    signal: AbortSignal.timeout(CDP_TIMEOUT_MS),
  })).json();
  const page = targets.find(target => target.type === 'page');
  if (!page) throw new Error('Chrome page target was not created');
  ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Chrome DevTools socket did not open')), CDP_TIMEOUT_MS);
    ws.addEventListener('open', () => { clearTimeout(timer); resolve(); }, { once: true });
    ws.addEventListener('error', () => {
      clearTimeout(timer);
      reject(new Error('Chrome DevTools socket could not open'));
    }, { once: true });
  });
  lanPhase('enable Chrome DevTools commands');
  ws.addEventListener('close', () => failPending(new Error('Chrome DevTools socket closed')));
  ws.addEventListener('message', event => {
    const message = JSON.parse(event.data);
    if (lan) observePairingTransport(message);
    const item = pending.get(message.id);
    if (!item) return;
    pending.delete(message.id);
    clearTimeout(item.timer);
    if (message.error) item.reject(new Error(message.error.message));
    else item.resolve(message.result || {});
  });
  await command('Page.enable');
  await command('Runtime.enable');
  if (lan) await command('Network.enable', {maxPostDataSize: 0});
  lanPhase('install browser observation hooks');
  await command('Page.addScriptToEvaluateOnNewDocument', { source: `(() => {
    window.__mirrorTracks = [];
    window.__mirrorPeers = [];
    if (${lan}) {
      window.__lanOffers = [];
      window.__lanPairs = [];
      const originalFetch = window.fetch;
      window.fetch = async (url, options) => {
        const response = await originalFetch(url, options);
        if (url === '/v1/pair') window.__lanPairs.push(response.status);
        if (url === '/v1/offer') {
          const request = JSON.parse(options.body);
          const peer = window.__mirrorPeers.find(item =>
            item.localDescription?.sdp === request.offer?.sdp) || null;
          if (peer) {
            const feed = request.feeds?.[0]?.id;
            peer.__mirrorRequestFeed = ['ui','wide','narrow'].includes(feed) ? feed : 'other';
          }
          window.__lanOffers.push({status: response.status, sameOrigin: options.mode === 'same-origin',
            feeds: request.feeds, peer});
        }
        return response;
      };
      window.__lanColor = (id, channel) => {
        const v = document.querySelector('[data-feed="' + id + '"]');
        if (!v?.parentElement.classList.contains('live') || !v.videoWidth) return false;
        const canvas = document.createElement('canvas');
        canvas.width = canvas.height = 1;
        const context = canvas.getContext('2d');
        context.drawImage(v, 0, 0, 1, 1);
        const rgb = context.getImageData(0, 0, 1, 1).data;
        return rgb[channel] > 90 && rgb[channel] > rgb[(channel + 1) % 3] + 65 &&
          rgb[channel] > rgb[(channel + 2) % 3] + 65;
      };
    }
    const Original = window.RTCPeerConnection;
    window.RTCPeerConnection = new Proxy(Original, { construct(target, args) {
      const pc = Reflect.construct(target, args);
      window.__mirrorPeers.push(pc);
      if (!${lan}) {
        pc.addEventListener('track', event => window.__mirrorTracks.push({
          id: event.track.id, mid: event.transceiver.mid
        }));
        return pc;
      }
      const addTransceiver = pc.addTransceiver.bind(pc);
      pc.addTransceiver = (...values) => {
        pc.__mirrorExpectedTransceiver = addTransceiver(...values);
        return pc.__mirrorExpectedTransceiver;
      };
      pc.addEventListener('track', event => {
        const expected = pc.__mirrorExpectedTransceiver;
        window.__mirrorTracks.push({
          feed: pc.__mirrorRequestFeed || 'other', kind: event.track.kind,
          mid: event.transceiver?.mid || '', expectedMid: expected?.mid || '',
          expectedTransceiver: event.transceiver === expected,
          expectedReceiver: event.receiver === expected?.receiver,
          receiverTrack: event.track === expected?.receiver?.track,
          trackIdMatchesFeed: event.track.id === pc.__mirrorRequestFeed
        });
      });
      return pc;
    }});
  })()` });
  if (lan) {
    await testLANViewer();
  } else {
    await testLoopback();
  }
} catch (error) {
  console.error(`FAIL: ${error.message}`);
  process.exitCode = 1;
} finally {
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) ws.close();
  const waitForExit = ms => new Promise(resolve => {
    if (proc.exitCode !== null || proc.signalCode !== null || !proc.pid) {
      resolve(true);
      return;
    }
    const done = exited => {
      clearTimeout(timer);
      proc.removeListener('exit', onExit);
      resolve(exited);
    };
    const onExit = () => done(true);
    const timer = setTimeout(() => done(false), ms);
    proc.once('exit', onExit);
  });
  const terminated = waitForExit(5000);
  proc.kill('SIGTERM');
  if (!await terminated) {
    const killed = waitForExit(3000);
    proc.kill('SIGKILL');
    if (!await killed) throw new Error('Chrome could not be stopped');
  }
  // Browser helper processes may finish writing the private profile after
  // the parent exits; do not race that teardown on Linux CI.
  await fs.rm(profile, { recursive: true, force: true, maxRetries: 10, retryDelay: 150 });
}
