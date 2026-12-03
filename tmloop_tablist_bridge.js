(() => {
  if (!['tablist.net', 'www.tablist.net'].includes(location.hostname)) return;
  const channel = 'https://firestore.googleapis.com/google.firestore.v1.Firestore/Listen/channel';
  const matches = value => {
    try {
      const url = new URL(value, location.href);
      return url.origin + url.pathname === channel;
    } catch { return false; }
  };
  const frames = [];
  let documentRevision = 0;
  const documentFrame = text => text.includes('documentChange');
  function updateFrame(frame, text) {
    if (frame.text !== text && (documentFrame(frame.text) || documentFrame(text))) documentRevision++;
    frame.text = text;
  }
  let lookup, lookupModules;
  const requests = {fetch: 0, xhr: 0, statuses: {}, networkErrors: 0, appCheck: {}};
  const issues = {};
  const isAppCheck = address => /^https:\/\/(?:content-)?firebaseappcheck\.googleapis\.com\//i.test(String(address));
  const noteStatus = code => { requests.statuses[code] = (requests.statuses[code] || 0) + 1; };
  const noteAppCheck = code => { requests.appCheck[code] = (requests.appCheck[code] || 0) + 1; };
  const noteIssue = event => {
    const detail = event.reason ?? event.error ?? event.message;
    const message = typeof detail === 'string' ? detail : detail?.message || '';
    const kind = /app[ -]?check/i.test(message) ? 'App Check'
      : /recaptcha/i.test(message) ? 'reCAPTCHA'
      : /permission[- _]denied|insufficient permissions/i.test(message) ? 'permission denied'
      : event.type === 'unhandledrejection' ? 'unhandled rejection' : 'script error';
    issues[kind] = (issues[kind] || 0) + 1;
  };
  window.addEventListener('error', noteIssue, true);
  window.addEventListener('unhandledrejection', noteIssue);
  const limit = 2 * 1024 * 1024;
  const slot = () => {
    const frame = {text: ''};
    frames.push(frame);
    if (frames.length > 16 && documentFrame(frames.shift().text)) documentRevision++;
    return frame;
  };
  // Let the page's Firebase SDK establish its own channel. Read a copy of the
  // response body and leave the original stream with the SDK.
  const fetch = window.fetch;
  window.fetch = async function (input, ...args) {
    const address = input?.url ?? input;
    const capture = matches(address);
    const appCheck = isAppCheck(address);
    if (capture) requests.fetch++;
    let response;
    try {
      response = await fetch.call(this, input, ...args);
    } catch (error) {
      if (capture) requests.networkErrors++;
      if (appCheck) noteAppCheck('network error');
      throw error;
    }
    if (capture) noteStatus(response.status);
    if (appCheck) noteAppCheck(response.status);
    if (capture && response.body) {
      const frame = slot();
      const reader = response.clone().body.getReader();
      const decoder = new TextDecoder();
      (async () => {
        for (;;) {
          const {done, value} = await reader.read();
          if (done) {
            updateFrame(frame, frame.text + decoder.decode());
            return;
          }
          const text = frame.text + decoder.decode(value, {stream: true});
          if (text.length > limit) {
            updateFrame(frame, '');
            await reader.cancel();
            return;
          }
          updateFrame(frame, text);
        }
      })().catch(() => {});
    }
    return response;
  };
  const open = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url, ...args) {
    open.call(this, method, url, ...args);
    if (isAppCheck(url)) this.addEventListener('loadend', () => noteAppCheck(this.status || 'network error'));
    if (matches(url)) {
      requests.xhr++;
      const frame = slot();
      this.addEventListener('loadend', () => {
        if (this.status) noteStatus(this.status);
        else requests.networkErrors++;
      });
      this.addEventListener('readystatechange', () => {
        if (this.readyState < 3 || !['', 'text'].includes(this.responseType)) return;
        const text = this.responseText;
        updateFrame(frame, text.length <= limit ? text : '');
      });
    }
  };

  const prefetched = new Map();
  let status = {};
  function fetchMedia(url, maxBytes, queued = false) {
    const controller = new AbortController();
    const job = {state: 'loading', controller, queued};
    const timeout = setTimeout(() => controller.abort(), 35000);
    (async () => {
      try {
        const response = await fetch(url, {signal: controller.signal, credentials: 'omit', redirect: 'error'});
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const reader = response.body.getReader();
        let size = 0;
        const chunks = [];
        for (;;) {
          const {done, value} = await reader.read();
          if (done) break;
          size += value.length;
          if (size > maxBytes) {
            await reader.cancel();
            throw new Error('File exceeds the download size limit');
          }
          chunks.push(value);
        }
        Object.assign(job, {state: 'ready', size, chunks, position: 0, index: 0, within: 0});
      } catch (error) {
        Object.assign(job, {state: 'error', message: error.message});
      } finally {
        clearTimeout(timeout);
      }
    })();
    return job;
  }
  window.tmloopTablist = {
    lookup(path, node) {
      if (lookup && lookup.state !== 'unsupported') return lookup;
      const modules = performance.getEntriesByType('resource').map(entry => entry.name)
        .filter(url => /^https:\/\/(?:www\.)?tablist\.net\/chunk-[A-Z0-9]+\.js$/.test(url));
      if (!modules.length) return null;
      const candidates = [...new Set(modules)];
      const signature = candidates.join('\n');
      if (lookup?.state === 'unsupported' && lookupModules === signature) return lookup;
      lookupModules = signature;
      const job = lookup = {state: 'loading'};
      (async () => {
        try {
          // Use the site's initialized Firebase SDK and its public node query.
          const runtime = await Promise.any(candidates.map(async url => {
            const module = await import(url);
            if (typeof module.ud?.prototype?.NodeByPath === 'function' &&
                typeof module.jd === 'function' && typeof module.Mb === 'function') return module;
            throw new Error('Public node query is unavailable in this module');
          })).catch(() => null);
          if (!runtime) {
            job.state = 'unsupported';
            return;
          }
          const getNode = runtime.ud.prototype.NodeByPath;
          const context = {
            firestore: runtime.jd(runtime.Mb()),
            normalizeNodePath: runtime.ud.prototype.normalizeNodePath,
          };
          function accept(doc) {
            if (!doc || (node && doc.id !== node)) return false;
            const fields = doc.data();
            if (fields?.published !== true) return false;
            job.document = {
              name: 'projects/tablistnetv2/databases/(default)/documents/nodes/' + doc.id,
              fields,
            };
            job.state = 'ready';
            return true;
          }
          if (node && typeof runtime.hd === 'function' && typeof runtime.od === 'function') {
            try {
              const doc = await runtime.od(runtime.hd(context.firestore, 'nodes', node));
              if (accept(doc)) return;
            } catch {}
          }
          const paths = [...new Set(node ? [path, 'node/' + node] : [path])];
          for (const publicPath of paths) {
            const result = await getNode.call(context, publicPath);
            const doc = result.docs?.find(item => !node || item.id === node);
            if (accept(doc)) return;
          }
          job.state = 'empty';
        } catch (error) {
          const code = error?.code;
          if (code === 'app/no-app') {
            lookup = null;
            return;
          }
          job.state = ['permission-denied', 'unavailable', 'deadline-exceeded'].includes(code) ? code : 'failed';
        }
      })();
      return job;
    },
    diagnostics() {
      const text = document.body?.textContent || '';
      return {
        ready: document.readyState,
        artwork: Boolean(document.querySelector('.nodeImage')),
        notFound: text.includes('Page Not Found...') && text.includes('No such page'),
        challenge: Boolean(document.querySelector('#challenge-form, #challenge-stage, #challenge-running')),
        requests,
        issues,
        frames: frames.filter(frame => frame.text).length,
        changes: frames.filter(frame => documentFrame(frame.text)).length,
        denied: frames.some(frame => /permission[- _]denied|insufficient permissions/i.test(frame.text)),
        bytes: frames.reduce((total, frame) => total + frame.text.length, 0),
      };
    },
    documentSnapshot(path, node, previousRevision, haveLookup) {
      const current = path ? this.lookup(path, node) : null;
      return {
        diagnostics: this.diagnostics(),
        revision: documentRevision,
        responses: previousRevision === documentRevision ? []
          : frames.filter(frame => documentFrame(frame.text)).map(frame => frame.text),
        lookupState: current?.state,
        document: haveLookup ? undefined : current?.document,
      };
    },
    prefetch(urls, limit) {
      for (const url of urls) {
        if (!prefetched.has(url)) prefetched.set(url, fetchMedia(url, limit, true));
      }
      return true;
    },
    start(url, maxBytes) {
      status.controller?.abort();
      status = prefetched.get(url) || fetchMedia(url, maxBytes);
      prefetched.delete(url);
      return true;
    },
    status() {
      return {state: status.state, size: status.size, message: status.message, queued: status.queued};
    },
    readChunk(offset, length) {
      const job = status;
      if (job.state !== 'ready' || offset !== job.position || !Number.isSafeInteger(length) ||
          length <= 0 || length > 512 * 1024 || length > job.size - offset) return null;
      const bytes = new Uint8Array(length);
      let written = 0;
      while (written < length) {
        const chunk = job.chunks[job.index];
        const count = Math.min(chunk.length - job.within, length - written);
        bytes.set(chunk.subarray(job.within, job.within + count), written);
        written += count;
        job.within += count;
        if (job.within === chunk.length) {
          job.chunks[job.index++] = null;
          job.within = 0;
        }
      }
      job.position += length;
      if (typeof bytes.toBase64 === 'function') return bytes.toBase64();
      const parts = [];
      for (let i = 0; i < length; i += 16384) {
        parts.push(String.fromCharCode(...bytes.subarray(i, i + 16384)));
      }
      return btoa(parts.join(''));
    },
    clear() {
      status.controller?.abort();
      status = {};
      return true;
    },
  };
})();
