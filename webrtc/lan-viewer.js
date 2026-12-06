(() => {
  'use strict';
  const feeds = { ui: 'Comma UI', wide: 'Wide Road', narrow: 'Narrow Road' };
  const $ = id => document.getElementById(id);
  const slots = new Map();
  const pinInput = $('access-code');
  const primaryFeed = 'ui';
  let token = '';
  let focus = false;
  const maxAnswerBytes = 256 * 1024;
  const freshnessMs = 1500;

  for (const [id, label] of Object.entries(feeds)) {
    const cell = document.createElement('div');
    const video = document.createElement('video');
    const caption = document.createElement('span');
    const state = document.createElement('span');
    cell.className = id === primaryFeed ? 'feed' : 'feed tile';
    video.setAttribute('aria-label', label);
    video.dataset.feed = id;
    video.autoplay = true;
    video.muted = true;
    video.playsInline = true;
    caption.className = 'label';
    caption.textContent = label;
    state.className = 'empty';
    cell.append(video, state, caption);
    $(id === primaryFeed ? 'stage' : 'tiles').append(cell);
    slots.set(id, {id, cell, video, state, failures: 0});
  }

  function status(slot, text, live = false) {
    slot.state.textContent = text;
    slot.cell.classList.toggle('live', live);
    if (slot.id === primaryFeed && token) $('status').textContent = text;
  }

  function stopAttempt(slot) {
    const attempt = slot.attempt;
    slot.attempt = null;
    clearTimeout(slot.retry);
    slot.retry = null;
    if (attempt) {
      attempt.abort.abort();
      clearTimeout(attempt.expiry);
      if (attempt.frameCallback !== undefined) slot.video.cancelVideoFrameCallback(attempt.frameCallback);
      attempt.peer.close();
    }
    slot.video.srcObject = null;
    slot.cell.classList.remove('live');
  }

  function disconnect(message) {
    token = '';
    pinInput.value = '';
    $('connect').disabled = false;
    $('disconnect').disabled = true;
    for (const slot of slots.values()) {
      stopAttempt(slot);
      slot.failures = 0;
      status(slot, slot.id === primaryFeed ? 'Not connected' : 'Preview off');
    }
    $('status').textContent = message;
  }

  function desiredProfile(id) {
    if (!token || document.hidden) return null;
    return id === primaryFeed ? 'primary' : ($('previews').checked && !focus ? 'secondary' : null);
  }

  function reconcile() {
    for (const [id, slot] of slots) {
      const profile = desiredProfile(id);
      if (profile !== slot.profile) {
        stopAttempt(slot);
        slot.profile = profile;
        slot.failures = 0;
      }
      if (!profile) status(slot, id === primaryFeed ? 'Not connected' : 'Preview off');
    }
    for (const slot of slots.values()) {
      if (slot.profile && !slot.attempt && !slot.retry && slot.failures < 4) void open(slot);
    }
    if (token) $('status').textContent = slots.get(primaryFeed).state.textContent;
  }

  function retry(slot, attempt) {
    if (slot.attempt !== attempt) return;
    stopAttempt(slot);
    const delay = 500 * 2 ** slot.failures++;
    if (slot.failures >= 4) {
      status(slot, 'Feed unavailable · reconnect manually');
      return;
    }
    status(slot, 'Connection lost · retrying');
    slot.retry = setTimeout(() => {
      slot.retry = null;
      if (desiredProfile(slot.id) === slot.profile) void open(slot);
    }, delay);
  }

  function gather(peer, signal) {
    return new Promise((resolve, reject) => {
      const finish = (error) => {
        clearTimeout(timer);
        peer.removeEventListener('icegatheringstatechange', ready);
        signal.removeEventListener('abort', abort);
        if (error) reject(error); else resolve();
      };
      const ready = () => { if (peer.iceGatheringState === 'complete') finish(); };
      const abort = () => finish(new Error('Cancelled'));
      const timer = setTimeout(abort, 5000);
      peer.addEventListener('icegatheringstatechange', ready);
      signal.addEventListener('abort', abort, {once: true});
      if (signal.aborted) abort(); else ready();
    });
  }

  async function readAnswer(response) {
    if ((response.headers.get('Content-Type') || '').split(';', 1)[0].trim().toLowerCase() !== 'application/json') {
      throw new Error('Invalid response');
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let size = 0;
    let json = '';
    try {
      for (;;) {
        const {value, done} = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > maxAnswerBytes) throw new Error('Response too large');
        json += decoder.decode(value, {stream: true});
      }
      const answer = JSON.parse(json + decoder.decode()).answer;
      if (answer?.type !== 'answer' || typeof answer.sdp !== 'string') throw new Error('Invalid answer');
      return answer;
    } finally {
      await reader.cancel();
    }
  }

  async function readPairing(response) {
    if ((response.headers.get('Content-Type') || '').split(';', 1)[0].trim().toLowerCase() !== 'application/json') {
      throw new Error('Invalid pairing response');
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let size = 0;
    let json = '';
    try {
      for (;;) {
        const {value, done} = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > 1024) throw new Error('Pairing response too large');
        json += decoder.decode(value, {stream: true});
      }
      const value = JSON.parse(json + decoder.decode());
      if (!value || Object.keys(value).sort().join(',') !== 'client_type,credential,device_id,schema' ||
          value.schema !== 1 || typeof value.device_id !== 'string' ||
          !/^[A-Za-z0-9_-]{21}[AQgw]$/.test(value.device_id) || typeof value.credential !== 'string' ||
          !/^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/.test(value.credential) || value.client_type !== 'browser') {
        throw new Error('Invalid pairing response');
      }
      return value;
    } finally {
      await reader.cancel();
    }
  }

  function answerBindsFeed(sdp, expectedMid, feed) {
    if (typeof sdp !== 'string' || typeof expectedMid !== 'string' ||
        !['ui', 'wide', 'narrow'].includes(feed)) return false;
    const sections = [];
    let section = null;
    for (const line of sdp.split(/\r?\n/)) {
      if (line.startsWith('m=')) {
        const fields = line.slice(2).split(/\s+/);
        section = {kind: fields[0], port: Number.parseInt(fields[1]?.split('/', 1)[0], 10), lines: []};
        sections.push(section);
      } else if (section) {
        section.lines.push(line);
      }
    }
    const videos = sections.filter(item => item.kind === 'video');
    if (videos.length !== 1) return false;
    const video = videos[0];
    const mids = video.lines.filter(line => line.startsWith('a=mid:'));
    const directions = video.lines.filter(line =>
      ['a=sendrecv', 'a=sendonly', 'a=recvonly', 'a=inactive'].includes(line));
    const msids = video.lines.filter(line => line.startsWith('a=msid:'));
    return video.port > 0 && mids.length === 1 && mids[0] === `a=mid:${expectedMid}` &&
      directions.length === 1 && directions[0] === 'a=sendonly' && msids.length === 1 &&
      msids[0] === `a=msid:comma-mirror ${feed}`;
  }

  function rejectFeedAttempt(slot, attempt, message) {
    if (slot.attempt !== attempt) return;
    stopAttempt(slot);
    slot.failures = 4;
    status(slot, message);
  }

  async function open(slot) {
    let peer;
    try {
      peer = new RTCPeerConnection({iceServers: []});
    } catch {
      slot.failures = 4;
      status(slot, 'Browser could not open this feed');
      return;
    }
    const attempt = {peer, abort: new AbortController()};
    slot.attempt = attempt;
    status(slot, 'Connecting…');
    const active = () => slot.attempt === attempt;
    try {
      const rx = peer.addTransceiver('video', {direction: 'recvonly'});
      peer.ontrack = event => {
        if (!active()) return;
        // A receiver-side track id is generated by the browser. Bind through
        // this offer's exact receiver/transceiver and the authenticated answer
        // MSID instead of comparing that implementation-specific id to our feed id.
        if (event.transceiver !== rx || event.track !== rx.receiver.track ||
            event.track.kind !== 'video') {
          rejectFeedAttempt(slot, attempt, 'Unexpected video track rejected');
          return;
        }
        slot.video.srcObject = new MediaStream([event.track]);
        const presented = () => {
          if (!active()) return;
          slot.failures = 0;
          attempt.hasFrame = true;
          status(slot, 'Receiving video', true);
          clearTimeout(attempt.expiry);
          attempt.expiry = setTimeout(() => {
            if (active()) status(slot, 'Feed unavailable · waiting for fresh frames');
          }, freshnessMs);
          attempt.frameCallback = slot.video.requestVideoFrameCallback(presented);
        };
        attempt.frameCallback = slot.video.requestVideoFrameCallback(presented);
      };
      peer.onconnectionstatechange = () => {
        if (!active()) return;
        if (peer.connectionState === 'connected' && !attempt.hasFrame) {
          clearTimeout(attempt.expiry);
          status(slot, 'Waiting for video');
          attempt.expiry = setTimeout(() => {
            if (active()) status(slot, 'Feed unavailable · waiting for fresh frames');
          }, freshnessMs);
        } else if (['disconnected', 'failed', 'closed'].includes(peer.connectionState)) {
          retry(slot, attempt);
        }
      };
      await peer.setLocalDescription(await peer.createOffer());
      await gather(peer, attempt.abort.signal);
      if (!active()) return;
      const timeout = setTimeout(() => attempt.abort.abort(), 8000);
      try {
        const response = await fetch('/v1/offer', {
          method: 'POST', mode: 'same-origin', credentials: 'omit', redirect: 'error',
          cache: 'no-store', referrerPolicy: 'no-referrer', signal: attempt.abort.signal,
          headers: {'Content-Type': 'application/json', Authorization: 'Bearer ' + token},
          body: JSON.stringify({offer: peer.localDescription, feeds: [{id: slot.id, profile: slot.profile}]})
        });
        if (!active()) return;
        if (response.status === 401) {
          disconnect('Access rejected · enter the current sender code');
          return;
        }
        if (response.status === 403) {
          rejectFeedAttempt(slot, attempt, 'Feed access denied · check sender permissions');
          return;
        }
        if (!response.ok) throw new Error('Offer rejected');
        const answer = await readAnswer(response);
        if (active()) {
          if (!answerBindsFeed(answer.sdp, rx.mid, slot.id)) {
            rejectFeedAttempt(slot, attempt, 'Sender feed identity could not be verified');
            return;
          }
          await peer.setRemoteDescription(answer);
        }
      } finally {
        clearTimeout(timeout);
      }
    } catch {
      retry(slot, attempt);
    }
  }

  $('connect').addEventListener('click', async () => {
    const supplied = pinInput.value;
    disconnect("Enter the sender's pairing PIN");
    if (!window.isSecureContext || !window.RTCPeerConnection ||
        !('requestVideoFrameCallback' in HTMLVideoElement.prototype)) {
      $('status').textContent = 'This viewer requires trusted HTTPS and a compatible browser';
    } else if (!/^[0-9]{4}-?[0-9]{4}$/.test(supplied)) {
      $('status').textContent = 'Enter the eight-digit pairing PIN';
    } else {
      const pin = supplied.replace('-', '');
      $('connect').disabled = true;
      $('status').textContent = 'Pairing over verified HTTPS…';
      const abort = new AbortController();
      const timeout = setTimeout(() => abort.abort(), 5000);
      try {
        const response = await fetch('/v1/pair', {
          method: 'POST', mode: 'same-origin', credentials: 'omit', redirect: 'error',
          cache: 'no-store', referrerPolicy: 'no-referrer', signal: abort.signal,
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({schema: 1, pin, client_type: 'browser'})
        });
        if (response.status === 401 || response.status === 403) {
          $('status').textContent = 'PIN expired, already used, or rejected';
        } else if (!response.ok) {
          $('status').textContent = 'Sender pairing is unavailable';
        } else {
          const enrolled = await readPairing(response);
          token = enrolled.credential;
          $('disconnect').disabled = false;
          reconcile();
        }
      } catch {
        $('status').textContent = 'Pairing failed; verify sender trust and try again';
      } finally {
        clearTimeout(timeout);
        pinInput.value = '';
        if (!token) $('connect').disabled = false;
      }
    }
  });
  pinInput.addEventListener('keydown', event => {
    if (event.key === 'Enter') $('connect').click();
  });
  $('previews').addEventListener('change', reconcile);
  $('disconnect').addEventListener('click', () => disconnect('Disconnected'));
  $('fullscreen').addEventListener('click', () => {
    focus = !focus;
    document.querySelector('.shell').classList.toggle('fullscreen', focus);
    $('fullscreen').setAttribute('aria-pressed', String(focus));
    reconcile();
  });
  document.addEventListener('visibilitychange', reconcile);
  window.addEventListener('pagehide', () => disconnect('Disconnected'));
  reconcile();
})();
