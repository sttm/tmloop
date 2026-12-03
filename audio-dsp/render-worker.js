'use strict';

function engine(bytes) {
  const module = new WebAssembly.Module(bytes);
  let api;
  const unsupported = () => 52;
  api = new WebAssembly.Instance(module, {
    env: {emscripten_notify_memory_growth() {}},
    wasi_snapshot_preview1: {
      proc_exit(code) { throw new Error('Rubber Band exit ' + code); },
      fd_write(_fd, vectors, count, result) {
        const view = new DataView(api.memory.buffer);
        let written = 0;
        for (let i = 0; i < count; i++) written += view.getUint32(vectors + 8 * i + 4, true);
        view.setUint32(result, written, true);
        return 0;
      },
      fd_read: unsupported, fd_seek: unsupported, fd_close: unsupported,
      environ_sizes_get: unsupported, environ_get: unsupported, clock_time_get: unsupported,
    },
  }).exports;
  api._initialize();
  return api;
}

function render(api, {input, rate, channels, frames, width, speed}) {
  const source = new DataView(input);
  const length = Math.round(frames / speed);
  const padding = 8192;
  const inputLength = frames + 2 * padding;
  const head = Math.round(padding / speed);
  const seam = Math.min(Math.round(rate * .006), Math.floor(length / 4));
  const block = 1024;
  const options = 0x20000000 | 0x10000000 | 0x02000000 | 0x00010000;
  const rb = api.rb_new(rate, channels, options, 1 / speed, speed);
  if (!rb) throw new Error('Unable to start Rubber Band R3.');
  const ptrs = api.wasm_malloc(channels * 4);
  const planes = Array.from({length: channels}, () => api.wasm_malloc(block * 4));
  try {
    if (!ptrs || planes.some(pointer => !pointer)) throw new Error('The audio processor ran out of memory.');
    // Allocations can grow WASM memory. Obtain each view after the allocations.
    new Uint32Array(api.memory.buffer, ptrs, channels).set(planes);
    api.rb_set_max_process_size(rb, block);
    api.rb_set_expected_input_duration(rb, inputLength);
    const output = new Float32Array((length + seam) * channels);
    let written = 0;
    let received = 0;
    function drain() {
      let available;
      while ((available = api.rb_available(rb)) > 0) {
        const n = api.rb_retrieve(rb, ptrs, Math.min(available, block));
        if (!n) break;
        for (let i = 0; i < channels; i++) {
          const plane = new Float32Array(api.memory.buffer, planes[i], n);
          const from = Math.max(0, head - received);
          const to = Math.min(n, head + length + seam - received);
          for (let s = from; s < to; s++) output[(received + s - head) * channels + i] = plane[s];
        }
        received += n;
        written = Math.min(length + seam, Math.max(0, received - head));
      }
    }
    for (const pass of [api.rb_study, api.rb_process]) {
      for (let read = 0; read < inputLength; read += block) {
        const samples = Math.min(block, inputLength - read);
        for (let ch = 0; ch < channels; ch++) {
          const plane = new Float32Array(api.memory.buffer, planes[ch], samples);
          for (let i = 0; i < samples; i++) {
            const frame = ((read + i - padding) % frames + frames) % frames;
            const sample = frame * channels + ch;
            plane[i] = width === 2 ? source.getInt16(sample * 2, true) / 32768
              : (source.getUint8(sample) - 128) / 128;
          }
        }
        pass(rb, ptrs, samples, Number(read + samples === inputLength));
        if (pass === api.rb_process) drain();
      }
    }
    if (written < length + seam) throw new Error('Rubber Band returned an incomplete loop.');
    for (let i = 0; i < seam; i++) {
      const fade = i / seam;
      for (let ch = 0; ch < channels; ch++) {
        const index = i * channels + ch;
        output[index] = output[index] * fade + output[(length + i) * channels + ch] * (1 - fade);
      }
    }
    let peak = 1;
    for (let i = 0; i < length * channels; i++) peak = Math.max(peak, Math.abs(output[i]));
    const pcm = new DataView(new ArrayBuffer(length * channels * 2));
    for (let i = 0; i < length * channels; i++) {
      pcm.setInt16(i * 2, Math.round(output[i] / peak * 32767), true);
    }
    return pcm.buffer;
  } finally {
    api.rb_delete(rb);
    for (const pointer of planes) api.wasm_free(pointer);
    api.wasm_free(ptrs);
  }
}

let api;
self.onmessage = ({data}) => {
  try {
    if (data.wasm) {
      api = engine(data.wasm);
      self.postMessage({ready: true});
      return;
    }
    const pcm = render(api, data);
    self.postMessage({pcm}, [pcm]);
  } catch (error) {
    self.postMessage({error: String(error.message || error)});
  }
};
