(() => {
  'use strict';
  const feeds = ['ui', 'wide', 'narrow', 'driver'];
  const names = { ui: 'Comma UI', wide: 'Wide Road', narrow: 'Narrow Road', driver: 'Driver Monitoring' };
  const status = document.getElementById('status');
  const stage = document.getElementById('stage');
  const tiles = document.getElementById('tiles');
  const root = document.querySelector('.shell');
  let primary = 'ui';
  let pc = null;
  let epoch = 0;
  let reconnectTimer = null;
  let signalingRequest = null;
  const videoByFeed = new Map();
  const activeFeeds = ['ui', 'wide', 'narrow'];

  function updateLayout() {
    stage.replaceChildren();
    tiles.replaceChildren();
    videoByFeed.clear();
    const ordered = [primary, ...feeds.filter(id => id !== primary)];
    for (const [index, id] of ordered.entries()) {
      const cell = document.createElement(index === 0 ? 'div' : 'button');
      cell.className = index === 0 ? 'feed' : 'feed tile';
      cell.setAttribute('aria-label', names[id]);
      if (index > 0) {
        cell.type = 'button';
        cell.disabled = id === 'driver';
        cell.addEventListener('click', () => selectPrimary(id));
      }
      const video = document.createElement('video');
      video.dataset.feed = id;
      video.autoplay = true;
      video.playsInline = true;
      video.muted = true;
      const label = document.createElement('span');
      label.className = 'label';
      label.textContent = id === 'driver' ? 'Driver Monitoring · consent required' : names[id];
      cell.append(video, label);
      (index === 0 ? stage : tiles).append(cell);
      videoByFeed.set(id, video);
    }
  }

  async function connect() {
    const current = ++epoch;
    clearTimeout(reconnectTimer);
    signalingRequest?.abort();
    if (pc) pc.close();
    status.textContent = 'Connecting…';
    updateLayout();
    const next = new RTCPeerConnection({ iceServers: [] });
    pc = next;
    const feedByTransceiver = new Map();
    for (const id of activeFeeds) {
      feedByTransceiver.set(next.addTransceiver('video', { direction: 'recvonly' }), id);
    }
    next.ontrack = event => {
      const id = feedByTransceiver.get(event.transceiver);
      if (!id) return;
      const video = videoByFeed.get(id);
      if (!video || current !== epoch) return;
      // The server shares a stream ID across its tracks. Each tile must
      // render only its own track even when the signaled stream has several.
      video.srcObject = new MediaStream([event.track]);
      if ('requestVideoFrameCallback' in video) {
        let expiry;
        const presented = () => {
          if (current !== epoch) return;
          video.style.visibility = '';
          if (id === primary) status.textContent = 'Receiving video';
          clearTimeout(expiry);
          expiry = setTimeout(() => {
            if (current !== epoch) return;
            video.style.visibility = 'hidden';
            if (id === primary && next.connectionState === 'connected') {
              status.textContent = 'Waiting for fresh frames';
            }
          }, 1500);
          video.requestVideoFrameCallback(presented);
        };
        video.requestVideoFrameCallback(presented);
      }
    };
    next.onconnectionstatechange = () => {
      if (current !== epoch) return;
      if (next.connectionState === 'connected') status.textContent = 'Connected, waiting for video';
      else if (next.connectionState === 'disconnected' || next.connectionState === 'failed' || next.connectionState === 'closed') {
        for (const video of videoByFeed.values()) video.style.visibility = 'hidden';
        status.textContent = 'Connection lost, reconnecting…';
        if (next.connectionState !== 'closed') reconnectTimer = setTimeout(connect, 1500);
      }
    };
    try {
      await next.setLocalDescription(await next.createOffer());
      await new Promise((resolve, reject) => {
        if (next.iceGatheringState === 'complete') return resolve();
        const timeout = setTimeout(() => reject(new Error('ICE gathering timed out')), 5000);
        next.addEventListener('icegatheringstatechange', () => {
          if (next.iceGatheringState === 'complete') { clearTimeout(timeout); resolve(); }
        }, { once: false });
      });
      if (current !== epoch) return;
      const requestFeeds = activeFeeds.map(id => ({ id, profile: id === primary ? 'primary' : 'secondary' }));
      const request = new AbortController();
      signalingRequest = request;
      const timeout = setTimeout(() => request.abort(), 8000);
      try {
        const response = await fetch('/v1/offer', { method: 'POST', signal: request.signal, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ offer: next.localDescription, feeds: requestFeeds }) });
        if (!response.ok) throw new Error(`Signaling failed (${response.status})`);
        const answer = await response.json();
        if (current === epoch) await next.setRemoteDescription(answer.answer);
      } finally {
        clearTimeout(timeout);
        if (signalingRequest === request) signalingRequest = null;
      }
    } catch (error) {
      if (current !== epoch) return;
      status.textContent = error.message || 'Connection failed';
      next.close();
      reconnectTimer = setTimeout(connect, 2500);
    }
  }

  function selectPrimary(id) {
    if (!activeFeeds.includes(id) || id === primary) return;
    primary = id;
    connect();
  }
  document.getElementById('retry').addEventListener('click', connect);
  document.getElementById('multiview').addEventListener('click', () => root.classList.remove('fullscreen'));
  document.getElementById('fullscreen').addEventListener('click', () => root.classList.toggle('fullscreen'));
  document.addEventListener('fullscreenchange', () => document.getElementById('fullscreen').setAttribute('aria-pressed', String(Boolean(document.fullscreenElement))));
  updateLayout();
  connect();
})();
