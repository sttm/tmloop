# Rubber Band WASM

The bundled binary is `dist/rubberband.wasm` from [rubberband-wasm 3.3.0](https://registry.npmjs.org/rubberband-wasm/-/rubberband-wasm-3.3.0.tgz). That archive provides the source for the WASM bindings and build script. The DSP source is [Rubber Band 3.3.0](https://breakfastquay.com/files/releases/rubberband-3.3.0.tar.bz2). The licence is included in this directory.

TM Loop uses offline R3 processing in a Web Worker with linked stereo channels, a time ratio of `1 / speed`, and a pitch ratio of `speed`. The worker and file bridge sources are included here. The native player loops the resulting local PCM.
