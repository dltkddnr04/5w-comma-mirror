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
if (!url || !/^http:\/\/(127\.0\.0\.1|localhost):\d+\/$/.test(url)) {
  console.error('usage: node scripts/webrtc_browser_smoke.js http://127.0.0.1:PORT/ [ui,wide,narrow]');
  process.exit(2);
}
if (new Set(expected).size !== expected.length || expected.some(id => !['ui', 'wide', 'narrow'].includes(id))) {
  console.error('Expected feeds must be distinct members of ui,wide,narrow');
  process.exit(2);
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
  `--user-data-dir=${profile}`, url,
], { stdio: ['ignore', 'ignore', 'pipe'] });

let stderr = '';
let spawnError;
proc.on('error', error => { spawnError = error; });
proc.stderr.setEncoding('utf8');
proc.stderr.on('data', chunk => { stderr = (stderr + chunk).slice(-8192); });
let ws;
let nextId = 0;
const pending = new Map();
function command(method, params = {}) {
  const id = ++nextId;
  ws.send(JSON.stringify({ id, method, params }));
  return new Promise((resolve, reject) => pending.set(id, { resolve, reject }));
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

try {
  const endpoint = await waitForDebugger();
  const port = new URL(endpoint).port;
  const targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  const page = targets.find(target => target.type === 'page');
  if (!page) throw new Error('Chrome page target was not created');
  ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    ws.addEventListener('open', resolve, { once: true });
    ws.addEventListener('error', reject, { once: true });
  });
  ws.addEventListener('message', event => {
    const message = JSON.parse(event.data);
    const item = pending.get(message.id);
    if (!item) return;
    pending.delete(message.id);
    if (message.error) item.reject(new Error(message.error.message));
    else item.resolve(message.result || {});
  });
  await command('Page.enable');
  await command('Runtime.enable');
  await command('Page.addScriptToEvaluateOnNewDocument', { source: `(() => {
    window.__mirrorTracks = [];
    window.__mirrorPeers = [];
    const Original = window.RTCPeerConnection;
    window.RTCPeerConnection = new Proxy(Original, { construct(target, args) {
      const pc = Reflect.construct(target, args);
      window.__mirrorPeers.push(pc);
      pc.addEventListener('track', event => window.__mirrorTracks.push({ id: event.track.id, mid: event.transceiver.mid }));
      return pc;
    }});
  })()` });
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
} catch (error) {
  console.error(`FAIL: ${error.message}`);
  process.exitCode = 1;
} finally {
  if (ws && ws.readyState === WebSocket.OPEN) ws.close();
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
