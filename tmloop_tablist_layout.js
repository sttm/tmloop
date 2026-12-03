(() => {
  if (location.protocol !== 'https:' || !['tablist.net', 'www.tablist.net'].includes(location.hostname)) return;

  const style = document.createElement('style');
  style.textContent = `
    body:has(.nodeContainer),
    body:has(.nodeContainer) app-root {
      min-inline-size: 0 !important;
      max-inline-size: 100% !important;
    }
    .nodeContainer {
      box-sizing: border-box !important;
      inline-size: 100% !important;
      max-inline-size: min(840px, 100%) !important;
      min-inline-size: 0 !important;
    }
    .nodeContainer :is(.nodeContent, .nodeBody, app-node-embed) {
      min-inline-size: 0 !important;
      max-inline-size: 100% !important;
    }
    .nodeContainer .nodeBody :is(p, a, li, blockquote) {
      overflow-wrap: anywhere;
    }
    .nodeContainer mat-icon {
      white-space: nowrap !important;
      word-break: normal !important;
      overflow-wrap: normal !important;
      overflow: hidden !important;
    }
    mat-icon[data-tmloop-icon] {
      position: relative;
      -webkit-text-fill-color: transparent !important;
    }
    mat-icon[data-tmloop-icon]::after {
      content: '';
      position: absolute;
      inset: 20%;
      background: currentColor;
      pointer-events: none;
    }
    mat-icon[data-tmloop-icon="play"]::after {
      clip-path: polygon(20% 5%, 90% 50%, 20% 95%);
    }
    mat-icon[data-tmloop-icon="pause"]::after {
      clip-path: polygon(18% 5%, 40% 5%, 40% 95%, 18% 95%, 18% 5%, 60% 5%, 82% 5%, 82% 95%, 60% 95%, 60% 5%);
    }
    .nodeContainer :is(img, video, audio, iframe, embed, object, canvas) {
      min-inline-size: 0 !important;
      max-inline-size: 100% !important;
      box-sizing: border-box;
    }
    .nodeContainer img {
      block-size: auto !important;
    }
    img.nodeImage {
      inline-size: 100% !important;
      max-inline-size: min(800px, 100%) !important;
    }
    #tmloop-pending-looper {
      position: fixed;
      inset: auto 16px 16px;
      z-index: 1000;
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 10px 12px;
      border: 1px solid #444;
      border-radius: 12px;
      color: #fff;
      background: #222;
      pointer-events: none;
    }
    #tmloop-pending-looper img { width: 48px; height: 48px; object-fit: cover; border-radius: 5px; }
    #tmloop-pending-looper span { overflow-wrap: anywhere; }
  `;
  const icons = {
    play_circle: 'play',
    play_circle_outline: 'play',
    play_arrow: 'play',
    pause_circle: 'pause',
    pause: 'pause',
  };
  function updateIcon(icon) {
    const name = icon.textContent.trim();
    const shape = Object.hasOwn(icons, name) ? icons[name] : undefined;
    if (shape === icon.dataset.tmloopIcon) return;
    if (shape) icon.dataset.tmloopIcon = shape;
    else delete icon.dataset.tmloopIcon;
  }
  function install() {
    document.head.append(style);
    // The catalog uses the 420px rendition. Start the detail image while
    // Tablist is resolving the selected looper and building its track list.
    let coverHint, pending;
    const containers = document.getElementsByClassName('nodeContainer');
    const reloadKey = 'tmloop-detail-reload';
    const detailPath = path => path.replace(/\/$/, '').replace(/^\/looper\/(?=\d+$)/, '/node/');
    let reloadStarted;
    try {
      const saved = JSON.parse(sessionStorage.getItem(reloadKey));
      sessionStorage.removeItem(reloadKey);
      if (saved?.path === detailPath(location.pathname) && Number.isFinite(saved.time) &&
          Math.abs(Date.now() - saved.time) < 120000) {
        reloadStarted = saved.time - performance.timeOrigin;
      }
    } catch { /* The browser can block session storage. */ }
    function report(event, started) {
      const seconds = ((performance.now() - started) / 1000).toFixed(2);
      window.webkit?.messageHandlers?.tmloopPageTiming?.postMessage(event + ' ' + seconds);
    }
    function reportResources(started) {
      const entries = performance.getEntriesByType('resource').filter(entry => entry.responseEnd >= started);
      for (const [label, pattern] of [
        ['detail-firestore', /^https:\/\/firestore\.googleapis\.com\//],
        ['detail-script', /^https:\/\/(?:www\.)?tablist\.net\/[^/?]+\.js(?:\?|$)/],
        ['detail-app-check', /^https:\/\/(?:content-)?firebaseappcheck\.googleapis\.com\//],
      ]) {
        const latest = entries.filter(entry => pattern.test(entry.name)).at(-1);
        if (!latest) continue;
        const start = ((latest.startTime - started) / 1000).toFixed(2);
        const end = ((latest.responseEnd - started) / 1000).toFixed(2);
        window.webkit?.messageHandlers?.tmloopPageTiming?.postMessage(label + ' ' + start + ' ' + end);
      }
    }
    function clearPending() {
      if (!pending) return;
      clearTimeout(pending.timer);
      clearTimeout(pending.retry);
      pending.preview.remove();
      pending = undefined;
    }
    function detailReady() {
      if (reloadStarted !== undefined && document.querySelector('.nodeContainer .nodeContent h1')) {
        report('detail-reload-ready', reloadStarted);
        reloadStarted = undefined;
      }
      if (!pending || location.pathname === pending.from) return;
      if (!pending.routeSeen) {
        pending.routeSeen = true;
        report('detail-route', pending.started);
      }
      const container = Array.from(containers).find(node => node.querySelector('.nodeContent h1'));
      if (!container) return;
      const heading = container.querySelector('.nodeContent h1');
      if (heading === pending.heading && heading.textContent === pending.headingText) return;
      const {started} = pending;
      report('detail-ready', started);
      reportResources(started);
      clearPending();
      const cover = container.querySelector('img.nodeImage');
      if (cover?.complete && cover.naturalWidth) report('cover-ready', started);
      else cover?.addEventListener('load', () => report('cover-ready', started), {once: true});
    }
    function reloadStalledDetail() {
      detailReady();
      if (!pending || document.hidden || !pending.routeSeen ||
          detailPath(location.pathname) !== pending.path ||
          document.querySelector('#challenge-form, #challenge-stage, #challenge-running, app-page-not-found')) {
        return;
      }
      report('detail-reload', pending.started);
      reportResources(pending.started);
      try {
        sessionStorage.setItem(reloadKey, JSON.stringify({path: pending.path, time: Date.now()}));
      } catch { /* Retry still works without a recovery timing entry. */ }
      clearPending();
      location.reload();
    }
    document.addEventListener('click', event => {
      if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const link = event.target.closest?.('a[href]');
      if (!link || link.origin !== location.origin || !/^\/(looper|node)\//.test(link.pathname)) return;
      const card = link.closest('.node-card');
      const coverLink = card?.querySelector('a.card-image');
      if (coverLink?.href !== link.href) return;
      const source = coverLink.querySelector('img')?.src;
      clearPending();
      const preview = document.createElement('div');
      preview.id = 'tmloop-pending-looper';
      preview.setAttribute('role', 'status');
      const validCover = source && /^https:\/\/files\.tablist\.net\/\d+\/thumb@420_/.test(source);
      if (validCover) {
        const image = document.createElement('img');
        image.src = source;
        image.alt = '';
        preview.append(image);
      }
      const label = document.createElement('span');
      const title = card.querySelector('a.card-title')?.textContent.trim();
      label.textContent = title ? 'Opening ' + title + '…' : 'Opening looper…';
      preview.append(label);
      document.body.append(preview);
      const started = performance.now();
      const heading = document.querySelector('.nodeContainer .nodeContent h1');
      pending = {from: location.pathname, path: detailPath(link.pathname), heading,
        headingText: heading?.textContent, preview, started, retry: setTimeout(reloadStalledDetail, 6000), timer: setTimeout(() => {
        report('detail-timeout', started);
        reportResources(started);
        clearPending();
      }, 45000)};
      report('detail-click', started);
      if (!document.getElementById('tmloop-firestore-connection')) {
        const connection = document.createElement('link');
        connection.id = 'tmloop-firestore-connection';
        connection.rel = 'preconnect';
        connection.href = 'https://firestore.googleapis.com';
        connection.crossOrigin = 'anonymous';
        document.head.append(connection);
      }
      if (!validCover) return;
      const href = source.replace('/thumb@420_', '/thumb@800_');
      if (coverHint?.href === href) return;
      coverHint?.remove();
      coverHint = document.createElement('link');
      coverHint.rel = 'preload';
      coverHint.as = 'image';
      coverHint.href = href;
      document.head.append(coverHint);
    }, true);
    window.addEventListener('popstate', clearPending);
    let frame;
    function refresh() {
      frame = undefined;
      for (const container of containers) {
        for (const icon of container.getElementsByTagName('mat-icon')) updateIcon(icon);
      }
    }
    refresh();
    detailReady();
    new MutationObserver(records => {
      detailReady();
      if (frame !== undefined || !containers.length) return;
      for (const {target, addedNodes} of records) {
        const element = target.nodeType === Node.ELEMENT_NODE ? target : target.parentElement;
        const icon = element?.closest('mat-icon');
        if (icon?.closest('.nodeContainer')) updateIcon(icon);
        if (Array.from(addedNodes).some(node => node.nodeType === Node.ELEMENT_NODE)) {
          // Angular can insert the entire track list in one batch.
          frame = requestAnimationFrame(refresh);
          return;
        }
      }
    }).observe(document.body, {subtree: true, childList: true, characterData: true});
  }
  if (document.body) install();
  else document.addEventListener('DOMContentLoaded', install, {once: true});
})();
