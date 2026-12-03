'use strict';

function createLoopAnalyzer({request, read, readBytes, update, status}) {
  const root = 'analysis/';
  let worker, workerUrl, busy = false, held = false, stopped = false, album, releaseTimer, active, cancel;
  let generation = 0, suspended = false;
  const failed = new Set();
  const hydrated = new WeakSet();

  function release() {
    worker?.terminate();
    if (workerUrl) URL.revokeObjectURL(workerUrl);
    worker = workerUrl = null;
  }

  function exchange(message, buffer) {
    return new Promise((resolve, reject) => {
      function finish(error, result) {
        clearTimeout(timer);
        cancel = null;
        if (error) reject(error);
        else resolve(result);
      }
      const timer = setTimeout(() => finish(new Error('The analyzer timed out.')), 45000);
      cancel = () => finish(new Error('Analysis stopped.'));
      worker.onmessage = ({data}) => finish(data.error ? new Error(data.error) : null, data);
      worker.onerror = event => finish(new Error(event.message || 'Essentia error.'));
      worker.postMessage(message, [buffer]);
    });
  }

  async function ensureWorker() {
    clearTimeout(releaseTimer);
    if (worker) return;
    const source = ['essentia-wasm.web.js', 'essentia.js-core.js', 'keybpm-worker.js']
      .map(file => read(root + file));
    const wasm = readBytes(root + 'essentia-wasm.web.wasm', false, 3 * 1024 * 1024).buffer;
    workerUrl = URL.createObjectURL(new Blob([source.join('\n;\n')], {type: 'application/javascript'}));
    worker = new Worker(workerUrl);
    await exchange({wasm}, wasm);
  }

  function visible() {
    return !stopped && !suspended && !document.hidden;
  }

  async function analyzeNext() {
    if (!visible() || held || busy || !album) return;
    const item = album;
    if (!hydrated.has(item) && item.tracks.some(track => track.playable && !track.analysis)) {
      busy = true;
      try {
        const {estimates} = await request({action: 'analysis-status', key: item.key});
        for (const track of item.tracks) {
          if (!track.analysis && Object.hasOwn(estimates, track.id)) {
            track.analysis = estimates[track.id];
            update(item, track);
          }
        }
        hydrated.add(item);
      } catch (error) {
        if (visible()) status('Analysis cache unavailable');
        return;
      } finally { busy = false; }
      if (held) return;
      if (!visible() || album !== item) {
        if (visible()) setTimeout(analyzeNext, 20);
        return;
      }
    }
    const track = item.tracks.find(track => track.playable && !track.analysis &&
      !failed.has(item.key + ':' + track.id));
    const total = item.tracks.filter(track => track.playable).length;
    if (!track) {
      status(total && item.tracks.some(track => track.playable && !track.analysis) ? 'Analysis partially complete' : '');
      clearTimeout(releaseTimer);
      if (worker) releaseTimer = setTimeout(release, 20000);
      return;
    }
    busy = true;
    const run = generation;
    active = item.key + ':' + track.id;
    status('Analyzing ' + (item.tracks.filter(track => track.analysis).length + 1) + '/' + total);
    try {
      await ensureWorker();
    } catch (error) {
      release();
      busy = false;
      if (visible()) {
        if (run === generation) status('Analysis unavailable. ' + error.message);
        else setTimeout(analyzeNext, 20);
      }
      return;
    }
    try {
      if (!visible() || album !== item || run !== generation) return;
      const payload = {key: item.key, id: track.id};
      const sample = await request({action: 'analysis-sample', ...payload});
      if (stopped) return;
      if (sample.estimates) track.analysis = sample.estimates;
      else {
        if (!visible() || album !== item || run !== generation) return;
        if (sample.sample !== 'analysis.pcm') throw new Error('Unknown sample format.');
        const bytes = readBytes(sample.sample, true, 30 * 44100 * 2);
        if (bytes.length % 2) throw new Error('Incomplete PCM frames.');
        const {result} = await exchange({pcm: bytes.buffer}, bytes.buffer);
        if (stopped) return;
        const response = await request({action: 'analysis-save', ...payload, result});
        if (stopped) return;
        track.analysis = response.estimates;
      }
      update(item, track);
    } catch (error) {
      if (visible() && run === generation) failed.add(active);
      release();
    } finally {
      busy = false;
      if (visible()) setTimeout(analyzeNext, 20);
    }
  }

  return {
    select(item) {
      failed.clear();
      album = item;
      clearTimeout(releaseTimer);
      if (visible()) setTimeout(analyzeNext, 150);
    },
    resume() {
      suspended = false;
      return analyzeNext();
    },
    suspend() {
      suspended = true;
      generation++;
      clearTimeout(releaseTimer);
      cancel?.();
      release();
    },
    hold(value) {
      held = value;
      if (!held) analyzeNext();
    },
    stop() { stopped = true; clearTimeout(releaseTimer); cancel?.(); release(); }
  };
}
