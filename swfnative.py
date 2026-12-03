"""Native audio looping, speed control, and iOS media commands."""

import ctypes as c
from math import floor

from swfplay import Bool, P


Int, UInt, Float, Frames = c.c_long, c.c_ulong, c.c_float, c.c_uint32


class BlockDescriptor(c.Structure):
    _fields_ = [("reserved", UInt), ("size", UInt), ("signature", c.c_char_p), ("layout", P)]


class BlockLiteral(c.Structure):
    _fields_ = [("isa", P), ("flags", c.c_int), ("reserved", c.c_int),
                ("invoke", P), ("descriptor", c.POINTER(BlockDescriptor))]


class Block:
    def __init__(self, audio, result, signature, callback, argument_types=(P,)):
        system = audio.system
        system._Block_copy.argtypes, system._Block_copy.restype = [P], P
        system._Block_release.argtypes, system._Block_release.restype = [P], None
        self.release = system._Block_release
        self.callback = c.CFUNCTYPE(result, P, *argument_types)(callback)
        descriptor = BlockDescriptor(0, c.sizeof(BlockLiteral), signature, None)
        self.descriptor = descriptor
        isa = c.addressof(c.c_byte.in_dll(system, "_NSConcreteStackBlock"))
        block = BlockLiteral(isa, 1 << 30, 0, c.cast(self.callback, P), c.pointer(descriptor))
        self.pointer = system._Block_copy(c.byref(block))
        if not self.pointer:
            raise RuntimeError("Unable to register the native handler.")

    def close(self):
        self.release(self.pointer)


class EngineLoop:
    def __init__(self, audio, path, speed, position=0):
        self.send = audio.send
        self.owned = []
        self.engine = self.node = None
        error = P()
        try:
            file = self.create(audio, "AVAudioFile", "initForReading:error:",
                               (P, c.POINTER(P)), audio.url(path), c.byref(error))
            if not file:
                raise RuntimeError("AVAudioFile · " + audio.error(error))
            length = self.send(file, "length", c.c_int64)
            self.frames = length
            if not 0 < length <= 0xFFFFFFFF:
                raise ValueError("Invalid loop length for AVAudioEngine.")
            fmt = self.send(file, "processingFormat")
            self.buffer = self.create(audio, "AVAudioPCMBuffer",
                                      "initWithPCMFormat:frameCapacity:", (P, Frames), fmt, length)
            if not self.buffer or not self.send(file, "readIntoBuffer:error:", Bool,
                                                (P, c.POINTER(P)), self.buffer, c.byref(error)):
                raise RuntimeError("AVAudioPCMBuffer · " + audio.error(error))
            self.owned.remove(file)
            self.send(file, "release", None)
            fmt = self.send(self.buffer, "format")
            self.offset = round(position * self.send(fmt, "sampleRate", c.c_double)) % self.frames
            if self.offset:
                self.rotate_buffer(self.offset, self.send(fmt, "channelCount", Frames))
            self.engine = self.create(audio, "AVAudioEngine")
            self.node = self.create(audio, "AVAudioPlayerNode")
            self.unit = self.create(audio, "AVAudioUnitVarispeed")
            if not all((self.engine, self.node, self.unit)):
                raise RuntimeError("Unable to create the audio engine.")
            self.set_speed(speed)
            for node in (self.node, self.unit):
                self.send(self.engine, "attachNode:", None, (P,), node)
            mixer = self.send(self.engine, "mainMixerNode")
            self.send(self.engine, "connect:to:format:", None, (P, P, P), self.node, self.unit, fmt)
            self.send(self.engine, "connect:to:format:", None, (P, P, P), self.unit, mixer, fmt)
            self.schedule()
        except BaseException:
            self.close()
            raise

    def create(self, audio, name, init="init", types=(), *args):
        obj = self.send(self.send(audio.cls(name), "alloc"), init, P, types, *args)
        if obj:
            self.owned.append(obj)
        return obj

    def schedule(self):
        # AVAudioPlayerNodeBufferLoops repeats the PCM inside the engine.
        self.send(self.node, "scheduleBuffer:atTime:options:completionHandler:",
                  None, (P, P, UInt, P), self.buffer, None, 1, None)

    def rotate_buffer(self, frames, channels):
        planes = self.send(self.buffer, "floatChannelData", c.POINTER(P))
        if not planes:
            raise RuntimeError("The audio buffer has no PCM channels.")
        offset = frames * c.sizeof(Float)
        length = self.frames * c.sizeof(Float)
        for channel in range(channels):
            plane = planes[channel]
            head = c.string_at(plane, offset)
            c.memmove(plane, plane + offset, length - offset)
            c.memmove(plane + length - offset, head, offset)

    def set_speed(self, rate):
        self.send(self.unit, "setRate:", None, (Float,), rate)
        self.send(self.unit, "setBypass:", None, (Bool,), rate == 1.0)

    def play(self, audio):
        error = P()
        if not self.send(self.engine, "isRunning", Bool):
            if not self.send(self.engine, "startAndReturnError:", Bool, (c.POINTER(P),), c.byref(error)):
                raise RuntimeError("AVAudioEngine · " + audio.error(error))
        self.send(self.node, "play", None)

    def position(self):
        render_time = self.send(self.node, "lastRenderTime")
        if not render_time:
            return 0
        clock = self.send(self.node, "playerTimeForNodeTime:", P, (P,), render_time)
        rate = self.send(clock, "sampleRate", c.c_double) if clock else 0
        return ((self.send(clock, "sampleTime", c.c_int64) + self.offset) % self.frames) / rate if rate else 0

    def pause(self):
        self.send(self.node, "pause", None)
        self.send(self.engine, "pause", None)

    def close(self):
        if self.node:
            self.send(self.node, "stop", None)
        if self.engine:
            self.send(self.engine, "stop", None)
        for obj in reversed(self.owned):
            self.send(obj, "release", None)
        self.owned.clear()


class NativePlayer:
    def __init__(self, audio, enqueue, mobile):
        self.audio = audio
        self.send = audio.send
        self.mobile = mobile
        self.enqueue = enqueue
        self.graph = None
        self.speed = 1.0
        self.rendered = False
        self.playing = False
        self.paused_position = 0
        self.targets = []
        self.blocks = []
        self.observer = self.center = self.session = self.original = None
        self.art = self.art_path = None
        if mobile:
            try:
                self.setup_media()
            except BaseException:
                self.close()
                raise

    def cls_method(self, name, method):
        return self.send(self.audio.cls(name), method)

    def constant(self, framework, name):
        return P.in_dll(framework, name).value

    def setup_media(self):
        self.media = self.audio.framework("MediaPlayer")
        self.ui = self.audio.framework("UIKit")
        self.avfaudio = self.audio.framework("AVFAudio")
        self.center = self.cls_method("MPNowPlayingInfoCenter", "defaultCenter")
        self.session = self.cls_method("AVAudioSession", "sharedInstance")
        self.original = tuple(self.send(self.send(self.session, field), "UTF8String", c.c_char_p).decode()
                              for field in ("category", "mode")) + (self.send(self.session, "categoryOptions", UInt),)
        self.session_call("setCategory:error:", (P,), self.audio.string("AVAudioSessionCategoryPlayback"))
        commands = self.cls_method("MPRemoteCommandCenter", "sharedCommandCenter")
        for field, event in (("playCommand", "play"), ("pauseCommand", "pause"),
                             ("togglePlayPauseCommand", "toggle"), ("nextTrackCommand", "next"),
                             ("previousTrackCommand", "previous")):
            command = self.send(commands, field)
            enabled = self.send(command, "isEnabled", Bool)

            def handle(_, _event, action=event):
                return 0 if self.enqueue(action) else 200

            block = Block(self.audio, Int, b"q@?@", handle)
            self.blocks.append(block)
            token = self.send(command, "addTargetWithHandler:", P, (P,), block.pointer)
            if not token:
                raise RuntimeError("Unable to connect the remote control " + field)
            self.targets.append((field, command, token, enabled))
            self.send(command, "setEnabled:", None, (Bool,), False)

        self.notifications = self.cls_method("NSNotificationCenter", "defaultCenter")

        def interrupted(_, notification):
            try:
                info = self.send(notification, "userInfo")
                keys = ("AVAudioSessionInterruptionTypeKey", "AVAudioSessionInterruptionOptionKey")
                kind, options = (self.send(self.send(info, "objectForKey:", P, (P,),
                                  self.constant(self.avfaudio, name)), "unsignedLongValue", UInt)
                                 for name in keys)
                self.enqueue("interrupted" if kind else "resume" if options & 1 else "interruption-ended")
            except Exception:
                return

        block = Block(self.audio, None, b"v@?@", interrupted)
        self.blocks.append(block)
        self.observer = self.send(self.notifications, "addObserverForName:object:queue:usingBlock:",
                                  P, (P, P, P, P), self.constant(self.avfaudio,
                                  "AVAudioSessionInterruptionNotification"), self.session,
                                  self.cls_method("NSOperationQueue", "mainQueue"), block.pointer)

    def session_call(self, method, types, *args):
        if self.session:
            error = P()
            if not self.send(self.session, method, Bool, (*types, c.POINTER(P)), *args, c.byref(error)):
                raise RuntimeError("AVAudioSession · " + self.audio.error(error))

    def source_position(self):
        if not self.graph:
            return 0
        if not self.playing:
            return self.paused_position
        return self.graph.position() * (self.speed if self.rendered else 1)

    def load(self, path, preserve=False, rendered=False, *, speed=None):
        speed = self.speed if speed is None else speed
        position = self.source_position() if preserve else 0
        graph = EngineLoop(self.audio, path, 1.0 if rendered else speed,
                           position / speed if rendered else position)
        old = self.graph
        start = self.playing if preserve else True
        try:
            if start:
                self.session_call("setActive:error:", (Bool,), True)
            if old and self.playing:
                old.pause()
            if start:
                graph.play(self.audio)
        except Exception:
            graph.close()
            if old and self.playing:
                old.play(self.audio)
            raise
        if old:
            old.close()
        self.graph, self.playing, self.rendered = graph, start, rendered
        self.speed = speed
        self.paused_position = position

    def pause(self):
        if self.graph:
            self.paused_position = self.source_position()
            self.graph.pause()
        self.playing = False
        self.session_call("setActive:withOptions:error:", (Bool, UInt), False, 1)

    def play(self, reschedule=False):
        if self.graph:
            self.session_call("setActive:error:", (Bool,), True)
            if reschedule:
                self.send(self.graph.node, "stop", None)
                self.graph.schedule()
            self.graph.play(self.audio)
            self.playing = True

    def set_speed(self, rate):
        if self.graph:
            self.graph.set_speed(rate)
        self.speed = rate

    def now_playing(self, item, track, position, count, cover):
        if not self.mobile:
            return
        title = track["title"]
        bpm = (track.get("analysis") or {}).get("bpm")
        if bpm:
            title = f"{floor(bpm * self.speed + 0.5)} BPM · {title}"
        fields = {
            "MPMediaItemPropertyTitle": title,
            "MPMediaItemPropertyAlbumTitle": item["title"],
            "MPMediaItemPropertyArtist": item["artist"] or item["title"],
            "MPMediaItemPropertyPlaybackDuration": track["seconds"],
            "MPNowPlayingInfoPropertyElapsedPlaybackTime": self.source_position(),
            "MPNowPlayingInfoPropertyPlaybackRate": self.speed if self.playing else 0,
            "MPNowPlayingInfoPropertyPlaybackQueueIndex": position,
            "MPNowPlayingInfoPropertyPlaybackQueueCount": count,
        }
        data = self.cls_method("NSMutableDictionary", "dictionary")
        for key, value in fields.items():
            if isinstance(value, str):
                value = self.audio.string(value)
            else:
                value = self.send(self.audio.cls("NSNumber"), "numberWithDouble:", P, (c.c_double,), value)
            self.send(data, "setObject:forKey:", None, (P, P), value, self.constant(self.media, key))
        if cover != self.art_path:
            if self.art:
                self.send(self.art, "release", None)
            image = self.send(self.audio.cls("UIImage"), "imageWithContentsOfFile:", P,
                              (P,), self.audio.string(cover))
            self.art = self.send(self.send(self.audio.cls("MPMediaItemArtwork"), "alloc"),
                                 "initWithImage:", P, (P,), image) if image else None
            self.art_path = cover
        if self.art:
            self.send(data, "setObject:forKey:", None, (P, P), self.art,
                      self.constant(self.media, "MPMediaItemPropertyArtwork"))
        self.send(self.center, "setNowPlayingInfo:", None, (P,), data)
        for field, command, _, _ in self.targets:
            self.send(command, "setEnabled:", None, (Bool,),
                      count > 1 if field in ("nextTrackCommand", "previousTrackCommand") else True)

    def close(self):
        if self.observer:
            self.send(self.notifications, "removeObserver:", None, (P,), self.observer)
        for _, command, token, enabled in self.targets:
            self.send(command, "removeTarget:", None, (P,), token)
            self.send(command, "setEnabled:", None, (Bool,), enabled)
        for block in self.blocks:
            block.close()
        if self.center:
            self.send(self.center, "setNowPlayingInfo:", None, (P,), None)
        if self.art:
            self.send(self.art, "release", None)
        if self.graph:
            self.graph.close()
        if self.original:
            category, mode, options = self.original
            for method, types, args in (
                ("setActive:withOptions:error:", (Bool, UInt), (False, 1)),
                ("setCategory:mode:options:error:", (P, P, UInt),
                 (self.audio.string(category), self.audio.string(mode), options)),
            ):
                try:
                    self.session_call(method, types, *args)
                except RuntimeError:
                    pass
