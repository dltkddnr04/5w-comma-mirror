import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createContext, runInContext } from 'node:vm';

class Element {
  constructor(tagName = 'div') {
    this.tagName = tagName;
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
  click() { this.listeners.click?.(); }
  requestVideoFrameCallback(cb) { this.nextFrame = cb; return 1; }
  cancelVideoFrameCallback() { this.nextFrame = null; }
}

const ids = ['status', 'access-code', 'connect', 'disconnect', 'previews', 'stage', 'tiles', 'fullscreen'];
const elements = Object.fromEntries(ids.map(id => [id, new Element()]));
const peers = [];
let answerFeedOverride = null;
let answerMIDOverride = null;
let answerDirectionOverride = null;
class Peer {
  constructor(config) {
    assert.equal(config.iceServers.length, 0);
    this.iceGatheringState = 'complete';
    peers.push(this);
  }
  addTransceiver(kind, {direction}) {
    assert.equal(kind, 'video');
    assert.equal(direction, 'recvonly');
    const track = {id: `browser-track-${peers.length}`, kind: 'video'};
    this.transceiver = {mid: null, receiver: {track}};
    return this.transceiver;
  }
  async createOffer() { return {type: 'offer', sdp: 'synthetic'}; }
  async setLocalDescription(description) {
    this.localDescription = description;
    this.transceiver.mid = '0';
  }
  async setRemoteDescription(answer) {
    this.answer = answer;
    this.connectionState = 'connected';
    this.onconnectionstatechange?.();
  }
  close() {
    this.connectionState = 'closed';
    this.onconnectionstatechange?.();
  }
  addEventListener() {}
  removeEventListener() {}
  frame(video, overrides = {}) {
    this.ontrack({transceiver: this.transceiver, receiver: this.transceiver.receiver,
      track: this.transceiver.receiver.track, ...overrides});
    video.nextFrame?.();
  }
}

let roadAllowed = true;
const offers = [];
const pairings = [];
const timers = new Map();
let timerID = 0;
const document = {
  hidden: false,
  getElementById: id => elements[id],
  createElement: name => new Element(name),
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
    assert.equal(options.mode, 'same-origin');
    assert.equal(options.credentials, 'omit');
    assert.equal(options.redirect, 'error');
    if (url === '/v1/pair') {
      assert.equal(options.headers['Content-Type'], 'application/json');
      assert.equal(options.headers.Authorization, undefined);
      const request = JSON.parse(options.body);
      assert.deepEqual(Object.keys(request).sort(), ['client_type', 'pin', 'schema']);
      assert.equal(request.client_type, 'browser');
      pairings.push(request.pin);
      if (request.pin !== '48279163') return {ok: false, status: 401};
      return new Response(JSON.stringify({schema: 1, device_id: 'A'.repeat(22), credential: token('a'), client_type: 'browser'}),
        {headers: {'Content-Type': 'application/json'}});
    }
    assert.equal(url, '/v1/offer');
    const body = JSON.parse(options.body);
    assert.equal(body.feeds.length, 1);
    assert.equal(options.headers['Content-Type'], 'application/json');
    offers.push(body.feeds[0]);
    if (options.headers.Authorization !== 'Bearer ' + token('a')) {
      return {ok: false, status: 401};
    }
    const requestedFeed = body.feeds[0].id;
    if (!roadAllowed && requestedFeed !== "ui") return {ok: false, status: 403};
    const answerFeed = answerFeedOverride || requestedFeed;
    const answerMID = answerMIDOverride || '0';
    const answerDirection = answerDirectionOverride || 'sendonly';
    answerFeedOverride = null;
    answerMIDOverride = null;
    answerDirectionOverride = null;
    const sdp = 'v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 102\r\na=mid:' + answerMID +
      '\r\na=' + answerDirection + '\r\na=msid:comma-mirror ' + answerFeed + '\r\n';
    return new Response(JSON.stringify({answer: {type: 'answer', sdp}}),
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
enter('4827-9162');
assert.equal(offers.length, 0);
await settle();
assert.match(elements.status.textContent, /PIN expired, already used, or rejected/);
assert.equal(peers.length, 0);
assert.equal(elements['access-code'].value, '');
assert.equal(timers.size, 0);
enter('4827-9163');
await settle();
assert.deepEqual(pairings.slice(0, 2), ['48279162', '48279163']);
assert.deepEqual(offers.at(-1), {id: 'ui', profile: 'primary'});
const uiPeer = peers.at(-1);
assert.equal(uiPeer.answer.type, 'answer');
assert.notEqual(uiPeer.transceiver.receiver.track.id, 'ui');
uiPeer.frame(video('ui'));
assert(cell('ui').classList.contains('live'));
const permittedUIMedia = video('ui').srcObject;
roadAllowed = false;
elements.previews.checked = true;
elements.previews.listeners.change();
await settle();
for (const feed of ['wide', 'narrow']) {
  assert.match(cell(feed).children[1].textContent, /Feed access denied/);
  assert.equal(video(feed).srcObject, null);
}
assert.equal(video('ui').srcObject, permittedUIMedia);
assert.notEqual(uiPeer.connectionState, 'closed');
const deniedOfferCount = offers.length;
tick(500);
await settle();
assert.equal(offers.length, deniedOfferCount);
elements.previews.checked = false;
elements.previews.listeners.change();
roadAllowed = true;
elements.previews.checked = true;
elements.previews.listeners.change();
await settle();
assert.deepEqual(offers.slice(-2), [{id: 'wide', profile: 'secondary'}, {id: 'narrow', profile: 'secondary'}]);
const wide = peers.at(-2);
const narrow = peers.at(-1);
wide.frame(video('wide'));
narrow.frame(video('narrow'));
const uiMedia = video('ui').srcObject;
const narrowMedia = video('narrow').srcObject;
const offerCount = offers.length;
assert.equal(cell('wide').tagName, 'div');
assert.equal(cell('narrow').tagName, 'div');
cell('wide').click();
cell('narrow').click();
await settle();
assert.equal(elements.stage.children[0], cell('ui'));
assert.equal(video('ui').srcObject, uiMedia);
assert.equal(video('narrow').srcObject, narrowMedia);
assert.notEqual(uiPeer.connectionState, 'closed');
assert.equal(offers.length, offerCount);
assert(offers.every(offer => offer.profile === (offer.id === 'ui' ? 'primary' : 'secondary')));
tick(1500);
assert(!cell('wide').classList.contains('live'));
video('ui').nextFrame();
video('narrow').nextFrame();
wide.connectionState = 'failed';
wide.onconnectionstatechange();
tick(500);
await settle();
assert.equal(video('ui').srcObject, uiMedia);
assert.equal(video('narrow').srcObject, narrowMedia);
assert.notEqual(peers.at(-1), wide);
assert.deepEqual(offers.at(-1), {id: 'wide', profile: 'secondary'});
elements.disconnect.click();
assert(peers.every(peer => peer.connectionState === 'closed'));
assert.equal(timers.size, 0);
assert.equal(elements['access-code'].value, '');

// An authenticated answer must bind this peer's single m-line to the
// requested feed. A different MSID is rejected before remote-description use.
elements.previews.checked = false;
answerFeedOverride = 'narrow';
enter('4827-9163');
await settle();
const crossFeedPeer = peers.at(-1);
assert.equal(crossFeedPeer.answer, undefined);
assert.equal(crossFeedPeer.connectionState, 'closed');
assert.match(elements.status.textContent, /identity could not be verified/);
assert.equal(video('ui').srcObject, null);

// A stale peer event and a track event from an unexpected transceiver cannot
// attach media to the fixed main feed.
elements.disconnect.click();
enter('4827-9163');
await settle();
const activePeer = peers.at(-1);
const activeVideo = video('ui');
crossFeedPeer.frame(activeVideo);
assert.equal(activeVideo.srcObject, null);
activePeer.frame(activeVideo, {transceiver: {mid: '1', receiver: activePeer.transceiver.receiver}});
assert.equal(activeVideo.srcObject, null);
assert.equal(activePeer.connectionState, 'closed');
assert.match(elements.status.textContent, /Unexpected video track rejected/);

elements.disconnect.click();
enter('4827-9163');
await settle();
const receiverMismatchPeer = peers.at(-1);
const receiverMismatchVideo = video('ui');
const foreignReceiverTrack = {id: 'unmatched-browser-track', kind: 'video'};
receiverMismatchPeer.frame(receiverMismatchVideo, {
  receiver: {track: foreignReceiverTrack}, track: foreignReceiverTrack,
});
assert.equal(receiverMismatchVideo.srcObject, null);
assert.equal(receiverMismatchPeer.connectionState, 'closed');
assert.match(elements.status.textContent, /Unexpected video track rejected/);

elements.disconnect.click();
answerMIDOverride = '9';
enter('4827-9163');
await settle();
assert.equal(peers.at(-1).answer, undefined);
assert.equal(peers.at(-1).connectionState, 'closed');
assert.match(elements.status.textContent, /identity could not be verified/);

elements.disconnect.click();
answerDirectionOverride = 'recvonly';
enter('4827-9163');
await settle();
assert.equal(peers.at(-1).answer, undefined);
assert.equal(peers.at(-1).connectionState, 'closed');
assert.match(elements.status.textContent, /identity could not be verified/);
assert.equal(timers.size, 0);
console.log('LAN_VIEWER_LIFECYCLE_PASS');
