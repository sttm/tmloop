"""Import public Tablist media into a local Looper Player package."""

from dataclasses import dataclass, field
from contextlib import ExitStack, nullcontext, suppress
from hashlib import sha256
from html import unescape
from html.parser import HTMLParser
from os import fstat
from pathlib import Path
import json
import platform
import re
from stat import S_ISREG
from tempfile import NamedTemporaryFile, mkdtemp
from threading import Event, Thread
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from unicodedata import category
import zipfile

from tmloop_lpak import (AUDIO_SUFFIXES, IMAGE_SUFFIXES, MANIFEST_LIMIT, audio_member,
                         metadata, package_track, read_member, write_package)
from tmloop_diagnostics import error_code

PAGE_HOSTS = {"tablist.net", "www.tablist.net"}
MEDIA_HOST = "files.tablist.net"
DOCUMENT_PREFIX = "projects/tablistnetv2/databases/(default)/documents/nodes/"
PAGE_LIMIT = 2 * 1024 * 1024
CATALOG_URL = "https://tablist.net/loopers"
MEDIA_LIMIT = 64 * 1024 * 1024
PREFETCH_MEDIA_LIMIT = 5 * 1024 * 1024
AUDIO_PATTERN = r"https://files\.tablist\.net/\d+/loops/[^\s<>\"']+"
COVER_PATTERN = r"https://files\.tablist\.net/\d+/[^<>\"'\n]+?\.(?:jpe?g|png|gif)"
LABELS = ("title", "name", "label", "loopName")


def split_https(value):
    parts = urlsplit(value.strip())
    if parts.scheme != "https" or parts.username is not None or parts.password is not None or parts.port not in (None, 443):
        raise ValueError("Use a public HTTPS Tablist URL.")
    return parts


def page_locator(path):
    match = re.fullmatch(r"/(looper|content|node)/([^/]+)/?", path)
    if not match:
        return None
    kind, raw = match.groups()
    value = unquote(raw)
    if kind == "node":
        return "node/" + value if re.fullmatch(r"[1-9][0-9]{0,17}", value) else None
    if not 0 < len(value) <= 160 or value in (".", "..") or any(
        char in "/\\?#" or category(char).startswith("C") for char in value
    ):
        return None
    return value if kind == "looper" else "content/" + value


def locator_url(locator):
    path = locator if "/" in locator else "looper/" + locator
    return "https://tablist.net/" + quote(path, safe="/")


def page_url(value):
    parts = split_https(value)
    locator = page_locator(parts.path) if parts.hostname in PAGE_HOSTS else None
    if not locator:
        raise ValueError("Paste a Tablist looper link using /looper/…, /node/<id>, or /content/….")
    return locator_url(locator), locator


def media_url(value, folder=None):
    if not isinstance(value, str):
        return None
    value = unescape(value.strip()).replace("\\/", "/")
    if value.startswith("//"):
        value = "https:" + value
    path = value.lstrip("/")
    if value and not value.startswith("https://"):
        if re.match(r"^\d+/", path):
            value = f"https://{MEDIA_HOST}/" + path
        elif folder and not any(symbol in path for symbol in (":", "\\", "?", "#")):
            suffix = Path(path).suffix.lower()
            if suffix in AUDIO_SUFFIXES and "/" not in path:
                path = "loops/" + path
            value = f"https://{MEDIA_HOST}/{folder}/{path}"
        else:
            return None
    try:
        parts = split_https(value)
    except ValueError:
        return None
    path = unquote(parts.path)
    match = re.fullmatch(r"/(\d+)/(?:((?:loops)/))?([^/\x00-\x1f\\]+)", path)
    if not match or parts.hostname != MEDIA_HOST or (folder and match[1] != folder):
        return None
    suffix = Path(match[3]).suffix.lower()
    if (match[2] and suffix not in AUDIO_SUFFIXES) or (not match[2] and suffix not in IMAGE_SUFFIXES):
        return None
    return "https://" + MEDIA_HOST + quote(path, safe="/"), match[1], suffix


@dataclass
class Looper:
    title: str
    artist: str
    cover: str | None
    tracks: list
    slug: str | None = None
    node_id: str | None = None
    track_sizes: dict = field(default_factory=dict)


class TablistNodeError(ValueError):
    """A complete, matching node cannot be imported."""


class TablistPageNotFound(TablistNodeError):
    """The site reported that the requested address is missing."""


class TablistVerificationRequired(ValueError):
    """The site is waiting for an interactive browser check."""

    def __init__(self):
        super().__init__("Tablist is waiting for browser verification. Tap Verify on Tablist, then retry.")


class Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = self.cover = ""
        self.audio = []

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "meta":
            key, value = attrs.get("property"), attrs.get("content") or ""
            if key == "og:title":
                self.title = value
            if key == "og:image":
                self.cover = value
        if tag == "img" and "nodeImage" in (attrs.get("class") or "").split():
            self.cover = attrs.get("src") or self.cover
        if tag in ("audio", "source", "a"):
            parsed = media_url(attrs.get("src") or attrs.get("href"))
            if parsed and parsed[2] in AUDIO_SUFFIXES:
                self.audio.append((attrs.get("data-title") or attrs.get("title") or "", parsed[0]))


def walk(value):
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def decode_firestore(value):
    if not isinstance(value, dict):
        return value
    if "mapValue" in value:
        return {k: decode_firestore(v) for k, v in value["mapValue"].get("fields", {}).items()}
    if "arrayValue" in value:
        return [decode_firestore(v) for v in value["arrayValue"].get("values", [])]
    for key in ("stringValue", "booleanValue", "integerValue", "doubleValue", "nullValue", "referenceValue"):
        if key in value:
            return value[key]
    return {k: decode_firestore(v) for k, v in value.items()}


def json_values(text):
    parser = json.JSONDecoder()
    # WebChannel prepends decimal lengths outside each JSON frame.
    for match in re.finditer(r"(?m)^\s*([\[{])", text):
        try:
            value, _ = parser.raw_decode(text, match.start(1))
            yield value
        except (ValueError, RecursionError):
            continue


def plain_label(value, limit=160):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def pick_label(fields, keys):
    for key in keys:
        value = plain_label(fields.get(key))
        if value:
            return value
    return ""


def node_slug(fields):
    paths = fields.get("paths")
    for path in [fields.get("path"), *(paths if isinstance(paths, list) else [])]:
        if isinstance(path, str) and (locator := page_locator("/" + path.lstrip("/"))):
            if not locator.startswith("node/"):
                return locator
    return None


def tablist_node(fields, folder, slug):
    """Read the published looper and preserve the order of its loops array."""
    if fields.get("type") != "looper":
        raise TablistNodeError("This Tablist page is not a looper.")
    if fields.get("published") is False:
        raise TablistNodeError("The Tablist looper is unpublished.")
    covers = (
        media_url(image.get(key), folder)
        for image in fields.get("images", [])
        if isinstance(image, dict) and image.get("display") is not False
        for key in ("path800", "url800", "path", "url", "path500", "url500")
    )
    cover = next((parsed[0] for parsed in covers if parsed and parsed[2] in IMAGE_SUFFIXES), None)
    tracks, sizes = [], {}
    # Tablist's public looper renders its embedded loops even when they are
    # flagged unpublished as individual entries.
    for loop in fields.get("loops", []):
        if not isinstance(loop, dict):
            continue
        parsed = media_url(loop.get("path"), folder) or media_url(loop.get("url"), folder)
        if parsed and parsed[2] in AUDIO_SUFFIXES:
            tracks.append((pick_label(loop, ("name", "ogName")) or f"Loop {len(tracks) + 1:02d}", parsed[0]))
            size = str(loop.get("size", ""))
            if re.fullmatch(r"[1-9][0-9]{0,8}", size):
                sizes[parsed[0]] = int(size)
    if not tracks:
        raise TablistNodeError("Firestore returned the looper but its track list has no supported audio links.")
    # The author field identifies the uploader. The artist is a separate tag.
    artists = {
        plain_label(tag.get("name")) for tag in fields.get("tags", [])
        if isinstance(tag, dict) and str(tag.get("path", "")).strip("/").startswith("artist/")
    } - {""}
    artist = pick_label(fields, ("artist",)) or (artists.pop() if len(artists) == 1 else "")
    canonical = node_slug(fields)
    return Looper(pick_label(fields, ("title",)) or (canonical or slug).replace("-", " "),
                  artist, cover, tracks, canonical, folder, sizes)


def parse_metadata(text, slug):
    requested_node = slug.removeprefix("node/") if slug.startswith("node/") else None
    source = [text] if isinstance(text, dict) else list(json_values(text))
    documents = []
    for root in source:
        for entry in walk(root):
            if not isinstance(entry, dict) or not isinstance(entry.get("fields"), dict):
                continue
            name = entry.get("name")
            if isinstance(name, str) and name.startswith(DOCUMENT_PREFIX):
                folder = name.removeprefix(DOCUMENT_PREFIX)
                if folder.isdigit():
                    documents.append((folder, decode_firestore(entry["fields"])))
    for folder, fields in documents:
        if (folder == requested_node if requested_node else node_slug(fields) == slug):
            return tablist_node(fields, folder, slug)
    if (requested_node and documents) or any(
        fields.get("type") == "looper" and isinstance(fields.get("path"), str) for _, fields in documents
    ):
        raise ValueError("The Firestore response belongs to a different Tablist looper.")
    if isinstance(text, dict):
        text = json.dumps(text)
    clean = unescape(text).replace("\\/", "/")
    clean = re.sub(r"\\u(002[Ff]|0020|0026)", lambda m: chr(int(m[1], 16)), clean)
    page = Page()
    page.feed(clean)
    default_title = f"Looper {requested_node}" if requested_node else slug.replace("-", " ")
    preferred = media_url(page.cover, requested_node)
    if not preferred:
        preferred = next((parsed for match in re.finditer(COVER_PATTERN, clean, re.I)
                          if (parsed := media_url(match[0], requested_node))), None)
    folder = preferred[1] if preferred else requested_node
    normalized = lambda value: re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    candidates = [doc for doc in documents if doc[0] == folder or any(
        isinstance(value, str) and normalized(value).endswith(slug.lower())
        for value in doc[1].values())]
    if candidates:
        document = candidates[0]
    elif len({entry[0] for entry in documents}) == 1:
        document = documents[0]
    else:
        document = None

    title, artist = plain_label(page.title) or default_title, ""
    cover, tracks = preferred[0] if preferred else None, []
    if document:
        folder, fields = document
        if preferred and preferred[1] != folder:
            cover = None
    else:
        fields = next((value for value in source if isinstance(value, dict) and "tracks" in value), {})
    title = pick_label(fields, ("title", "name", "nodeTitle")) or title
    artist = pick_label(fields, ("artist", "author", "creator", "username"))
    for value in walk(fields):
        if isinstance(value, dict):
            label = pick_label(value, LABELS)
            for element in value.values():
                parsed = media_url(element, folder)
                if parsed and parsed[2] in AUDIO_SUFFIXES:
                    tracks.append((label, parsed[0]))
        elif isinstance(value, str):
            parsed = media_url(value, folder)
            if parsed:
                if not cover and parsed[2] in IMAGE_SUFFIXES:
                    cover = parsed[0]
                elif parsed[2] in AUDIO_SUFFIXES:
                    tracks.append(("", parsed[0]))

    seen = {}
    for label, url in [*tracks, *page.audio, *(("", match[0]) for match in re.finditer(AUDIO_PATTERN, clean))]:
        parsed = media_url(url, folder)
        if not parsed:
            continue
        if folder is None:
            folder = parsed[1]
        if parsed[0] not in seen or (label and not seen[parsed[0]]):
            seen[parsed[0]] = plain_label(label)
    if not seen:
        raise ValueError("No Tablist audio links found.")
    if cover and not media_url(cover, folder):
        cover = None
    return Looper(title, artist, cover, [(name or f"Loop {i:02d}", url)
                                        for i, (url, name) in enumerate(seen.items(), 1)],
                  node_id=folder)


class PublicRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        original = split_https(req.full_url).hostname
        target = split_https(newurl)
        if target.hostname != original and not (target.hostname in PAGE_HOSTS and original in PAGE_HOSTS):
            raise ValueError("Tablist redirected outside its public hosts.")
        if target.hostname == MEDIA_HOST and not media_url(newurl):
            raise ValueError("Tablist redirected to an invalid media URL.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, limit, stop, path=None, *, log=None):
    request = Request(url, headers={"User-Agent": "TM Loop", "Accept": "*/*"})
    deadline = monotonic() + 120
    source = "Direct media" if path else "Direct page"
    try:
        with build_opener(PublicRedirects()).open(request, timeout=8) as response:
            if log:
                log(f"{source} HTTP {response.status}, type={response.headers.get_content_type()}")
            output = path.open("wb") if path else None
            chunks, size = [], 0
            try:
                while not stop.is_set():
                    if monotonic() >= deadline:
                        raise TimeoutError("The download took too long.")
                    chunk = response.read1(65536)
                    if not chunk:
                        return b"".join(chunks) if output is None else None
                    size += len(chunk)
                    if size > limit:
                        raise ValueError("A Tablist file exceeds the download size limit.")
                    if output:
                        output.write(chunk)
                    else:
                        chunks.append(chunk)
                raise InterruptedError("Download cancelled.")
            finally:
                if output:
                    output.close()
    except HTTPError as error:
        if log:
            challenge = error.headers and error.headers.get("cf-mitigated") == "challenge"
            log(f"{source} HTTP {error.code}" + (" (Cloudflare challenge)" if challenge else ""))
        if error.code in (401, 403):
            raise ValueError("Tablist denied public access.") from error
        raise ValueError(f"Tablist download failed (HTTP {error.code}).") from error
    except (URLError, TimeoutError) as error:
        if log:
            reason = error.reason if isinstance(error, URLError) else error
            log(f"{source} connection error: {type(reason).__name__}")
        raise ValueError(f"Unable to reach Tablist: {error.reason if isinstance(error, URLError) else error}") from error


def source_urls(root, cache=None):
    sources = {}
    checked = {}
    for existing in sorted(root.iterdir(), key=lambda path: path.name.casefold()):
        if existing.suffix.lower() != ".lpak":
            continue
        try:
            stat = existing.lstat()
            if not S_ISREG(stat.st_mode):
                continue
            stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            prior = cache.get(existing.name) if cache is not None else None
            if prior and prior[0] == stamp:
                urls = prior[1]
            else:
                with zipfile.ZipFile(existing) as archive:
                    project = json.loads(read_member(archive, "project.json", MANIFEST_LIMIT)).get("project") or {}
                urls = []
                source = project.get("source")
                if isinstance(source, str):
                    with suppress(ValueError):
                        urls.append(page_url(source)[0])
                node_id = project.get("sourceNode")
                if urls and isinstance(node_id, str) and re.fullmatch(r"[1-9][0-9]{0,17}", node_id):
                    urls.append("https://tablist.net/node/" + node_id)
            checked[existing.name] = (stamp, urls)
            for url in urls:
                sources.setdefault(url, existing.name)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, zipfile.BadZipFile):
            continue
    if cache is not None:
        cache.clear()
        cache.update(checked)
    return sources


def copy_to_library(archive, root, basename, progress, stop):
    """Keep the library entry invisible until the complete local archive is copied."""
    size = archive.stat().st_size
    copied = 0
    next_report = 8 * 1024 * 1024
    partial = None
    try:
        progress("Copying LPAK to the library…")
        with archive.open("rb") as source, NamedTemporaryFile(
            mode="wb", prefix=".tmloop-", suffix=".part", dir=root, delete=False
        ) as output:
            partial = Path(output.name)
            while chunk := source.read(1024 * 1024):
                if stop.is_set():
                    raise InterruptedError("Download cancelled.")
                output.write(chunk)
                copied += len(chunk)
                if copied >= next_report:
                    progress(f"Copying LPAK to the library ({round(100 * copied / size)}%)…")
                    next_report = copied + 8 * 1024 * 1024
            output.flush()
            stat = fstat(output.fileno())
        if copied != size or stat.st_size != size:
            raise OSError("The LPAK copy is incomplete.")
        if stop.is_set():
            raise InterruptedError("Download cancelled.")
        destination = root / f"{basename}.lpak"
        suffix = 2
        while destination.exists() or destination.is_symlink():
            destination = root / f"{basename}-{suffix}.lpak"
            suffix += 1
        progress("Publishing LPAK in the library…")
        partial.rename(destination)
        partial = None
        return destination, [stat.st_size, stat.st_mtime_ns]
    finally:
        if partial is not None:
            with suppress(OSError):
                partial.unlink(missing_ok=True)


def remove_scratch_file(remove):
    with suppress(OSError):
        remove()


def import_looper(root, url, progress, stop, browser=None, log=None, saved=None,
                  scratch=None, diagnostics=None, source_cache=None):
    trace = log or (lambda _: None)
    url, slug = page_url(url)
    sources = source_urls(root, source_cache)

    def reuse(name):
        trace("Using existing LPAK.")
        if saved:
            saved(name, reused=True)
        return name

    if url in sources:
        return reuse(sources[url])
    node_id = slug.removeprefix("node/") if slug.startswith("node/") else None
    progress("Reading Tablist…")
    def open_browser():
        if not browser.view:
            progress("Opening Tablist in WebKit…")
            browser.open(url)

    def get_media(address, limit, destination):
        if browser and browser.view:
            browser.download(address, limit, destination)
            return
        try:
            if log:
                fetch(address, limit, stop, destination, log=log)
            else:
                fetch(address, limit, stop, destination)
        except ValueError:
            if not browser:
                raise
            open_browser()
            trace("Direct media request failed; using WebKit.")
            browser.wait_for(lambda: browser.evaluate("true"), 15, "The Tablist browser page did not open.")
            browser.download(address, limit, destination)

    def read_document(timeout=45):
        return browser.document(lambda response: parse_metadata(response, slug), trace,
                                path=unquote(urlsplit(url).path).lstrip("/"), node=node_id,
                                timeout=timeout)

    if not browser:
        response = fetch(url, PAGE_LIMIT, stop, log=log)
        info = parse_metadata(response.decode("utf-8", "replace"), slug)
    else:
        open_browser()
        try:
            info = read_document(24 if node_id else 45)
        except TablistNodeError as error:
            if not node_id or not isinstance(error, TablistPageNotFound):
                raise
            trace("Trying the public node lookup from Tablist's looper page.")
            browser.open(CATALOG_URL)
            info = read_document()
    canonical = locator_url(info.slug) if info.slug else url
    alias = "https://tablist.net/node/" + info.node_id if info.node_id else None
    existing = sources.get(canonical) or sources.get(alias)
    if existing:
        return reuse(existing)
    basename = (info.slug or slug).replace("/", "-")
    trace(f"Metadata resolved: {len(info.tracks)} tracks, cover={'yes' if info.cover else 'no'}.")
    if len(info.tracks) > 256:
        raise ValueError("The looper contains too many tracks.")

    queued = 0

    def prefetch_until(end):
        nonlocal queued
        if browser and browser.view:
            batch = [url for _, url in info.tracks[queued:end]
                     if 0 < info.track_sizes.get(url, 0) <= PREFETCH_MEDIA_LIMIT]
            if batch:
                browser.prefetch(batch, PREFETCH_MEDIA_LIMIT)
            queued = end

    with ExitStack() as cleanup:
        work = Path(mkdtemp(prefix="tmloop-import-", dir=scratch))
        cleanup.callback(remove_scratch_file, work.rmdir)
        cover = None
        images = []
        if info.cover:
            prefetch_until(2)
            progress("Downloading cover…")
            cover = work / ("cover" + media_url(info.cover)[2])
            cleanup.callback(remove_scratch_file, cover.unlink)
            get_media(info.cover, 16 * 1024 * 1024, cover)
            from swflibrary import image_size
            cover_data = cover.read_bytes()
            if not image_size(cover_data):
                raise ValueError("Tablist returned an invalid cover image.")
            images.append(cover_data)
        tracks, records, total = [], [], 0
        for index, (title, media) in enumerate(info.tracks, 1):
            prefetch_until(index + 2)
            progress(f"Downloading loop {index} of {len(info.tracks)}…")
            audio = work / (f"{index:03d}" + media_url(media)[2])
            cleanup.callback(remove_scratch_file, audio.unlink)
            get_media(media, MEDIA_LIMIT, audio)
            total += audio.stat().st_size
            if total > 512 * 1024 * 1024:
                raise ValueError("The complete looper exceeds the download size limit.")
            duration, digest = downloaded_audio(audio)
            if duration is None:
                raise ValueError(f"Tablist returned invalid audio for loop {index}.")
            tracks.append((title, audio))
            records.append(package_track(index, title, audio_member(index, audio.suffix), digest, duration))
        progress("Packing LPAK…")
        pending = work / "looper.lpak"
        cleanup.callback(remove_scratch_file, pending.unlink)
        def pack_progress(index, count):
            if stop.is_set():
                raise InterruptedError("Download cancelled.")
            if index == 1 or index == count or index % 8 == 0:
                progress(f"Packing LPAK ({index}/{count} tracks)…")

        with zipfile.ZipFile(pending, "w", zipfile.ZIP_STORED) as archive:
            write_package(archive, info.title, info.artist, canonical, cover, tracks,
                          source_node=info.node_id, progress=pack_progress)
        trace(f"LPAK built locally ({pending.stat().st_size:,} bytes).")
        destination, stamp = copy_to_library(pending, root, basename, progress, stop)
        if diagnostics:
            diagnostics("import archive published, removing staging files")
    if diagnostics:
        diagnostics("import staging files cleanup returned")
    if saved:
        project = {"name": info.title, "artist": info.artist}
        saved(destination.name, prepared=(stamp, project, records, images))
    return destination.name


def downloaded_audio(path):
    contents = path.read_bytes()
    return metadata(contents, path.name)[0], sha256(contents).digest()


class ImportJob:
    def __init__(self, root, wake, browser_factory=None, state_file=None, indexer=None, trace=None):
        self.root, self.wake, self.browser_factory = root, wake, browser_factory
        self.stop = Event()
        self.thread = None
        self.state = None
        self.started = 0
        self.state_file = state_file
        self.indexer = indexer
        self.indexed = None
        self.trace = trace or (lambda _: None)
        self.source_cache = {}

    def set_state(self, state):
        written = False
        if self.state_file is not None:
            from swflibrary import write_json
            try:
                write_json(self.state_file, state)
                written = True
            except OSError as error:
                # The host can still publish the in-memory state.
                self.trace(f"import status write failed {error_code(error)}")
        self.state = state
        return written

    def update(self, status, message, filename=None, line=None, *, notify=True):
        entry = f"+{monotonic() - self.started:05.1f}s  {line or message}"
        entries = self.state["log"]
        if len(entries) >= 160:
            entries = entries[:3] + ["… earlier entries omitted …"] + entries[-155:]
        if status != "working":
            self.trace(f"import status {status}")
        written = self.set_state({**self.state, "status": status, "message": message, "filename": filename,
                                  "log": [*entries, entry]})
        if notify and (status == "error" or not written):
            self.wake("download-progress")

    def log(self, line):
        self.update("working", self.state["message"], line=line)

    def start(self, url):
        if self.thread and self.thread.is_alive():
            raise ValueError("A download is already in progress.")
        normalized, _ = page_url(url)
        self.stop.clear()
        self.indexed = None
        self.started = monotonic()
        self.set_state({"id": self.started, "status": "working", "message": "Starting download…",
                        "log": [f"TM Loop Tablist import | {platform.system()} {platform.release()}", normalized]})

        def run():
            committed = False
            self.trace("import worker begin")

            def saved(name, reused=False, prepared=None):
                nonlocal committed
                committed = True
                self.trace(f"import archive available reused={reused}")
                self.state = {**self.state, "filename": name, "reused": reused}
                self.indexed = self.indexer(name, prepared) if self.indexer else None
                self.trace("import entry prepared")
                message = "Found an existing LPAK." if reused else "LPAK saved."
                self.update("saved", message, name)
                queued = self.wake("download-finished")
                self.trace(f"import completion wake queued={queued is True}")

            try:
                with (self.browser_factory(self.stop) if self.browser_factory else nullcontext()) as browser:
                    import_looper(self.root, url, lambda message: self.update("working", message),
                                  self.stop, browser, self.log, saved,
                                  scratch=self.state_file.parent if self.state_file else None,
                                  diagnostics=self.trace, source_cache=self.source_cache)
                    self.trace("import files cleaned, leaving browser context")
                self.trace("import browser context exited")
            except Exception as error:
                self.trace(f"import worker failed {error_code(error)}")
                if committed:
                    self.update("error", "LPAK saved. Retry this link to add it to the library.", self.state["filename"],
                                line=f"Library update failed: {type(error).__name__}")
                    return
                if isinstance(error, OSError):
                    line = f"{type(error).__name__}, errno={error.errno}"
                elif str(error).startswith("Unable to reach Tablist:"):
                    line = "Unable to reach Tablist. See connection error above."
                elif isinstance(error, ValueError):
                    line = str(error)
                else:
                    line = type(error).__name__
                self.update("error", str(error), line="Failed: " + line)
            finally:
                self.trace("import worker exited")

        self.thread = Thread(target=run, name="Tablist download")
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()

