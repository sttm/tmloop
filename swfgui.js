'use strict';

const byId = id => document.getElementById(id);
const session = new URL(location.href).searchParams.get('session') || '';
const validSession = /^run-[a-z0-9_]{8}$/.test(session);
const base = decodeURIComponent(new URL('.', document.baseURI).pathname);
const mailbox = base + '.swfgui/' + session + '/';
const native = (operation, path, value) => prompt(
  'jsc\n' + operation + '\n' + path + (value === undefined ? '' : '\n' + value)
);
const wait = duration => new Promise(resolve => setTimeout(resolve, duration));
const whenVisible = () => new Promise(resolve => {
  const resume = () => {
    if (document.hidden) return;
    document.removeEventListener('visibilitychange', resume);
    resolve();
  };
  document.addEventListener('visibilitychange', resume);
  resume();
});
const coverCache = new Map();
let items = [], focus = 0, opened = null, state = {};
let sequence = 0, controls = Promise.resolve(), closed = false, busy = 0;
let feedbackTimer;
let pendingSpeed = null, speedTimer, speedSending = false, speedDragging = false, statePoll;
let sortMode = 'number', page = 'library', viewMode = 'coverflow', coverObserver;
let downloadRaw = '', standaloneDownload, registeringDownload = false, submittingDownload = false;
let shownDownload;
const downloadState = () => standaloneDownload || state.download;
let snapshotRaw = '', touch = null, mouseDrag = null, lastSwipe = 0, cardsSignature = null;
const browserTrace = [];

function traceBrowser(message) {
  if (browserTrace.length >= 100) browserTrace.shift();
  browserTrace.push(new Date().toISOString() + ' ' + message);
}

function notify(message, persistent = false) {
  const output = byId('feedback');
  clearTimeout(feedbackTimer);
  output.textContent = message;
  output.hidden = !message;
  if (message && !persistent) feedbackTimer = setTimeout(() => { output.hidden = true; }, 4500);
}
function write(path, content) {
  if (String(native('writeFile', path, content)) !== '0') {
    throw new Error('Unable to send the command to a-Shell. Restart tmloop.');
  }
}
function readAudioBytes(path, sample = false, limit = Infinity) {
  const encoded = native('readFileBase64', (sample ? mailbox : base) + path);
  if (!encoded || encoded.length > Math.ceil(limit / 3) * 4) throw new Error('Invalid audio data size.');
  let bytes;
  if (typeof Uint8Array.fromBase64 === 'function') {
    bytes = Uint8Array.fromBase64(encoded);
  } else {
    const binary = atob(encoded);
    bytes = new Uint8Array(binary.length);
    for (let i = 0; i < bytes.length; i++) bytes[i] = binary.charCodeAt(i);
  }
  if (!bytes.length || bytes.length > limit) throw new Error('Invalid audio data size.');
  return bytes;
}
function submit(payload) {
  const id = Date.now().toString(36) + '-' + (++sequence).toString(36);
  const request = mailbox + 'request/' + id;
  try {
    write(request + '.json', JSON.stringify(payload));
    write(request + '.ready', 'ready');
  } catch (error) {
    traceBrowser(`request ${id} ${payload.action} write failed`);
    throw error;
  }
  traceBrowser(`request ${id} ${payload.action} sent`);
  return id;
}
async function request(payload) {
  const id = submit(payload);
  const result = mailbox + 'response/' + id + '.json';
  for (let elapsed = 0; elapsed < 30000; elapsed += 100) {
    if (document.hidden && !closed) await whenVisible();
    if (closed) return;
    const raw = native('readFile', result);
    if (raw?.startsWith('{')) {
      const reply = JSON.parse(raw);
      native('delete', result);
      traceBrowser(`response ${id} ${payload.action} ok=${reply.ok === true}`);
      if (!reply.ok) throw new Error(reply.error);
      return reply;
    }
    await wait(100);
  }
  traceBrowser(`request ${id} ${payload.action} timed out`);
  throw new Error('The a-Shell player did not respond.');
}
function send(payload, onDone) {
  if (closed || !validSession) return Promise.resolve();
  const work = controls.then(async () => {
    if (closed) return;
    await request(payload);
    readState();
    return onDone?.();
  });
  controls = work.catch(error => { notify(error.message); });
  return controls;
}
const analyzer = createLoopAnalyzer({
  request, read: path => native('readFile', base + path),
  readBytes: readAudioBytes,
  update: (item, track) => {
    const currentItem = items.find(entry => entry.key === item.key);
    const currentTrack = currentItem?.tracks.find(entry => entry.id === track.id);
    if (currentTrack) currentTrack.analysis = track.analysis;
    if (opened === item.key) {
      updateTrackAnalysis(track);
      if (sortMode !== 'number') applyTrackOrder(currentItem || item);
    }
    if (state.key === item.key && state.track?.id === track.id) {
      state.track.analysis = track.analysis;
      drawNowFile();
    }
  },
  status: message => {
    const item = items.find(item => item.key === opened);
    byId('track-count').textContent = [item?.tracks.length, message].filter(Boolean).join(' · ');
  }
});

const renderer = createLoopRenderer({
  request: async payload => {
    const result = await request(payload);
    if (result?.applied) readState();
    return result;
  },
  read: path => native('readFile', base + path),
  readBytes: readAudioBytes,
  writeBytes: (path, value) => {
    if (String(native('writeFileBase64', mailbox + path, value)) !== '0') {
      throw new Error('Unable to pass the rendered loop to a-Shell.');
    }
  },
  showStatus: message => { byId('dsp-status').textContent = message; },
  onBusy: busy => analyzer.hold(busy),
  current: () => state,
});

function urlForCover(cover) { return '.swfgui/covers/' + encodeURIComponent(cover); }
function showCover(image, cover) {
  if (!cover) {
    image.hidden = true;
    image.classList.remove('loaded');
    image.removeAttribute('src');
    delete image.dataset.cover;
    return;
  }
  if (image.dataset.cover === cover && (!image.hidden || document.hidden)) return;
  image.dataset.cover = cover;
  image.hidden = false;
  image.classList.remove('loaded');
  image.onload = () => image.classList.add('loaded');

  const fail = () => {
    image.classList.remove('loaded');
    image.hidden = true;
  };
  const cached = coverCache.get(cover);
  image.onerror = () => {
    if (cached || !validSession || document.hidden) { fail(); return; }
    const data = native('readFileBase64', base + '.swfgui/covers/' + cover);
    const format = cover.endsWith('.jpg') ? 'jpeg' : cover.split('.').pop();
    if (!data || !/^[a-zA-Z0-9+/=\s]+$/.test(data)) { fail(); return; }
    if (coverCache.size >= 6) coverCache.delete(coverCache.keys().next().value);
    const source = 'data:image/' + format + ';base64,' + data;
    coverCache.set(cover, source);
    image.onerror = () => { coverCache.delete(cover); fail(); };
    image.src = source;
  };
  image.src = cached || urlForCover(cover);
}
function time(seconds) {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds)) return '—';
  const hundredths = Math.round(seconds * 100);
  const minutes = Math.floor(hundredths / 6000);
  return minutes + ':' + (Math.floor(hundredths / 100) % 60).toString().padStart(2, '0')
    + '.' + (hundredths % 100).toString().padStart(2, '0');
}
function size(bytes) {
  return new Intl.NumberFormat('en', { maximumFractionDigits: 1 }).format(bytes / 1048576) + ' MB';
}
function renderLibraryList() {
  coverObserver?.disconnect();
  const list = byId('looper-list');
  list.replaceChildren();
  if (typeof IntersectionObserver === 'function') {
    coverObserver = new IntersectionObserver((entries, observer) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        showCover(entry.target.querySelector('img'), entry.target.dataset.file);
        observer.unobserve(entry.target);
      }
    });
  }
  items.forEach((item, index) => {
    const row = document.createElement('li');
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'looper-row';
    button.dataset.key = item.key;
    button.setAttribute('aria-current', String(item.key === opened));
    const thumb = document.createElement('span');
    thumb.className = 'looper-thumb';
    const image = document.createElement('img');
    image.alt = '';
    image.hidden = true;
    thumb.append(image);
    const title = document.createElement('span');
    title.className = 'looper-title';
    title.textContent = item.title;
    const meta = document.createElement('span');
    meta.className = 'looper-meta';
    meta.textContent = [item.format || 'SWF', item.tracks.length].join(' · ');
    button.append(thumb, title, meta);
    button.onclick = () => { moveTo(index); openItem(); };
    row.append(button);
    list.append(row);
    if (!item.cover) return;
    thumb.dataset.file = item.cover;
    if (coverObserver) coverObserver.observe(thumb);
    else showCover(image, item.cover);
  });
}

function setPage(nextPage) {
  const wasTablist = page === 'tablist';
  page = nextPage;
  for (const button of document.querySelectorAll('[data-page]')) {
    const current = button.dataset.page === page;
    byId(button.getAttribute('aria-controls')).hidden = !current;
    if (current) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  }
  if (page === 'tablist') {
    if (!wasTablist) analyzer.suspend();
    readVisibleState();
  } else if (wasTablist && !state.tablistOpen && !document.hidden) {
    analyzer.resume();
  }
}

function setView(mode) {
  viewMode = mode;
  byId('coverflow-view').hidden = mode !== 'coverflow';
  byId('looper-list').hidden = mode !== 'list';
  for (const button of document.querySelectorAll('[data-view]')) {
    button.setAttribute('aria-pressed', String(button.dataset.view === mode));
  }
  if (mode === 'list') renderLibraryList();
}

function renderDownload(previousJob) {
  const job = downloadState();
  const status = byId('download-status');
  status.textContent = job?.message || '';
  status.dataset.status = job?.status || '';
  byId('download-submit').disabled = !validSession || closed || submittingDownload ||
    job?.status === 'working' || job?.status === 'saved';
  byId('download-open').hidden = job?.status !== 'done' || !items.some(item => item.filename === job.filename);
  const log = byId('download-log');
  const field = byId('download-log-text');
  log.hidden = !job?.log?.length;
  const reveal = page === 'tablist' && !log.hidden && shownDownload !== job.id;
  const follow = field.scrollHeight - field.scrollTop - field.clientHeight < 16;
  const output = job?.log?.join('\n') || '';
  if (field.value !== output) field.value = output;
  if (reveal) {
    shownDownload = job.id;
    log.open = true;
    log.scrollIntoView({block: 'nearest'});
  }
  if (reveal || follow) field.scrollTop = field.scrollHeight;
  if (job?.status === 'error' && previousJob?.status !== 'error') log.open = true;
}

function readDownload() {
  if (!validSession || closed || document.hidden || page !== 'tablist') return;
  const raw = native('readFile', mailbox + 'download.json');
  if (raw !== downloadRaw && raw?.startsWith('{')) {
    const previous = downloadState();
    standaloneDownload = JSON.parse(raw);
    downloadRaw = raw;
    if (previous?.status !== standaloneDownload.status) traceBrowser('download status ' + standaloneDownload.status);
    renderDownload(previous);
  }
  const job = downloadState();
  if (job?.status === 'saved' && !registeringDownload) {
    registeringDownload = true;
    request({action: 'download-register', filename: job.filename})
      .then(readVisibleState)
      .catch(error => notify(error.message))
      .finally(() => { registeringDownload = false; });
  }
}

function createCards() {
  const signature = JSON.stringify(items.map(item => [item.key, item.title, item.artist]));
  if (signature === cardsSignature) return;
  cardsSignature = signature;
  byId('flow-cards').replaceChildren();
  items.forEach((item, index) => {
    const card = document.createElement('button');
    card.type = 'button';
    card.className = 'flow-card';
    card.setAttribute('aria-label', item.title);
    const cover = document.createElement('div');
    cover.className = 'cover ' + ['a', 'b', 'c'][index % 3];
    const image = document.createElement('img');
    image.alt = '';
    image.decoding = 'async';
    image.hidden = true;
    cover.append(image);
    const title = document.createElement('p');
    title.textContent = item.title;
    const artist = document.createElement('small');
    artist.textContent = item.artist;
    card.append(cover, title, artist);
    card.onclick = () => {
      if (Date.now() - lastSwipe < 260) return;
      if (index === focus) openItem();
      else moveTo(index);
    };
    byId('flow-cards').append(card);
  });
}
function moveTo(index) {
  const count = items.length;
  focus = count ? ((index % count) + count) % count : 0;
  const current = items[focus];
  for (const [i, card] of Array.from(byId('flow-cards').children).entries()) {
    let distance = i - focus;
    if (distance > count / 2) distance -= count;
    if (distance < -count / 2) distance += count;
    card.className = 'flow-card ' + (distance === 0 ? 'active' : distance === -1 ? 'left'
      : distance === 1 ? 'right' : distance < 0 ? 'far-left' : 'far-right');
    card.tabIndex = distance === 0 ? 0 : -1;
    card.setAttribute('aria-hidden', String(Math.abs(distance) > 1));
    if (Math.abs(distance) <= 2) showCover(card.querySelector('img'), items[i].cover);
  }
  byId('flow-prev').disabled = byId('flow-next').disabled = count < 2;
  byId('flow-touch').hidden = byId('flow-controls').hidden = byId('item-meta').hidden
    = byId('open').hidden = !current;
  if (current) {
    byId('flow-label').textContent = (focus + 1) + ' / ' + count + ' · ' + current.title;
    const parts = [current.tracks.length + (current.tracks.length === 1 ? ' loop' : ' loops'), current.format === 'LPAK' ? 'LPAK' : 'Flash ' + current.version,
      current.fps > 0 ? current.fps + ' fps' : '', size(current.size)];
    byId('item-meta').textContent = parts.filter(Boolean).join(' · ');
  }
}
function loadCatalog() {
  const catalog = JSON.parse(native('readFile', mailbox + 'catalog.json'));
  const focused = items[focus]?.key;
  const active = items.find(item => item.key === opened);
  items = catalog.items;
  if (active) {
    const updated = items.find(item => item.key === active.key);
    if (updated) {
      const estimates = new Map(active.tracks.map(track => [track.id, track.analysis]));
      for (const track of updated.tracks) {
        if (!track.analysis && estimates.has(track.id)) track.analysis = estimates.get(track.id);
      }
    } else {
      analyzer.select(null);
      showTracks(null);
    }
  }
  byId('library-count').textContent = items.length + (items.length === 1 ? ' looper' : ' loopers');
  byId('empty').hidden = items.length > 0;
  byId('empty').textContent = 'Download a looper or add SWF and LPAK files to your library folder.';
  byId('errors').hidden = !catalog.errors.length;
  byId('error-list').replaceChildren(...catalog.errors.map(error => {
    const li = document.createElement('li');
    li.textContent = error;
    return li;
  }));
  createCards();
  moveTo(Math.max(0, items.findIndex(item => item.key === focused)));
  if (viewMode === 'list') renderLibraryList();
}
function refreshTrackState() {
  for (const button of byId('track-list').querySelectorAll('.track')) {
    const current = opened === state.key && Number(button.dataset.id) === state.track?.id;
    button.classList.toggle('current', current);
    button.setAttribute('aria-pressed', String(current));
    button.querySelector('.track-index').textContent = current && state.playing
      ? '▶' : button.dataset.order;
  }
}
function estimatesText(analysis, rate = 1) {
  if (!analysis) return '';
  return [analysis.bpm ? Math.round(analysis.bpm * rate) + ' BPM' : '', analysis.key]
    .filter(Boolean).join(' · ');
}
function drawNowFile() {
  byId('now-file').textContent = [state.title, estimatesText(state.track?.analysis, state.speed)]
    .filter(Boolean).join(' · ');
}
function updateTrackAnalysis(track) {
  const row = byId('track-list').querySelector('.track[data-id="' + track.id + '"]');
  const detail = row?.querySelector('.track-analysis');
  if (!detail) return;
  detail.textContent = estimatesText(track.analysis) || 'BPM / key unavailable';
  detail.hidden = !track.analysis;
}
const noteNumbers = {C: 0, D: 2, E: 4, F: 5, G: 7, A: 9, B: 11};
function keyRank(key) {
  const match = /^([A-G])([#b]?) (major|minor)$/.exec(key || '');
  if (!match) return 24;
  const [, note, accidental, mode] = match;
  const shift = accidental === '#' ? 1 : accidental === 'b' ? -1 : 0;
  return ((noteNumbers[note] + shift + 12) % 12) * 2 + Number(mode === 'minor');
}
function orderedTracks(tracks) {
  if (sortMode === 'number') return tracks;
  const rank = sortMode === 'bpm' ? track => track.analysis?.bpm ?? Infinity
    : track => keyRank(track.analysis?.key);
  return [...tracks].sort((a, b) => rank(a) - rank(b));
}
function applyTrackOrder(item) {
  if (!item) return;
  const list = byId('track-list');
  const rows = new Map(Array.from(list.children, row => [Number(row.firstElementChild.dataset.id), row]));
  orderedTracks(item.tracks).forEach((track, index) => {
    const row = rows.get(track.id);
    if (row && row !== list.children[index]) list.insertBefore(row, list.children[index] || null);
  });
}
function showSortMode(mode) {
  sortMode = mode;
  const control = byId('loop-sort');
  control.value = mode;
  const label = 'Sort loops: ' + control.selectedOptions[0].textContent;
  control.title = label;
  byId('sort-control').title = label;
  applyTrackOrder(items.find(item => item.key === opened));
}
function showTracks(item) {
  opened = item?.key || null;
  for (const button of byId('looper-list').querySelectorAll('.looper-row')) {
    button.setAttribute('aria-current', String(button.dataset.key === opened));
  }
  byId('track-count').textContent = item ? String(item.tracks.length) : '';
  byId('sort-control').hidden = !item?.tracks.length;
  byId('track-empty').hidden = Boolean(item?.tracks.length);
  byId('track-empty').textContent = item ? 'This looper has no embedded audio.' : 'Open a looper from the library.';
  byId('track-list').replaceChildren();
  item?.tracks.forEach((track, index) => {
    const li = document.createElement('li');
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'track';
    button.disabled = !track.playable;
    button.dataset.id = String(track.id);
    button.dataset.order = String(index + 1).padStart(2, '0');
    [['track-index', button.dataset.order], ['track-name', track.title], ['track-duration', time(track.seconds)]]
      .forEach(([style, label]) => {
        const span = document.createElement('span');
        span.className = style;
        span.textContent = label;
        if (style === 'track-name') {
          const detail = document.createElement('small');
          detail.className = 'track-analysis';
          detail.title = 'Estimated BPM and key of the source loop.';
          detail.hidden = true;
          span.append(detail);
        }
        button.append(span);
      });
    if (track.playable) button.onclick = () => select(item, track);
    else button.title = 'Unsupported audio codec';
    li.append(button);
    byId('track-list').append(li);
    updateTrackAnalysis(track);
  });
  showSortMode(sortMode);
  refreshTrackState();
}
function select(item, track) {
  if (closed) return;
  busy += 1;
  notify('Preparing ' + track.title + '…', true);
  return switchTrack({action: 'select', key: item.key, id: track.id}, () => notify(''))
    .finally(() => { busy -= 1; });
}
function openItem() {
  if (closed || busy) return;
  const item = items[focus];
  if (!item) return;
  showTracks(item);
  analyzer.select(item);
  const first = orderedTracks(item.tracks).find(track => track.playable);
  if (first && state.key !== item.key) select(item, first);
}
function drawSpeed(ratio) {
  const slider = byId('speed');
  const value = Math.round(Math.log2(ratio) * 100);
  slider.value = value;
  slider.style.setProperty('--progress', ((value + 100) / 2) + '%');
  slider.setAttribute('aria-valuetext', ratio.toFixed(2) + '×');
  byId('reset-speed').textContent = ratio.toFixed(2) + '×';
}
function readState() {
  if (!validSession || closed || document.hidden) return;
  const raw = native('readFile', mailbox + 'state.json');
  if (raw === snapshotRaw || !raw?.startsWith('{')) return;
  const previousError = state.error, previousRevision = state.catalogRevision, previousDownload = downloadState();
  const wasBrowsing = state.tablistOpen;
  const previousDelay = pollDelay();
  const next = JSON.parse(raw);
  if (previousRevision !== undefined && next.catalogRevision !== previousRevision) loadCatalog();
  state = next;
  snapshotRaw = raw;
  byId('reset-speed-on-switch').checked = state.resetSpeedOnSwitch === true;
  renderDownload(previousDownload);
  if (state.sort && state.sort !== sortMode) showSortMode(state.sort);
  byId('now-track').textContent = state.track?.title || 'Select a loop';
  drawNowFile();
  byId('player-art-button').disabled = !state.track;
  showCover(byId('player-art'), state.cover);
  const toggle = byId('toggle');
  toggle.disabled = !state.track;
  toggle.classList.toggle('playing', state.playing);
  toggle.setAttribute('aria-label', state.playing ? 'Pause' : 'Play');
  const playingItem = items.find(item => item.key === state.key);
  if (!opened && playingItem) {
    moveTo(items.indexOf(playingItem));
    showTracks(playingItem);
  }
  const canSkip = (playingItem?.tracks.filter(track => track.playable).length ?? 0) > 1;
  byId('previous').disabled = byId('next').disabled = !canSkip;
  if (!speedSending && pendingSpeed === null) drawSpeed(state.speed || 1);
  refreshTrackState();
  if (state.error && state.error !== previousError && !busy) notify(state.error);
  renderer.schedule();
  if (page !== 'tablist' && state.tablistOpen !== wasBrowsing) {
    if (state.tablistOpen) analyzer.suspend();
    else if (wasBrowsing) analyzer.resume();
  }
  if (pollDelay() !== previousDelay) {
    stopPoll();
    schedulePoll();
  }
}
async function flushSpeed() {
  if (speedSending || pendingSpeed === null || closed) return;
  const ratio = pendingSpeed;
  pendingSpeed = null;
  speedSending = true;
  await send({action: 'speed', ratio});
  speedSending = false;
  snapshotRaw = '';
  readVisibleState();
  if (pendingSpeed !== null) scheduleSpeed();
  renderer.drag(speedDragging || pendingSpeed !== null);
}
function scheduleSpeed() {
  if (speedTimer || speedSending || closed) return;
  speedTimer = setTimeout(() => { speedTimer = undefined; flushSpeed(); }, 120);
}
function changeSpeed(ratio) {
  if (closed || !validSession) return;
  drawSpeed(ratio);
  pendingSpeed = ratio;
  renderer.drag(true);
  scheduleSpeed();
}
function switchTrack(payload, onDone) {
  if (state.resetSpeedOnSwitch) {
    clearTimeout(speedTimer);
    speedTimer = undefined;
    pendingSpeed = null;
    renderer.drag(speedDragging || speedSending);
  }
  return send(payload, onDone);
}
function readVisibleState() {
  try { readDownload(); } catch (error) { notify(error.message); }
  try { readState(); } catch (error) { notify(error.message); }
}
byId('flow-prev').onclick = () => moveTo(focus - 1);
byId('flow-next').onclick = () => moveTo(focus + 1);
byId('open').onclick = openItem;
byId('toggle').onclick = () => send({action: 'toggle'});
byId('previous').onclick = () => switchTrack({action: 'previous'});
byId('next').onclick = () => switchTrack({action: 'next'});
byId('loop-sort').onchange = event => send({action: 'sort', mode: event.target.value});
byId('speed').addEventListener('pointerdown', () => {
  speedDragging = true;
  renderer.drag(true);
});
function finishSpeedDrag() {
  speedDragging = false;
  renderer.drag(speedSending || pendingSpeed !== null);
}
window.addEventListener('pointerup', finishSpeedDrag);
window.addEventListener('pointercancel', finishSpeedDrag);
byId('speed').oninput = event => changeSpeed(2 ** (Number(event.target.value) / 100));
byId('speed').onchange = () => {
  clearTimeout(speedTimer);
  speedTimer = undefined;
  flushSpeed();
};
byId('reset-speed').onclick = () => changeSpeed(1);
for (const button of document.querySelectorAll('[data-page]')) {
  button.onclick = () => setPage(button.dataset.page);
}
for (const button of document.querySelectorAll('[data-view]')) {
  button.onclick = () => setView(button.dataset.view);
}
byId('reset-speed-on-switch').onchange = async event => {
  const input = event.currentTarget;
  input.disabled = true;
  await send({action: 'reset-speed-setting', enabled: input.checked});
  input.checked = state.resetSpeedOnSwitch === true;
  input.disabled = closed;
};
async function openTablist() {
  const button = byId('tablist-open');
  if (!validSession || closed || button.disabled) return;
  button.disabled = true;
  try {
    await request({action: 'tablist-open'});
    readVisibleState();
    stopPoll();
    schedulePoll();
  } catch (error) {
    notify(error.message);
  } finally {
    button.disabled = closed;
  }
}
byId('tablist-open').onclick = openTablist;
byId('download-form').onsubmit = async event => {
  event.preventDefault();
  if (!validSession || closed || byId('download-submit').disabled) return;
  submittingDownload = true;
  renderDownload(downloadState());
  try {
    await request({action: 'download', url: byId('download-url').value.trim()});
    readVisibleState();
    stopPoll();
    schedulePoll();
  } catch (error) {
    notify(error.message);
  } finally {
    submittingDownload = false;
    renderDownload(downloadState());
  }
};
byId('copy-download-log').onclick = async () => {
  const field = byId('download-log-text');
  const feedback = byId('download-log-feedback');
  try {
    await navigator.clipboard.writeText(field.value);
    feedback.textContent = 'Copied';
  } catch {
    field.focus();
    field.select();
    field.setSelectionRange(0, field.value.length);
    let copied = false;
    try { copied = document.execCommand('copy'); } catch {}
    feedback.textContent = copied ? 'Copied' : 'Log selected. Use the system Copy menu.';
  }
};
byId('download-open').onclick = () => {
  const index = items.findIndex(item => item.filename === downloadState()?.filename);
  if (index === -1) return;
  setPage('library');
  moveTo(index);
  if (viewMode === 'list') {
    const row = Array.from(byId('looper-list').querySelectorAll('.looper-row'))
      .find(button => button.dataset.key === items[index].key);
    row?.scrollIntoView({block: 'nearest'});
  }
};
byId('player-art-button').onclick = () => {
  const index = items.findIndex(item => item.key === state.key);
  if (index >= 0) {
    if (page !== 'library') setPage('library');
    moveTo(index);
    showTracks(items[index]);
    byId('track-heading').scrollIntoView({block: 'nearest', behavior: 'smooth'});
  }
};
byId('save-diagnostics').onclick = () => {
  const feedback = byId('diagnostics-feedback');
  feedback.hidden = false;
  try {
    const host = native('readFile', base + 'TM-Loop-Diagnostics.txt');
    const report = {version: 1, created: new Date().toISOString(), session, host, browser: browserTrace};
    write(base + 'TM-Loop-Report.json', JSON.stringify(report));
    feedback.textContent = 'Saved TM-Loop-Report.json in the app folder.';
  } catch {
    feedback.textContent = 'Open TM-Loop-Diagnostics.txt in the app folder.';
  }
};
byId('exit').onclick = () => {
  if (!validSession || closed) return;
  try {
    submit({action: 'exit'});
    closed = true;
    analyzer.stop();
    renderer.stop();
    stopPoll();
    clearTimeout(speedTimer);
    byId('exit').disabled = byId('open').disabled = byId('tablist-open').disabled = byId('download-submit').disabled = true;
    const message = 'Session ended. Run tmloop in a-Shell to reopen it.';
    notify(message, true);
    byId('now-track').textContent = 'Player stopped';
    byId('toggle').classList.remove('playing');
    for (const id of ['speed', 'reset-speed', 'previous', 'next', 'toggle', 'player-art-button', 'reset-speed-on-switch']) byId(id).disabled = true;
  } catch (error) { notify(error.message); }
};

const carousel = byId('flow-touch');
function swipe(distance) {
  if (Math.abs(distance) <= 35) return;
  lastSwipe = Date.now();
  moveTo(focus + (distance < 0 ? 1 : -1));
}
carousel.addEventListener('touchstart', event => {
  const finger = event.touches.length === 1 ? event.touches[0] : null;
  touch = finger ? {id: finger.identifier, x: finger.clientX, y: finger.clientY, axis: null} : null;
}, {passive: true});
carousel.addEventListener('touchmove', event => {
  if (!touch) return;
  const finger = event.touches.length === 1 ? event.touches[0] : null;
  if (!finger || finger.identifier !== touch.id) { touch = null; return; }
  const x = Math.abs(finger.clientX - touch.x), y = Math.abs(finger.clientY - touch.y);
  if (!touch.axis && Math.max(x, y) >= 4) touch.axis = x > y ? 'x' : 'y';
  if (touch.axis === 'x' && event.cancelable) event.preventDefault();
}, {passive: false});
carousel.addEventListener('touchend', event => {
  const gesture = touch;
  touch = null;
  if (!gesture || event.touches.length) return;
  const finger = Array.from(event.changedTouches).find(finger => finger.identifier === gesture.id);
  if (!finger) return;
  const distance = finger.clientX - gesture.x;
  if (gesture.axis === 'y' || (!gesture.axis && Math.abs(distance) <= Math.abs(finger.clientY - gesture.y))) return;
  if (Math.abs(distance) >= 4 && event.cancelable) event.preventDefault();
  swipe(distance);
}, {passive: false});
carousel.addEventListener('touchcancel', () => { touch = null; }, {passive: true});
carousel.addEventListener('pointerdown', event => {
  if (event.pointerType === 'mouse' && event.button === 0) {
    mouseDrag = {x: event.clientX, y: event.clientY, id: event.pointerId};
  }
});
window.addEventListener('pointerup', event => {
  if (mouseDrag?.id !== event.pointerId) return;
  const dx = event.clientX - mouseDrag.x;
  if (Math.abs(dx) > Math.abs(event.clientY - mouseDrag.y)) swipe(dx);
  mouseDrag = null;
});
carousel.addEventListener('pointercancel', () => { mouseDrag = null; });
carousel.addEventListener('keydown', event => {
  if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
  event.preventDefault();
  moveTo(focus + (event.key === 'ArrowLeft' ? -1 : 1));
  byId('flow-cards').querySelector('.active')?.focus();
});
function stopPoll() {
  clearTimeout(statePoll);
  statePoll = undefined;
}
function pollDelay() {
  const job = page === 'tablist' ? downloadState() : state.download;
  if (['working', 'saved'].includes(job?.status) || state.tablistOpen) return 1000;
  if (state.playing) return 2000;
  // A paused track can still be controlled remotely. An empty player needs only a recovery check.
  return state.track || !snapshotRaw ? 3500 : 30000;
}
function schedulePoll() {
  if (statePoll || document.hidden || closed) return;
  statePoll = setTimeout(() => {
    statePoll = undefined;
    readVisibleState();
    schedulePoll();
  }, pollDelay());
}
function resumePage() {
  if (!validSession || location.protocol !== 'file:' || closed || document.hidden) {
    stopPoll();
    if (document.hidden) { analyzer.suspend(); finishSpeedDrag(); renderer.schedule(); }
    return;
  }
  readVisibleState();
  moveTo(focus);
  showCover(byId('player-art'), state.cover);
  if (page !== 'tablist' && !state.tablistOpen) analyzer.resume();
  finishSpeedDrag();
  schedulePoll();
}
document.addEventListener('visibilitychange', resumePage);
window.addEventListener('pageshow', resumePage);
window.addEventListener('pagehide', () => {
  stopPoll();
  analyzer.suspend();
  renderer.drag(true);
});

if (validSession && location.protocol === 'file:') {
  traceBrowser('page opened session=' + session);
  request({action: 'diagnostic-ping'}).catch(() => {});
  try {
    loadCatalog();
    resumePage();
  } catch (error) {
    notify('Unable to open the looper library. Run tmloop again.', true);
  }
} else {
  byId('save-diagnostics').disabled = location.protocol !== 'file:';
  byId('empty').hidden = false;
  byId('empty').textContent = 'Run tmloop in a-Shell to open the library.';
  byId('tablist-open').disabled = byId('download-submit').disabled = byId('exit').disabled = byId('speed').disabled = byId('reset-speed').disabled = true;
  byId('reset-speed-on-switch').disabled = true;
}
