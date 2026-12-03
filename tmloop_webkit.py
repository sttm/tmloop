"""Read Tablist's public looper page in a separate native WebKit view."""

import base64
import ctypes as c
import json
from pathlib import Path
import re
from threading import Event
from time import monotonic

from swfnative import Block
from swfplay import Bool, P
from tmloop_tablist import CATALOG_URL, PAGE_HOSTS, TablistNodeError, TablistPageNotFound, TablistVerificationRequired, page_url
from urllib.parse import urlsplit


class Rect(c.Structure):
    _fields_ = [(name, c.c_double) for name in ("x", "y", "width", "height")]


class TablistBrowser:
    def __init__(self, audio, stop, *, bridge=True):
        self.audio, self.send = audio, audio.send
        self.stop = stop
        self.view = None
        self.eval_error = None
        self.bridge = bridge

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.view:
            # Queue the native release on the main thread without waiting on WebKit teardown.
            system, objc = self.audio.system, self.audio.objc
            dispatch = system.dispatch_async_f
            dispatch.argtypes, dispatch.restype = (P, P, P), None
            queue = c.addressof(c.c_byte.in_dll(system, "_dispatch_main_q"))
            dispatch(queue, self.view, c.cast(objc.objc_release, P))
            self.view = None

    def prepare(self, frame):
        def create():
            if self.view:
                return
            audio, send = self.audio, self.send
            audio.framework("WebKit")
            config = send(send(audio.cls("WKWebViewConfiguration"), "alloc"), "init")
            script = None
            try:
                store = send(audio.cls("WKWebsiteDataStore"), "defaultDataStore")
                send(config, "setWebsiteDataStore:", None, (P,), store)
                send(config, "setAllowsInlineMediaPlayback:", None, (Bool,), True)
                if not self.bridge:
                    send(config, "setIgnoresViewportScaleLimits:", None, (Bool,), True)
                controller = send(config, "userContentController")
                filename = "tmloop_tablist_bridge.js" if self.bridge else "tmloop_tablist_layout.js"
                source = Path(__file__).with_name(filename).read_text(encoding="utf-8")
                script = send(send(audio.cls("WKUserScript"), "alloc"),
                              "initWithSource:injectionTime:forMainFrameOnly:", P, (P, c.c_long, Bool),
                              audio.string(source), 0, True)
                send(controller, "addUserScript:", None, (P,), script)
                self.view = send(send(audio.cls("WKWebView"), "alloc"), "initWithFrame:configuration:",
                                 P, (Rect, P), frame, config)
                if not self.view:
                    raise RuntimeError("Unable to open the Tablist WebKit view.")
            finally:
                if script:
                    send(script, "release", None)
                send(config, "release", None)
        self.audio.main(create)

    def open(self, url):
        def load():
            if not self.view:
                self.prepare(Rect(0, 0, 920, 680))
            address = self.send(self.audio.cls("NSURL"), "URLWithString:", P, (P,), self.audio.string(url))
            request = self.send(self.audio.cls("NSURLRequest"), "requestWithURL:", P, (P,), address)
            self.send(self.view, "loadRequest:", P, (P,), request)

        self.audio.main(load)

    def evaluate(self, expression, *, text_result=False):
        finished = Event()
        reply = []

        def completed(_, value, error):
            try:
                if error:
                    code = self.send(error, "code", c.c_long)
                    self.eval_error = code
                is_string = value and not error and self.send(
                    value, "isKindOfClass:", Bool, (P,), self.audio.cls("NSString"))
                text = self.send(value, "UTF8String", c.c_char_p) if is_string else None
                reply.append(text.decode("utf-8", "replace") if text else None)
            finally:
                finished.set()

        block = Block(self.audio, None, b"v@?@@", completed, (P, P))
        try:
            script = "window.tmloopTablist ? (" + expression + ") : null"
            if not text_result:
                script = "JSON.stringify(" + script + ")"
            self.audio.main(lambda: self.send(self.view, "evaluateJavaScript:completionHandler:",
                                              None, (P, P), self.audio.string(script), block.pointer))
            finished.wait()
        finally:
            # The worker may wake before WebKit has returned from the callback.
            self.audio.main(block.close)
        value = reply[0] if reply else None
        return value if text_result or value is None else json.loads(value)

    def diagnostics(self, probe=None):
        def navigation():
            location = self.send(self.view, "URL")
            host = self.send(location, "host") if location else None
            hostname = self.send(host, "UTF8String", c.c_char_p) if host else None
            if hostname in (b"tablist.net", b"www.tablist.net"):
                page = "Tablist"
            else:
                page = "other host" if hostname else "none"
            loading = self.send(self.view, "isLoading", Bool)
            return f"WebKit page {page}, loading={'yes' if loading else 'no'}"

        state = self.evaluate("tmloopTablist.diagnostics()") if probe is None else probe.get("diagnostics")
        summary = self.audio.main(navigation)
        if not isinstance(state, dict):
            suffix = f" (JavaScript error {self.eval_error})" if self.eval_error is not None else ""
            return summary + ", bridge unavailable" + suffix, False, False
        ready = state.get("ready")
        ready = ready if ready in ("loading", "interactive", "complete") else "unknown"
        requests = state.get("requests", {})
        def count(source, field):
            value = source.get(field)
            return value if type(value) is int else 0

        counts = requests.get("statuses", {})
        statuses = ", ".join(f"{code} ×{count}" for code, count in counts.items()
                             if re.fullmatch(r"[1-5][0-9]{2}", code) and type(count) is int)
        app_check = ", ".join(f"{code} ×{count}" for code, count in requests.get("appCheck", {}).items()
                              if (re.fullmatch(r"[1-5][0-9]{2}", code) or code == "network error")
                              and type(count) is int)
        issues = state.get("issues", {})
        errors = ", ".join(f"{name} ×{issues[name]}"
                           for name in ("App Check", "reCAPTCHA", "permission denied", "script error", "unhandled rejection")
                           if type(issues.get(name)) is int)
        summary += (f", bridge ready, document {ready}, artwork={'yes' if state.get('artwork') else 'no'}"
                    f" | Listen fetch={count(requests, 'fetch')}, XHR={count(requests, 'xhr')}, "
                    f"HTTP={statuses or 'none'}, network errors={count(requests, 'networkErrors')}"
                    f" | App Check={app_check or 'none observed'}"
                    f" | Firestore frames={count(state, 'frames')}, document frames={count(state, 'changes')}, "
                    f"response chars={count(state, 'bytes')}, denied={'yes' if state.get('denied') else 'no'}")
        challenge = state.get("challenge") is True
        if challenge:
            summary += " | Cloudflare challenge"
        return summary + (f" | JS errors: {errors}" if errors else ""), state.get("notFound") is True, challenge

    def wait_for(self, operation, seconds, error, interval=0.15):
        deadline = monotonic() + seconds
        while not self.stop.is_set():
            value = operation()
            if value:
                return value
            if monotonic() >= deadline:
                raise ValueError(error)
            self.stop.wait(interval)
        raise InterruptedError("Download cancelled.")

    def document(self, parse, log=lambda _: None, *, path=None, node=None, timeout=45):
        last = last_parse = last_lookup = ""
        revision = None
        not_found = challenge = False
        challenge_since = None

        def check():
            nonlocal last, last_parse, last_lookup, revision, not_found, challenge, challenge_since
            args = json.dumps([path, node, revision, last_lookup == "ready"])
            probe = self.evaluate(f"tmloopTablist.documentSnapshot(...{args})") or {}
            snapshot, not_found, challenge = self.diagnostics(probe)
            revision = probe.get("revision")
            if snapshot != last:
                log(snapshot)
                last = snapshot
            if challenge:
                now = monotonic()
                if challenge_since is None:
                    challenge_since = now
                elif now - challenge_since >= 8:
                    raise TablistVerificationRequired()
            else:
                challenge_since = None
            reasons = set()
            responses = probe.get("responses", [])
            if path:
                lookup_state = probe.get("lookupState")
                if lookup_state and lookup_state != last_lookup:
                    log("Public Firestore lookup: " + lookup_state)
                last_lookup = lookup_state
                if probe.get("document"):
                    responses.append(probe["document"])
            for response in reversed(responses):
                try:
                    return parse(response)
                except TablistNodeError as error:
                    log("Firestore parser: " + str(error))
                    raise
                except ValueError as error:
                    if "different Tablist looper" in str(error):
                        reasons.add("another looper")
                    else:
                        reasons.add("no matching audio data yet")
            if not_found and last_lookup == "empty":
                raise TablistPageNotFound("Tablist did not find a published looper at this address.")
            if reasons:
                message = ", ".join(sorted(reasons))
                if message != last_parse:
                    log("Firestore parser: " + message)
                    last_parse = message
            return None
        try:
            return self.wait_for(check, timeout,
                                 "Tablist did not return the looper in WebKit.",
                                 interval=0.6)
        except (TablistNodeError, TablistVerificationRequired):
            raise
        except ValueError:
            if challenge:
                raise TablistVerificationRequired() from None
            if not_found:
                raise TablistPageNotFound(
                    "Tablist reports Page Not Found and did not return this looper's tracks."
                ) from None
            raise

    def prefetch(self, urls, limit):
        self.evaluate(f"tmloopTablist.prefetch({json.dumps(urls)}, {limit})")

    def download(self, url, limit, path):
        address = json.dumps(url)
        start = f"tmloopTablist.start({address}, {limit})"
        if not self.evaluate(start):
            raise ValueError("The Tablist browser page is unavailable.")

        def ready():
            status = self.evaluate("tmloopTablist.status()") or {}
            if status.get("state") == "error":
                if status.get("queued") and self.evaluate(start):
                    return None
                message = status.get("message", "")
                if message in ("Load failed", "The operation was aborted.", "File exceeds the download size limit") or re.fullmatch(r"HTTP [1-5]\d{2}", message):
                    raise ValueError("Tablist media download failed: " + message)
                raise ValueError("Tablist media download failed in WebKit.")
            return status if status.get("state") == "ready" else None

        try:
            size = self.wait_for(ready, 35, "The Tablist media download timed out.")["size"]
            if type(size) is not int or not 0 < size <= limit:
                raise ValueError("Tablist returned an invalid media file size.")
            with path.open("wb") as output:
                for offset in range(0, size, 512 * 1024):
                    if self.stop.is_set():
                        raise InterruptedError("Download cancelled.")
                    length = min(512 * 1024, size - offset)
                    chunk = self.evaluate(f"tmloopTablist.readChunk({offset}, {length})", text_result=True)
                    if not chunk or len(chunk) != 4 * ((length + 2) // 3):
                        raise ValueError("The Tablist media response is incomplete.")
                    data = base64.b64decode(chunk, validate=True)
                    if len(data) != length:
                        raise ValueError("The Tablist media response is incomplete.")
                    output.write(data)
        finally:
            self.evaluate("tmloopTablist.clear()")


_tablist_windows = {}


@c.CFUNCTYPE(None, P)
def _dismiss_tablist(view):
    window = _tablist_windows.get(view)
    if window and window.hide():
        window.wake("tablist-download" if window.pending_url else "tablist-dismissed")


@c.CFUNCTYPE(None, P, P, P, P, P)
def _tablist_load_failed(_delegate, _selector, view, _navigation, error):
    window = _tablist_windows.get(view)
    if window:
        code = window.send(error, "code", c.c_long)
        if code != -999:  # WebKit cancels overlapping navigations.
            window.set_page_status("No internet connection. Tap Reload." if code == -1009
                                   else "Unable to load Tablist. Tap Reload.")


@c.CFUNCTYPE(None, P, P, P, P)
def _tablist_load_finished(_delegate, _selector, view, _navigation):
    if window := _tablist_windows.get(view):
        window.set_page_status("")
        window.update_download_button()


@c.CFUNCTYPE(None, P, P, P)
def _tablist_process_terminated(_delegate, _selector, view):
    if window := _tablist_windows.get(view):
        window.needs_navigation = True
        window.set_page_status("Tablist was unloaded. Tap Reload.")


@c.CFUNCTYPE(None, P, P, P, P, P, P)
def _tablist_url_changed(_delegate, _selector, _key, view, _change, _context):
    if window := _tablist_windows.get(view):
        window.update_download_button()


@c.CFUNCTYPE(None, P, P, P, P)
def _tablist_page_timing(_delegate, _selector, _controller, message):
    for window in _tablist_windows.values():
        send = window.send
        if send(message, "webView") != window.browser.view:
            continue
        frame = send(message, "frameInfo")
        if not send(frame, "isMainFrame", Bool) or urlsplit(window.current_url()).hostname not in PAGE_HOSTS:
            return
        body = send(message, "body")
        if not send(body, "isKindOfClass:", Bool, (P,), window.audio.cls("NSString")):
            return
        raw = send(body, "UTF8String", c.c_char_p)
        if raw and re.fullmatch(rb"(detail-(click|route|ready|timeout|reload|reload-ready)|cover-ready) \d{1,4}\.\d{2}", raw):
            window.trace("tablist page " + raw.decode("ascii") + "s")
        elif raw and re.fullmatch(rb"detail-(firestore|script|app-check) -?\d{1,5}\.\d{2} \d{1,4}\.\d{2}", raw):
            event, start, end = raw.decode("ascii").split()
            window.trace(f"tablist page {event} start={start}s end={end}s")
        return


@c.CFUNCTYPE(P, P, P, P, P, P, P)
def _tablist_open_link(_delegate, _selector, view, _config, action, _features):
    if window := _tablist_windows.get(view):
        send = window.send
        if not send(action, "targetFrame"):
            request = send(action, "request")
            url = send(request, "URL")
            scheme = send(url, "scheme")
            if send(scheme, "UTF8String", c.c_char_p) in (b"http", b"https"):
                send(view, "loadRequest:", P, (P,), request)
    return None


class TablistWindow:
    """Present the public site with native navigation and an import button."""

    def __init__(self, audio, wake, trace=None):
        self.audio, self.send, self.wake = audio, audio.send, wake
        self.trace = trace or (lambda _: None)
        self.browser = TablistBrowser(audio, Event(), bridge=False)
        self.controller = self.page = self.navigation_item = self.delegate = self.download_button = None
        self.handlers = []
        self.presentation = None
        self.visible = self.media_suspended = False
        self.needs_navigation = True
        self.last_url = CATALOG_URL
        self.pending_url = None
        self.job_status = self.page_status = ""
        self.observing_url = False

    def presenter(self):
        audio, send = self.audio, self.send
        app = send(audio.cls("UIApplication"), "sharedApplication")
        scenes = send(send(app, "connectedScenes"), "allObjects")
        for index in range(send(scenes, "count", c.c_ulong)):
            scene = send(scenes, "objectAtIndex:", P, (c.c_ulong,), index)
            if send(scene, "activationState", c.c_long) != 0:
                continue
            if not send(scene, "isKindOfClass:", Bool, (P,), audio.cls("UIWindowScene")):
                continue
            window = send(scene, "keyWindow")
            root = send(window, "rootViewController") if window else None
            if root:
                while presented := send(root, "presentedViewController"):
                    root = presented
                return root
        raise RuntimeError("Open TM Loop in an active a-Shell window to browse Tablist.")

    def current_url(self):
        url = self.send(self.browser.view, "URL") if self.browser.view else None
        value = self.send(url, "absoluteString") if url else None
        raw = self.send(value, "UTF8String", c.c_char_p) if value else None
        return raw.decode("utf-8", "replace") if raw else ""

    def configure(self, view):
        audio, send = self.audio, self.send
        objc = audio.objc
        objc.class_replaceMethod.argtypes, objc.class_replaceMethod.restype = (P, P, P, c.c_char_p), P
        delegate_class = audio.cls("TMLoopTablistNavigation")
        if not delegate_class:
            objc.objc_allocateClassPair.argtypes, objc.objc_allocateClassPair.restype = (P, c.c_char_p, c.c_size_t), P
            objc.objc_registerClassPair.argtypes, objc.objc_registerClassPair.restype = (P,), None
            delegate_class = objc.objc_allocateClassPair(audio.cls("NSObject"), b"TMLoopTablistNavigation", 0)
            if not delegate_class:
                raise RuntimeError("Unable to configure the Tablist browser.")
            objc.objc_registerClassPair(delegate_class)
        for name, function, signature in (
            ("webView:didFailProvisionalNavigation:withError:", _tablist_load_failed, b"v@:@@@"),
            ("webView:didFailNavigation:withError:", _tablist_load_failed, b"v@:@@@"),
            ("webView:didFinishNavigation:", _tablist_load_finished, b"v@:@@"),
            ("webViewWebContentProcessDidTerminate:", _tablist_process_terminated, b"v@:@"),
            ("observeValueForKeyPath:ofObject:change:context:", _tablist_url_changed, b"v@:@@@^v"),
            ("userContentController:didReceiveScriptMessage:", _tablist_page_timing, b"v@:@@"),
            ("webView:createWebViewWithConfiguration:forNavigationAction:windowFeatures:",
             _tablist_open_link, b"@@:@@@@"),
        ):
            objc.class_replaceMethod(delegate_class, audio.sel(name), c.cast(function, P), signature)
        self.delegate = send(send(delegate_class, "alloc"), "init")
        _tablist_windows[view] = self
        send(view, "setNavigationDelegate:", None, (P,), self.delegate)
        send(view, "setUIDelegate:", None, (P,), self.delegate)
        content = send(send(view, "configuration"), "userContentController")
        send(content, "addScriptMessageHandler:name:", None, (P, P),
             self.delegate, audio.string("tmloopPageTiming"))
        send(view, "setAllowsBackForwardNavigationGestures:", None, (Bool,), True)
        send(view, "addObserver:forKeyPath:options:context:", None, (P, P, c.c_ulong, P),
             self.delegate, audio.string("URL"), 0, None)
        self.observing_url = True

    def attach_browser(self):
        audio, send, view = self.audio, self.send, self.browser.view
        container = send(self.page, "view")
        safe_area = send(container, "safeAreaLayoutGuide")
        send(view, "setTranslatesAutoresizingMaskIntoConstraints:", None, (Bool,), False)
        scroll_view = send(view, "scrollView")
        send(scroll_view, "setContentInsetAdjustmentBehavior:", None, (c.c_long,), 2)
        send(container, "addSubview:", None, (P,), view)
        for edge in ("topAnchor", "bottomAnchor", "leadingAnchor", "trailingAnchor"):
            anchor = send(view, edge)
            constraint = send(anchor, "constraintEqualToAnchor:", P, (P,), send(safe_area, edge))
            send(constraint, "setActive:", None, (Bool,), True)

    def show_status(self):
        message = self.page_status or self.job_status
        if self.navigation_item:
            self.send(self.navigation_item, "setPrompt:", None, (P,), self.audio.string(message) if message else None)

    def set_page_status(self, message):
        self.page_status = message
        self.show_status()

    def set_job(self, status, message=""):
        def update():
            if self.download_button:
                self.send(self.download_button, "setEnabled:", None, (Bool,), status not in ("working", "saved"))
            self.job_status = message
            self.show_status()

        self.audio.main(update)

    def download_url(self):
        address = self.current_url()
        try:
            if urlsplit(address).path.startswith(("/looper/", "/node/")):
                return page_url(address)[0]
        except ValueError:
            pass
        return None

    def update_download_button(self):
        if self.download_button and self.navigation_item:
            button = self.download_button if self.download_url() else None
            if self.send(self.navigation_item, "rightBarButtonItem") != button:
                self.send(self.navigation_item, "setRightBarButtonItem:", None, (P,), button)

    def request_download(self):
        address = self.download_url()
        if not address:
            self.update_download_button()
            return
        self.pending_url = address
        self.dismiss()

    def dismiss(self):
        if self.visible and self.browser.view:
            # Run the dismissal outside the UIAction callback.
            system = self.audio.system
            dispatch = system.dispatch_async_f
            dispatch.argtypes, dispatch.restype = (P, P, P), None
            queue = c.addressof(c.c_byte.in_dll(system, "_dispatch_main_q"))
            dispatch(queue, self.browser.view, c.cast(_dismiss_tablist, P))

    def reload(self):
        self.needs_navigation = False
        self.set_page_status("Opening Tablist…")
        current = self.current_url()
        if not current or not self.send(self.browser.view, "reload"):
            self.browser.open(current or self.last_url)

    def button(self, label, callback):
        audio, send = self.audio, self.send
        handler = Block(audio, None, b"v@?@", lambda *_: callback())
        self.handlers.append(handler)
        action = send(audio.cls("UIAction"), "actionWithTitle:image:identifier:handler:", P,
                      (P, P, P, P), audio.string(label), None, None, handler.pointer)
        return send(send(audio.cls("UIBarButtonItem"), "alloc"), "initWithPrimaryAction:", P, (P,), action)

    def show(self):
        def prepare():
            audio, send = self.audio, self.send
            self.page = send(send(audio.cls("UIViewController"), "alloc"), "init")
            buttons = []
            try:
                send(self.page, "setTitle:", None, (P,), audio.string("Tablist"))
                self.navigation_item = send(self.page, "navigationItem")
                self.page_status = ""
                self.browser.prepare(Rect(0, 0, 0, 0))
                self.configure(self.browser.view)
                self.attach_browser()
                def add_button(label, callback):
                    button = self.button(label, callback)
                    buttons.append(button)
                    return button
                done = add_button("Done", self.dismiss)
                self.download_button = self.button("Download Looper", self.request_download)
                back = add_button("Back", lambda: send(self.browser.view, "goBack"))
                reload = add_button("Reload", self.reload)
                send(self.navigation_item, "setLeftBarButtonItem:", None, (P,), done)
                controls = (P * 2)(back, reload)
                toolbar = send(audio.cls("NSArray"), "arrayWithObjects:count:", P, (P, c.c_ulong), controls, 2)
                send(self.page, "setToolbarItems:", None, (P,), toolbar)
                self.controller = send(send(audio.cls("UINavigationController"), "alloc"),
                                       "initWithRootViewController:", P, (P,), self.page)
                send(self.controller, "setToolbarHidden:animated:", None, (Bool, Bool), False, False)
                send(self.controller, "setModalPresentationStyle:", None, (c.c_long,), 0)
                self.presentation = Block(audio, None, b"v@?", self.on_presented, ())
                self.handlers.append(self.presentation)
            finally:
                for button in buttons:
                    send(button, "release", None)

        def present():
            if self.visible:
                return
            presenter = self.presenter()
            if self.controller and presenter == self.controller:
                return
            if not self.controller:
                prepare()
            self.visible = True
            self.send(presenter, "presentViewController:animated:completion:",
                      None, (P, Bool, P), self.controller, True, self.presentation.pointer)

        try:
            self.audio.main(present)
        except BaseException:
            self.close()
            raise

    def on_presented(self, _block):
        if not self.visible:
            return
        if self.media_suspended:
            self.send(self.browser.view, "setAllMediaPlaybackSuspended:completionHandler:",
                      None, (Bool, P), False, None)
            self.media_suspended = False
        if self.needs_navigation:
            self.send(self.send(self.page, "view"), "layoutIfNeeded", None)
            self.needs_navigation = False
            if self.current_url():
                self.reload()
            else:
                self.browser.open(self.last_url)

    def hide(self):
        if not self.visible:
            return False
        self.visible = False
        current = self.current_url()
        if urlsplit(current).hostname in PAGE_HOSTS:
            self.last_url = current
        view = self.browser.view
        toggle = "setAllMediaPlaybackSuspended:completionHandler:"
        if self.send(view, "respondsToSelector:", Bool, (P,), self.audio.sel(toggle)):
            self.send(view, "pauseAllMediaPlaybackWithCompletionHandler:", None, (P,), None)
            self.send(view, toggle, None, (Bool, P), True, None)
            self.media_suspended = True
        else:
            pause = "document.querySelectorAll('audio,video').forEach(media => media.pause())"
            self.send(view, "evaluateJavaScript:completionHandler:", None, (P, P), self.audio.string(pause), None)
        self.send(self.controller, "dismissViewControllerAnimated:completion:", None, (Bool, P), True, None)
        return True

    def close(self):
        def dismiss():
            self.hide()
            if self.delegate:
                if self.observing_url:
                    self.send(self.browser.view, "removeObserver:forKeyPath:context:", None, (P, P, P),
                              self.delegate, self.audio.string("URL"), None)
                    self.observing_url = False
                self.send(self.browser.view, "setNavigationDelegate:", None, (P,), None)
                self.send(self.browser.view, "setUIDelegate:", None, (P,), None)
                content = self.send(self.send(self.browser.view, "configuration"), "userContentController")
                self.send(content, "removeScriptMessageHandlerForName:", None, (P,),
                          self.audio.string("tmloopPageTiming"))
                _tablist_windows.pop(self.browser.view, None)
                self.send(self.delegate, "release", None)
                self.delegate = None
            if self.controller:
                self.send(self.controller, "release", None)
                self.controller = None
            if self.page:
                self.send(self.page, "setToolbarItems:", None, (P,), None)
                self.send(self.navigation_item, "setLeftBarButtonItem:", None, (P,), None)
                self.send(self.navigation_item, "setRightBarButtonItem:", None, (P,), None)
                self.send(self.page, "release", None)
                self.page = self.navigation_item = None
            if self.download_button:
                self.send(self.download_button, "release", None)
                self.download_button = None
            for handler in self.handlers:
                handler.close()
            self.handlers.clear()
            self.presentation = None
            self.needs_navigation = True
            self.media_suspended = False
            self.browser.__exit__()

        if self.page or self.browser.view:
            self.audio.main(dismiss)
