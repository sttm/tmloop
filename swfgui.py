#!/usr/bin/env python3
"""Open a folder of SWF and LPAK loopers in a-Shell's Internal Browser."""

import argparse
from collections import OrderedDict
import contextlib
import ctypes as c
import json
import math
import os
from pathlib import Path
import queue
import re
import sys
from tempfile import TemporaryDirectory

from swflibrary import Library, write_json
from swfnative import NativePlayer
from tmloop_analysis import AnalysisCache, prepare_package_sample, prepare_sample
from tmloop_diagnostics import Diagnostics, LOG_NAME, error_code
from tmloop_render import LoopRender
from tmloop_lpak import render_package_audio
from tmloop_tablist import ImportJob, PAGE_LIMIT
from tmloop_webkit import TablistBrowser, TablistWindow
from swfplay import AppleAudio, P, read_sounds, render_wave, run_ashell


class Kevent(c.Structure):
    _fields_ = [("ident", c.c_size_t), ("filter", c.c_int16), ("flags", c.c_uint16),
                ("fflags", c.c_uint32), ("data", c.c_ssize_t), ("udata", P)]


class Timespec(c.Structure):
    _fields_ = [("tv_sec", c.c_long), ("tv_nsec", c.c_long)]


class Inbox:
    """Wake on a completed WebKit request or a native remote command."""

    def __init__(self, directory):
        self.directory = directory
        self.events = queue.SimpleQueue()
        self.open = False
        self.fds = []
        self.lib = c.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        self.lib.kqueue.argtypes, self.lib.kqueue.restype = [], c.c_int
        self.lib.kevent.argtypes = (c.c_int, c.POINTER(Kevent), c.c_int,
                                   c.POINTER(Kevent), c.c_int, P)
        self.lib.kevent.restype = c.c_int
        try:
            self.kq = self.check(self.lib.kqueue())
            self.fds.append(self.kq)
            folder = os.open(directory, os.O_RDONLY)
            self.fds.append(folder)
            self.reader, self.writer = os.pipe()
            self.fds.extend((self.reader, self.writer))
            os.set_blocking(self.reader, False)
            os.set_blocking(self.writer, False)
            # EVFILT_VNODE/NOTE_WRITE for files, EVFILT_READ for remote events.
            changes = (Kevent * 2)(Kevent(folder, -4, 0x21, 2, 0, None),
                                    Kevent(self.reader, -1, 0x21, 0, 0, None))
            self.check(self.lib.kevent(self.kq, changes, 2, None, 0, None))
            self.open = True
        except BaseException:
            self.close()
            raise

    @staticmethod
    def check(result):
        if result < 0:
            code = c.get_errno()
            raise OSError(code, os.strerror(code))
        return result

    def put(self, action):
        if not self.open:
            return False
        self.events.put(action)
        try:
            os.write(self.writer, b"x")
        except BlockingIOError:
            pass  # An unread byte already wakes the receiver.
        except OSError:
            return False
        return True

    def wait(self, *, importing=False):
        event = Kevent()
        timeout = c.byref(Timespec(1, 0)) if importing else None
        try:
            count = self.check(self.lib.kevent(self.kq, None, 0, c.byref(event), 1, timeout))
        except InterruptedError:
            return
        if count and event.ident == self.reader:
            with contextlib.suppress(BlockingIOError):
                os.read(self.reader, 4096)

    def close(self):
        self.open = False
        for fd in reversed(self.fds):
            os.close(fd)
        self.fds.clear()


SORT_MODES = ("number", "bpm", "key")
NATURAL_NOTES = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def key_rank(value):
    match = re.fullmatch(r"([A-G])([#b]?) (major|minor)", value or "")
    if not match:
        return (12, 0)
    note, accidental, mode = match.groups()
    return ((NATURAL_NOTES[note] + {"": 0, "#": 1, "b": -1}[accidental]) % 12,
            int(mode == "minor"))


def ordered_tracks(tracks, mode):
    if mode == "bpm":
        return sorted(tracks, key=lambda track: (track.get("analysis") or {}).get("bpm") or math.inf)
    if mode == "key":
        return sorted(tracks, key=lambda track: key_rank((track.get("analysis") or {}).get("key")))
    return tracks


class Host:
    def __init__(self, audio, native, library, session, cache_directory=None, wake=None, trace=None):
        self.audio, self.native, self.library = audio, native, library
        self.session = session
        self.entries = {}
        self.catalog_revision = 0
        self.published_state = None
        config = cache_directory or library.storage
        self.analysis = AnalysisCache(config, library.storage)
        notify = wake or (lambda _: None)
        self.notify = notify
        self.trace = trace or (lambda _: None)
        self.tablist = None
        self.tablist_job = None
        browser_factory = lambda stop: TablistBrowser(audio, stop)
        self.importer = ImportJob(library.root, notify, browser_factory,
                                  session / "download.json", self.index_import, self.trace)
        self.settings_path = config / "settings.json"
        try:
            settings = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            settings = {}
        self.reset_speed_on_switch = isinstance(settings, dict) and settings.get("resetSpeedOnSwitch") is True
        self.asset = self.track = None
        self.sound_key = None
        self.sounds = {}
        self.wave_cache = OrderedDict()
        self.render = LoopRender(session)
        self.sort_mode = "number"
        self.playing = self.resume_after_interruption = self.closed = False
        self.error = ""
        self.scan()

    def scan(self):
        self.trace("library scan begin")
        items, errors = self.library.scan(list(self.entries.values()))
        for item in items:
            self.restore_analysis(item)
        self.entries = {item["key"]: item for item in items}
        self.library_errors = errors
        if self.asset and self.asset["key"] in self.entries:
            refreshed = self.entries[self.asset["key"]]
            track = next((track for track in refreshed["tracks"] if track["id"] == self.track["id"]), None)
            if track:
                self.asset, self.track = refreshed, track
        self.publish_catalog()
        self.trace(f"library scan complete items={len(items)} errors={len(errors)}")

    def restore_analysis(self, item):
        estimates = self.analysis.read(item)
        for track in item["tracks"]:
            if str(track["id"]) in estimates:
                track["analysis"] = estimates[str(track["id"])]
        return estimates

    def index_import(self, name, prepared):
        if prepared is None:
            existing = next((item for item in self.entries.values() if item["filename"] == name), None)
            if existing is not None:
                return existing
        return self.library.inspect_import(name, prepared)

    def publish_catalog(self):
        write_json(self.session / "catalog.json", {"items": list(self.entries.values()), "errors": self.library_errors})
        self.catalog_revision += 1

    def lookup_track(self, key, track_id):
        item = self.entries.get(key)
        if not item:
            raise ValueError("This looper is missing. Restart TM Loop to reload the library.")
        track = next((track for track in item["tracks"] if track["id"] == track_id), None)
        if track is None or not track["playable"]:
            raise ValueError("This loop cannot be played.")
        return item, track

    def sound(self, key, track_id):
        if self.sound_key != key:
            self.sounds = {sound.id: sound for sound in read_sounds(self.library.paths[key])}
            self.sound_key = key
        return self.sounds[track_id]

    def decode_track(self, key, track, output):
        if "member" in track:
            render_package_audio(self.library.paths[key], track, output, self.session)
        else:
            render_wave(self.sound(key, track["id"]), output, self.session)

    def analysis_sample(self, key, track):
        wav = self.wave_cache.get((key, track["id"]))
        if wav:
            return prepare_sample(None, self.session, wav)
        if "member" not in track:
            return prepare_sample(self.sound(key, track["id"]), self.session)
        return prepare_package_sample(self.library.paths[key], track, self.session)

    def play_track(self, key, track_id):
        item, track = self.lookup_track(key, track_id)
        cache_key = key, track_id
        if cache_key not in self.wave_cache:
            output = self.session / f"{key}-{track_id}.wav"
            self.trace(f"audio decode begin format={item['format']}")
            self.decode_track(key, track, output)
            self.trace("audio decode complete")
            self.wave_cache[cache_key] = output
            if len(self.wave_cache) > 3:
                _, old = self.wave_cache.popitem(last=False)
                old.unlink(missing_ok=True)
        self.wave_cache.move_to_end(cache_key)
        changed = not self.track or (self.asset["key"], self.track["id"]) != cache_key
        speed = 1.0 if self.reset_speed_on_switch and changed else None
        self.trace("audio native load begin")
        self.audio.main(lambda: self.native.load(self.wave_cache[cache_key], speed=speed))
        self.trace("audio native load complete")
        self.asset, self.track = item, track
        self.render.discard()
        self.playing = True
        self.resume_after_interruption = False
        self.metadata()
        self.trace("audio metadata complete")

    def playlist(self):
        tracks = [track for track in self.asset["tracks"] if track["playable"]] if self.asset else []
        return ordered_tracks(tracks, self.sort_mode)

    def metadata(self):
        if self.asset and self.track:
            item, track, tracks = self.asset, self.track, self.playlist()
            cover = self.library.covers / item["cover"]
            self.audio.main(lambda: self.native.now_playing(item, track, tracks.index(track), len(tracks), cover))

    def action(self, payload):
        action = payload.get("action")
        if action == "select":
            self.play_track(payload["key"], payload["id"])
        elif action in ("next", "previous"):
            tracks = self.playlist()
            if tracks:
                position = tracks.index(self.track) + (1 if action == "next" else -1)
                self.play_track(self.asset["key"], tracks[position % len(tracks)]["id"])
        elif action in ("play", "pause", "toggle"):
            if self.track:
                requested = action == "play" or (action == "toggle" and not self.playing)
                if requested != self.playing:
                    self.audio.main(self.native.play if requested else self.native.pause)
                    self.playing = requested
                    self.metadata()
                self.resume_after_interruption = False
        elif action == "analysis-status":
            item = self.entries.get(payload["key"])
            current = self.track if self.asset is item else None
            previous = current.get("analysis") if current else None
            estimates = self.restore_analysis(item) if item else {}
            if current and current.get("analysis") != previous:
                self.metadata()
            return {"estimates": estimates}
        elif action in ("analysis-sample", "analysis-save"):
            key, track_id = payload["key"], payload["id"]
            item, track = self.lookup_track(key, track_id)
            stat = self.library.paths[key].stat()
            if item["stamp"] != [stat.st_size, stat.st_mtime_ns]:
                raise ValueError("The looper has changed. Restart TM Loop to reload the library.")
            previous = track.get("analysis")
            if previous is None:
                cached = self.analysis.get(track)
                if cached is not None:
                    track["analysis"] = cached
            if "analysis" not in track:
                if action == "analysis-sample":
                    return {"sample": self.analysis_sample(key, track)}
                self.analysis.save(track, payload["result"])
            if (self.asset and self.asset["key"] == key and self.track["id"] == track_id
                    and track["analysis"] != previous):
                self.track = track
                self.metadata()
            return {"estimates": track["analysis"]}
        elif action == "sort":
            mode = payload.get("mode")
            if mode not in SORT_MODES:
                raise ValueError("Unknown loop sort order.")
            self.sort_mode = mode
            self.metadata()
        elif action == "reset-speed-setting":
            enabled = payload.get("enabled")
            if type(enabled) is not bool:
                raise ValueError("Invalid reset speed setting.")
            write_json(self.settings_path, {"resetSpeedOnSwitch": enabled})
            self.reset_speed_on_switch = enabled
        elif action in ("render-input", "render-apply", "render-discard"):
            return self.render_action(action, payload)
        elif action == "speed":
            ratio = float(payload["ratio"])
            if not math.isfinite(ratio) or not 0.5 <= ratio <= 2:
                raise ValueError("Speed must be between 0.50 and 2.00.")
            if ratio == self.native.speed:
                return {}
            self.render.discard()

            def adjust():
                if self.native.rendered:
                    source = self.wave_cache[(self.asset["key"], self.track["id"])]
                    self.native.load(source, preserve=True)
                self.native.set_speed(ratio)

            self.audio.main(adjust)
            self.metadata()
        elif action == "interrupted":
            self.resume_after_interruption = self.playing
            self.playing = self.native.playing = False
            self.metadata()
        elif action in ("resume", "interruption-ended"):
            if action == "resume" and self.resume_after_interruption:
                self.audio.main(lambda: self.native.play(reschedule=True))
                self.playing = True
                self.metadata()
            self.resume_after_interruption = False
        elif action == "tablist-open":
            if not self.native.mobile:
                raise ValueError("Tablist browsing is available in a-Shell on iOS.")
            if self.playing:
                self.audio.main(self.native.pause)
                self.playing = False
                self.metadata()
            if self.tablist is None:
                self.tablist = TablistWindow(self.audio, self.notify, self.trace)
            self.tablist.show()
            self.tablist_job = None
        elif action in ("download", "tablist-download"):
            if action == "download":
                url = payload.get("url")
                if not isinstance(url, str) or len(url) > 2048:
                    raise ValueError("Paste a valid Tablist looper link.")
                self.importer.start(url)
            elif self.tablist and self.tablist.pending_url:
                url, self.tablist.pending_url = self.tablist.pending_url, None
                try:
                    self.importer.start(url)
                except ValueError:
                    if not self.importer.state or self.importer.state["status"] not in ("working", "saved"):
                        raise
        elif action == "tablist-dismissed":
            pass
        elif action in ("download-finished", "download-register"):
            job = self.importer.state
            if not job or job["status"] != "saved":
                return {}
            saved = job["filename"]
            if action == "download-register" and payload.get("filename") != saved:
                return {}
            try:
                item = self.importer.indexed
                if not item or item["filename"] != saved:
                    raise ValueError("The archive is missing from the library index.")
                self.library.paths[item["key"]] = self.library.root / saved
                for key in [key for key, entry in self.entries.items() if entry["filename"] == saved and key != item["key"]]:
                    self.entries.pop(key)
                    self.library.paths.pop(key, None)
                self.entries[item["key"]] = item
                self.entries = dict(sorted(self.entries.items(), key=lambda entry: entry[1]["filename"].casefold()))
                self.library_errors = [error for error in self.library_errors if not error.startswith(saved + " — ")]
                self.trace(f"import catalog write begin items={len(self.entries)}")
                self.publish_catalog()
                self.trace(f"import catalog write complete revision={self.catalog_revision}")
            except Exception as error:
                self.trace(f"import catalog failed {error_code(error)}")
                self.importer.update("error", "LPAK saved. Retry this link to add it to the library.", saved,
                                     line=f"Library update failed: {type(error).__name__}", notify=False)
            else:
                message = "Already in the library" if job.get("reused") else "Added to the library"
                self.importer.update("done", message, saved, notify=False)
        elif action == "download-progress":
            pass
        elif action == "refresh":
            self.scan()
            job = self.importer.state
            if job and job["status"] == "error" and any(
                item["filename"] == job.get("filename") for item in self.entries.values()
            ):
                message = "Already in the library" if job.get("reused") else "Added to the library"
                self.importer.update("done", message, job["filename"], notify=False)
        elif action == "exit":
            self.closed = True
        else:
            raise ValueError("Unknown playback command.")

    def update_tablist_job(self):
        if not self.tablist or not self.tablist.visible:
            return
        job = self.importer.state or {}
        status = job.get("status", "")
        current = (self.importer.started, status)
        if current == self.tablist_job:
            return
        message = {"working": "Downloading…", "saved": "Adding to library…",
                   "error": "Download failed. See the download log in TM Loop."}.get(status, job.get("message", ""))
        self.tablist.set_job(status, message)
        self.tablist_job = current

    def render_action(self, action, payload):
        job = self.render.job
        if action == "render-discard":
            if job and job["name"] == payload.get("job"):
                self.render.discard()
            return {}
        current = (self.asset["key"], self.track["id"]) if self.track else None
        speed = self.native.speed
        if action == "render-input":
            requested = payload["key"], payload["id"]
            if (requested != current or speed != payload["speed"] or speed == 1.0
                    or self.native.rendered or not self.playing):
                return {}
            return {"job": self.render.prepare(current, self.wave_cache[current], speed)}
        if not self.playing:
            return {"applied": False}
        destination = self.render.finish(current, speed, payload["job"])
        if destination is None:
            return {"applied": False}
        try:
            self.audio.main(lambda: self.native.load(destination, preserve=True, rendered=True))
            self.metadata()
            return {"applied": True}
        finally:
            self.render.discard()

    def publish(self):
        state = {"key": self.asset["key"] if self.asset else None, "track": self.track,
                 "title": self.asset["title"] if self.asset else "", "playing": self.playing,
                 "speed": self.native.speed, "rendered": self.native.rendered, "sort": self.sort_mode, "closed": self.closed, "error": self.error,
                 "cover": self.asset["cover"] if self.asset else None,
                 "catalogRevision": self.catalog_revision,
                 "resetSpeedOnSwitch": self.reset_speed_on_switch,
                 "tablistOpen": bool(self.tablist and self.tablist.visible),
                 "download": self.importer.state}
        self.published_state = write_json(self.session / "state.json", state, previous=self.published_state)

    def process(self, payload):
        if payload.get("action") == "diagnostic-ping":
            return {"ok": True}
        self.error = ""
        result = {}
        try:
            result = self.action(payload) or {}
            self.update_tablist_job()
        except Exception as error:
            self.error = str(error)
            self.trace(f"command failed {error_code(error)}")
        self.publish()
        return {"ok": not self.error, "error": self.error, **result}


@contextlib.contextmanager
def own_media(audio, mobile):
    if not mobile:
        yield
        return
    getter = audio.objc.objc_getAssociatedObject
    setter = audio.objc.objc_setAssociatedObject
    getter.argtypes, getter.restype = [P, P], P
    setter.argtypes, setter.restype = [P, P, P, c.c_ulong], None

    def change(acquire):
        owner = audio.send(audio.cls("NSProcessInfo"), "processInfo")
        key = audio.sel("swfLoopNativePlayerOwner")
        if acquire and getter(owner, key):
            raise RuntimeError("TM Loop is already running. Close it with Exit.")
        setter(owner, key, owner if acquire else None, 0)

    audio.main(lambda: change(True))
    try:
        yield
    finally:
        audio.main(lambda: change(False))


def serve(host, inbox):
    directory = inbox.directory
    response = host.session / "response"
    host.trace("mailbox ready")
    while not host.closed:
        while not host.closed:
            try:
                event = inbox.events.get_nowait()
            except queue.Empty:
                break
            if event == "download-finished":
                host.trace("mailbox native download-finished received")
            host.process({"action": event})
        if not host.closed and (host.importer.state or {}).get("status") == "saved":
            host.trace("mailbox recovered saved import")
            host.process({"action": "download-finished"})
        for name in sorted(name for name in os.listdir(directory) if name.endswith(".ready")):
            if host.closed:
                break
            marker = directory / name
            key = marker.stem
            if not re.fullmatch(r"[a-z0-9-]{1,64}", key):
                marker.unlink(missing_ok=True)
                continue
            request = directory / (key + ".json")
            try:
                # A ready marker is written only after the complete request.
                if request.stat().st_size > PAGE_LIMIT * 2 + 8192:
                    raise ValueError("The command is too long.")
                payload = json.loads(request.read_text(encoding="utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Invalid command.")
                action = payload.get("action")
                action = action if isinstance(action, str) and re.fullmatch(r"[a-z-]{1,40}", action) else "invalid"
                host.trace(f"mailbox request {key} {action}")
                result = host.process(payload)
            except (OSError, ValueError) as error:
                host.trace(f"mailbox rejected {key} {error_code(error)}")
                result = {"ok": False, "error": str(error)}
            marker.unlink(missing_ok=True)
            request.unlink(missing_ok=True)
            write_json(response / (key + ".json"), result)
            host.trace(f"mailbox response {key} ok={result['ok']}")
            if host.closed:
                # WebKit reads the closed state after the native owner exits.
                return
        if not host.closed:
            status = (host.importer.state or {}).get("status")
            inbox.wait(importing=status in ("working", "saved"))


def run_host(audio, root, entry, storage, mobile, no_browser, trace):
    trace("host start")
    if not root.is_dir():
        raise ValueError("The library folder is unavailable. Run tmloop -r.")
    with own_media(audio, mobile):
        with TemporaryDirectory(prefix="run-", dir=storage) as directory:
            session = Path(directory)
            trace(f"session {session.name}")
            request = session / "request"
            request.mkdir()
            (session / "response").mkdir()
            inbox = Inbox(request)
            player = host = None
            try:
                library = Library(root, storage)
                trace("native player init begin")
                player = audio.main(lambda: NativePlayer(audio, inbox.put, mobile))
                trace("native player init complete")
                cache_directory = Path.home() / "Documents" / ".tmloop" if mobile else storage
                host = Host(audio, player, library, session, cache_directory, inbox.put, trace)
                host.publish()
                trace("initial state published")
                url = entry.as_uri() + "?session=" + session.name
                if not no_browser:
                    trace("internalbrowser launch begin")
                    run_ashell(["internalbrowser", url], session)
                    trace("internalbrowser launch returned")
                print(f"TM Loop · {len(host.entries)} loopers\n{url}", flush=True)
                serve(host, inbox)
            except KeyboardInterrupt:
                trace("host interrupted")
            except Exception as error:
                trace(f"host failed {error_code(error)}")
                raise
            finally:
                trace("host shutdown begin")
                if host:
                    if host.tablist:
                        host.tablist.close()
                    host.importer.close()
                if player:
                    audio.main(player.close)
                inbox.close()
                trace("host shutdown complete")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", nargs="?", type=Path, default=Path.cwd(),
                        help="folder containing SWF and LPAK files")
    parser.add_argument("--no-browser", action="store_true", help="run the native host without a browser")
    launcher = parser.add_mutually_exclusive_group()
    launcher.add_argument("--handoff", action="store_true", help=argparse.SUPPRESS)
    launcher.add_argument("--joined", help=argparse.SUPPRESS)
    args = parser.parse_args()
    mobile = hasattr(c.CDLL(None), "ios_system")
    if not mobile and (not args.no_browser or args.handoff or args.joined):
        parser.error("The interface requires a-Shell. On Mac, use --no-browser.")
    script = Path(__file__).resolve()
    entry = script.with_name("swfgui.html")
    trace = Diagnostics(script.with_name(LOG_NAME))
    stage = "handoff" if args.handoff else "joined" if args.joined else "direct"
    trace(f"launcher {stage} diagnostics=1")
    storage = entry.parent / ".swfgui"
    storage.mkdir(exist_ok=True)
    tickets = storage / "launch"
    try:
        audio = AppleAudio()
        if args.handoff:
            from tmloop_launch import request_launch
            root = args.folder.expanduser().resolve(strict=True)
            tickets.mkdir(exist_ok=True)
            request_launch(audio, root, script, tickets)
            trace("launcher handoff submitted")
        elif args.joined:
            from tmloop_launch import joined_launch
            with joined_launch(tickets, args.joined) as root:
                run_host(audio, root, entry, storage, mobile, args.no_browser, trace)
        else:
            root = args.folder.expanduser().resolve(strict=True)
            run_host(audio, root, entry, storage, mobile, args.no_browser, trace)
    except Exception as error:
        trace(f"launcher failed {error_code(error)}")
        raise


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        print(f"TM Loop · {error}", file=sys.stderr)
        sys.exit(1)
