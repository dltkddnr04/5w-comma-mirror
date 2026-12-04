import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createContext, runInContext } from 'node:vm';

class Element {
  constructor() {
    this.children = [];
    this.listeners = {};
    this.value = '';
    this.dataset = {};
    const names = new Set();
    this.classList = {
      toggle: (name, show) => show ? names.add(name) : names.delete(name),
      remove: name => names.delete(name),
      contains: name => names.has(name),
    };
  }
  append(...items) { for (const item of items) this.insertBefore(item, null); }
  insertBefore(item, before) {
    const previous = item.parentElement;
    if (previous) previous.children.splice(previous.children.indexOf(item), 1);
    this.children.splice(before ? this.children.indexOf(before) : this.children.length, 0, item);
    item.parentElement = this;
  }
  setAttribute() {}
  addEventListener(event, cb) { this.listeners[event] = cb; }
  click() { this.listeners.click(); }
  requestVideoFrameCallback(cb) { this.nextFrame = cb; return 1; }
  cancelVideoFrameCallback() { this.nextFrame = null; }
}

const ids = ['status', 'access-code', 'connect', 'disconnect', 'previews', 'stage', 'tiles', 'fullscreen'];
const elements = Object.fromEntries(ids.map(id => [id, new Element()]));
const peers = [];
class Peer {
  constructor(config) {
    assert.equal(config.iceServers.length, 0);
    this.iceGatheringState = 'complete';
    peers.push(this);
  }
  addTransceiver(kind, {direction}) {
    assert.equal(kind, 'video');
    assert.equal(direction, 'recvonly');
    this.transceiver = {};
    return this.transceiver;
  }
  async createOffer() { return {type: 'offer', sdp: 'synthetic'}; }
  async setLocalDescription(description) { this.localDescription = description; }
  async setRemoteDescription(answer) { this.answer = answer; }
  close() {
    this.connectionState = 'closed';
    this.onconnectionstatechange?.();
  }
  addEventListener() {}
  removeEventListener() {}
  frame(feed, video) {
    this.ontrack({transceiver: this.transceiver, track: {id: feed, kind: 'video'}});
    video.nextFrame();
  }
}

const offers = [];
const timers = new Map();
let timerID = 0;
const document = {
  hidden: false,
  getElementById: id => elements[id],
  createElement: () => new Element(),
  querySelector: () => new Element(),
  addEventListener() {},
};
const token = value => Buffer.from(value.repeat(32)).toString('base64url');
const context = createContext({
  document, window: {isSecureContext: true, RTCPeerConnection: Peer, addEventListener() {}},
  RTCPeerConnection: Peer, HTMLVideoElement: Element, AbortController, TextDecoder,
  MediaStream: class { constructor(tracks) { this.tracks = tracks; } },
  setTimeout(cb, ms) { timers.set(++timerID, {cb, ms}); return timerID; },
  clearTimeout(id) { timers.delete(id); },
  async fetch(url, options) {
    assert.equal(url, '/v1/offer');
    assert.equal(options.mode, 'same-origin');
    assert.equal(options.credentials, 'omit');
    assert.equal(options.redirect, 'error');
    const body = JSON.parse(options.body);
    assert.equal(body.feeds.length, 1);
    assert.equal(options.headers['Content-Type'], 'application/json');
    offers.push(body.feeds[0]);
    if (options.headers.Authorization !== 'Bearer ' + token('a')) {
      return {ok: false, status: 401};
    }
    return new Response('{"answer":{"type":"answer","sdp":"synthetic"}}',
      {headers: {'Content-Type': 'application/json'}});
  },
});
runInContext(readFileSync(new URL('./lan-viewer.js', import.meta.url), 'utf8'), context);
const settle = () => new Promise(resolve => setImmediate(resolve));
const enter = code => { elements['access-code'].value = code; elements.connect.click(); };
const cell = feed => [...elements.stage.children, ...elements.tiles.children]
  .find(el => el.children[0].dataset.feed === feed);
const video = feed => cell(feed).children[0];
const tick = ms => {
  const due = [...timers].filter(([, timer]) => timer.ms === ms);
  for (const [id, timer] of due) { timers.delete(id); timer.cb(); }
};

assert.equal(peers.length, 0);
enter('z'.repeat(43)); // noncanonical trailing bits
assert.equal(offers.length, 0);
enter(token('b'));
await settle();
assert.match(elements.status.textContent, /Access rejected/);
assert.equal(peers[0].connectionState, 'closed');
assert.equal(elements['access-code'].value, '');
assert.equal(timers.size, 0);
enter(token('a'));
await settle();
assert.deepEqual(offers.at(-1), {id: 'ui', profile: 'primary'});
const uiPeer = peers.at(-1);
uiPeer.frame('ui', video('ui'));
assert(cell('ui').classList.contains('live'));
elements.previews.checked = true;
elements.previews.listeners.change();
await settle();
assert.deepEqual(offers.slice(-2), [{id: 'wide', profile: 'secondary'}, {id: 'narrow', profile: 'secondary'}]);
const narrow = peers.at(-1);
narrow.frame('narrow', video('narrow'));
const narrowMedia = video('narrow').srcObject;
cell('wide').click();
await settle();
assert.equal(video('narrow').srcObject, narrowMedia);
assert.equal(uiPeer.connectionState, 'closed');
const wide = peers.at(-1);
wide.frame('wide', video('wide'));
assert(cell('wide').classList.contains('live'));
tick(1500);
assert.match(elements.status.textContent, /waiting for fresh frames/);
assert(!cell('wide').classList.contains('live'));
video('narrow').nextFrame();
wide.connectionState = 'failed';
wide.onconnectionstatechange();
tick(500);
await settle();
assert.equal(video('narrow').srcObject, narrowMedia);
assert.notEqual(peers.at(-1), wide);
assert.deepEqual(offers.at(-1), {id: 'wide', profile: 'primary'});
elements.disconnect.click();
assert(peers.every(peer => peer.connectionState === 'closed'));
assert.equal(timers.size, 0);
assert.equal(elements['access-code'].value, '');
console.log('LAN_VIEWER_LIFECYCLE_PASS');
