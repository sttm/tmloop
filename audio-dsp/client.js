'use strict';

function createLoopRenderer({request, read, readBytes, writeBytes, showStatus, onBusy, current}) {
  const partBytes = 512 * 1024;
  let timer, active, completed, stopped = false, dragging = false, worker, cancel;
  const signature = state => state.track && state.speed !== 1
    ? [state.key, state.track.id, state.speed].join(':') : null;
  function toBase64(bytes) {
    if (typeof bytes.toBase64 === 'function') return bytes.toBase64();
    const words = [];
    for (let i = 0; i < bytes.length; i += 16384) {
      words.push(String.fromCharCode(...bytes.subarray(i, i + 16384)));
    }
    return btoa(words.join(''));
  }
  const wait = () => new Promise(resolve => setTimeout(resolve, 0));

  function schedule() {
    clearTimeout(timer);
    const state = current(), key = signature(state);
    if (!active && (!key || state.rendered)) showStatus('');
    if (active && (!state.playing || dragging || document.hidden || key !== active)) cancel?.();
    if (!state.playing || state.rendered || !key || active || key === completed || dragging || stopped || document.hidden) return;
    timer = setTimeout(() => void run(key), 420);
  }
  function stillCurrent(key) {
    return !stopped && !dragging && !document.hidden && current().playing && signature(current()) === key;
  }
  function exchange(data, transfer) {
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => finish(new Error('Rubber Band timed out.')), 180000);
      const finish = (error, result) => {
        clearTimeout(timeout);
        cancel = null;
        if (error) reject(error);
        else resolve(result);
      };
      cancel = () => finish(new Error('Processing cancelled.'));
      worker.onmessage = ({data}) => finish(data.error ? new Error(data.error) : null, data);
      worker.onerror = event => finish(new Error(event.message || 'Rubber Band error.'));
      worker.postMessage(data, transfer);
    });
  }
  async function run(key) {
    if (!stillCurrent(key) || active) return;
    const state = current();
    active = key;
    onBusy(true);
    let url, job;
    try {
      job = (await request({action: 'render-input', key: state.key, id: state.track.id,
        speed: state.speed}))?.job;
      if (!job || !stillCurrent(key)) return;
      showStatus('Processing with Rubber Band…');
      const input = new Uint8Array(job.frames * job.channels * job.width);
      for (let index = 0; index < job.parts; index++) {
        if (!stillCurrent(key)) return;
        const expected = Math.min(partBytes, input.length - index * partBytes);
        const data = readBytes(job.name + '/in-' + index + '.pcm', true, expected);
        if (data.byteLength !== expected) throw new Error('Incomplete PCM data.');
        input.set(data, index * partBytes);
        await wait();
      }
      const code = read('audio-dsp/render-worker.js');
      url = URL.createObjectURL(new Blob([code], {type: 'application/javascript'}));
      worker = new Worker(url);
      const wasm = readBytes('audio-dsp/rubberband.wasm').buffer;
      await exchange({wasm}, [wasm]);
      if (!stillCurrent(key)) return;
      const response = await exchange({...job, input: input.buffer}, [input.buffer]);
      if (!stillCurrent(key)) return;
      const output = new Uint8Array(response.pcm);
      if (output.length !== job.outputFrames * job.channels * 2) throw new Error('Invalid rendered loop length.');
      for (let offset = 0, index = 0; offset < output.byteLength; offset += partBytes, index++) {
        if (!stillCurrent(key)) return;
        writeBytes(job.name + '/out-' + index + '.pcm', toBase64(output.subarray(offset, offset + partBytes)));
        await wait();
      }
      const applied = await request({action: 'render-apply', job: job.name});
      if (applied?.applied) completed = key;
    } catch (error) {
      if (stillCurrent(key)) {
        completed = key;
        console.warn('Rubber Band:', error);
        showStatus('Live speed adjustment');
      }
    } finally {
      if (worker) worker.terminate();
      worker = null;
      if (url) URL.revokeObjectURL(url);
      if (job && !stopped) void request({action: 'render-discard', job: job.name}).catch(() => {});
      if (signature(current()) !== completed || current().rendered) showStatus('');
      active = null;
      onBusy(false);
      schedule();
    }
  }

  return {
    schedule,
    drag(value) {
      dragging = value;
      schedule();
    },
    stop() {
      stopped = true;
      clearTimeout(timer);
      cancel?.();
      worker?.terminate();
    },
  };
}
