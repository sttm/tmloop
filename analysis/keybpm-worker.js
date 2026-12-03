'use strict';

let essentia;

function analyze(pcm) {
  const result = {bpm: null, key: null};
  const samples = new DataView(pcm);
  if (samples.byteLength < 4096 * 2) return result;
  const audio = new Float32Array(samples.byteLength / 2);
  for (let i = 0; i < audio.length; i++) audio[i] = samples.getInt16(i * 2, true) / 32768;
  if (!audio.some(sample => Math.abs(sample) >= 0.002)) return result;
  let signal;
  try {
    signal = essentia.arrayToVector(audio);
    const key = essentia.KeyExtractor(signal, true, 4096, 4096, 12, 3500, 60, 25, 0.2, 'bgate', 44100);
    if (key.key && key.scale && key.strength > 0) result.key = key.key + ' ' + key.scale;
  } catch (_) { /* A failed key estimate does not discard BPM. */ }
  try {
    // Only short loops need a separate, repeated signal for tempo estimation.
    const repeats = Math.ceil(12 * 44100 / audio.length);
    if (repeats > 1 && audio.length >= 22050) {
      signal?.delete();
      signal = null;
      const repeated = new Float32Array(repeats * audio.length);
      for (let i = 0; i < repeats; i++) repeated.set(audio, i * audio.length);
      signal = essentia.arrayToVector(repeated);
    }
    signal ??= essentia.arrayToVector(audio);
    const tempo = essentia.PercivalBpmEstimator(signal, 1024, 2048, 128, 128, 210, 50, 44100);
    if (Number.isFinite(tempo.bpm) && tempo.bpm >= 50 && tempo.bpm <= 210) result.bpm = Math.round(tempo.bpm);
  } catch (_) { /* A failed BPM estimate does not discard key. */ }
  finally { signal?.delete(); }
  return result;
}

self.onmessage = async ({data}) => {
  try {
    if (data.wasm) {
      essentia = new Essentia(await EssentiaWASM({wasmBinary: new Uint8Array(data.wasm)}));
      self.postMessage({ready: true});
    } else {
      self.postMessage({result: analyze(data.pcm)});
    }
  } catch (error) {
    self.postMessage({error: String(error.message || error)});
  }
};
