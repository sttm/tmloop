#!/usr/bin/env python3
"""Play embedded SWF audio loops through AVFoundation in a-Shell."""

import argparse
import ctypes as c
from dataclasses import dataclass
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import wave
import zlib


@dataclass(frozen=True)
class Sound:
    id: int
    codec: int
    rate: int
    channels: int
    width: int
    frames: int
    data: memoryview

    @property
    def supported(self):
        return self.codec in (0, 2, 3)


def read_movie(path):
    with path.open("rb") as source:
        header = source.read(8)
        if len(header) != 8 or header[:3] not in (b"FWS", b"CWS", b"ZWS"):
            raise ValueError("Expected a SWF with an FWS, CWS or ZWS header.")
        length = struct.unpack_from("<I", header, 4)[0] - 8
        if length < 6:
            raise ValueError("Invalid SWF size.")
        body = source.read()
    if header[:3] == b"CWS":
        decoder = zlib.decompressobj()
        body = decoder.decompress(body, length + 1)
        if not decoder.eof:
            raise ValueError("Invalid or incomplete CWS file.")
    if header[:3] == b"ZWS":
        try:
            import lzma
        except ImportError as error:
            raise ValueError("This Python build does not support LZMA-compressed SWF files.") from error
        if len(body) < 9:
            raise ValueError("Incomplete ZWS header.")
        decoder = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE, memlimit=64 * 1024 * 1024)
        try:
            body = decoder.decompress(body[4:9] + b"\xff" * 8 + body[9:], length + 1)
        except lzma.LZMAError as error:
            raise ValueError("Invalid ZWS file.") from error
    if len(body) != length:
        raise ValueError("The SWF size does not match its header.")

    view = memoryview(body)
    # The RECT is bit-packed. Two UI16 fields follow it before the first tag.
    coordinate_bits = body[0] >> 3
    offset = (5 + 4 * coordinate_bits + 7) // 8 + 4
    if offset > len(body):
        raise ValueError("Invalid SWF header.")
    frame_rate, frame_count = struct.unpack_from("<HH", body, offset - 4)
    return header[3], frame_rate / 256, frame_count, movie_tags(view, offset)


def movie_tags(view, offset):
    while offset + 2 <= len(view):
        record = struct.unpack_from("<H", view, offset)[0]
        offset += 2
        tag, size = record >> 6, record & 63
        if size == 63:
            if offset + 4 > len(view):
                break
            size = struct.unpack_from("<I", view, offset)[0]
            offset += 4
        end = offset + size
        if end > len(view):
            break
        if tag == 0:
            return
        yield tag, view[offset:end]
        offset = end
    raise ValueError("The SWF ends before its End tag.")


def parse_sound(data):
    if len(data) < 7:
        raise ValueError("Invalid DefineSound tag.")
    sound_id, flags, frames = struct.unpack_from("<HBI", data)
    rate = (5512, 11025, 22050, 44100)[(flags >> 2) & 3]
    return Sound(sound_id, flags >> 4, rate, 1 + (flags & 1),
                 1 + ((flags >> 1) & 1), frames, data[7:])


def read_sounds(path):
    *_, tags = read_movie(path)
    return [parse_sound(data) for tag, data in tags if tag == 14]


P = c.c_void_p
Bool = c.c_bool
CALLBACK = c.CFUNCTYPE(None, P)


class AppleAudio:
    def __init__(self):
        self.objc = c.CDLL("/usr/lib/libobjc.A.dylib")
        self.system = c.CDLL("/usr/lib/libSystem.B.dylib")
        self.foundation = self.framework("Foundation")
        self.avfoundation = self.framework("AVFoundation")
        self.objc.objc_getClass.argtypes = [c.c_char_p]
        self.objc.objc_getClass.restype = P
        self.objc.sel_registerName.argtypes = [c.c_char_p]
        self.objc.sel_registerName.restype = P
        self.system.pthread_main_np.restype = c.c_int
        self.system.dispatch_sync_f.argtypes = [P, P, CALLBACK]
        self.system.dispatch_sync_f.restype = None
        self.message = c.cast(self.objc.objc_msgSend, P).value
        self.signatures = {}
        self.selectors = {}

    @staticmethod
    def framework(name):
        return c.CDLL(f"/System/Library/Frameworks/{name}.framework/{name}")

    def cls(self, name):
        return self.objc.objc_getClass(name.encode("ascii"))

    def sel(self, name):
        if name not in self.selectors:
            self.selectors[name] = self.objc.sel_registerName(name.encode("ascii"))
        return self.selectors[name]

    def send(self, obj, selector, result=P, types=(), *args):
        signature = result, types
        if signature not in self.signatures:
            self.signatures[signature] = c.CFUNCTYPE(result, P, P, *types)(self.message)
        return self.signatures[signature](obj, self.sel(selector), *args)

    def string(self, value):
        return self.send(self.cls("NSString"), "stringWithUTF8String:", P,
                         (c.c_char_p,), str(value).encode("utf-8"))

    def url(self, path):
        return self.send(self.cls("NSURL"), "fileURLWithPath:", P, (P,), self.string(path))

    def error(self, pointer):
        if not pointer:
            return "no error details"
        description = self.send(pointer, "localizedDescription")
        return self.send(description, "UTF8String", c.c_char_p).decode("utf-8", "replace")

    def pooled(self, operation):
        pool = self.send(self.send(self.cls("NSAutoreleasePool"), "alloc"), "init")
        try:
            return operation()
        finally:
            self.send(pool, "drain", None)

    def main(self, operation):
        if self.system.pthread_main_np():
            return self.pooled(operation)
        results, errors = [], []

        @CALLBACK
        def run(_):
            try:
                results.append(self.pooled(operation))
            except BaseException as error:
                errors.append(error)

        queue = c.addressof(c.c_byte.in_dll(self.system, "_dispatch_main_q"))
        self.system.dispatch_sync_f(queue, None, run)
        if errors:
            raise errors[0]
        return results[0]


def run_ashell(arguments, scratch):
    process = c.CDLL(None)
    # a-Shell runs commands in threads. Its ios_fork allocates a command ID.
    for name, result, types in (
        ("ios_fork", c.c_int, []),
        ("ios_system", c.c_int, [c.c_char_p]),
        ("ios_waitpid", None, [c.c_int]),
        ("ios_getCommandStatus", c.c_int, []),
    ):
        function = getattr(process, name)
        function.restype = result
        function.argtypes = types
    log = scratch / "command.log"
    paths = [str(arg) for arg in arguments]
    paths += [str(log)]
    if any(any(char in arg for char in "\0\r\n\x1e") for arg in paths):
        raise ValueError("The path contains an unsupported control character.")
    quoted = ["'" + arg.replace("'", "'\\''") + "'" for arg in paths]
    command = " ".join(quoted[:-1]) + " > " + quoted[-1] + " 2>&1"
    command_id = process.ios_fork()
    process.ios_system(command.encode("utf-8"))
    process.ios_waitpid(command_id)
    status = process.ios_getCommandStatus()
    if status:
        details = log.read_text(errors="replace").strip() if log.exists() else ""
        raise RuntimeError(f"{arguments[0]} exited with status {status}. {details}")


def run_ffmpeg(arguments, scratch):
    if hasattr(c.CDLL(None), "ios_system"):
        run_ashell(arguments, scratch)
    else:
        subprocess.run(arguments, check=True)


def render_wave(sound, destination, scratch):
    if not sound.supported or sound.frames == 0:
        raise ValueError(f"Sound #{sound.id} is empty or uses an unsupported codec.")
    if sound.codec == 2:
        if len(sound.data) <= 2:
            raise ValueError("The DefineSound tag has no MP3 frames.")
        # SWF stores the encoder delay separately from the MP3 frames.
        skip = max(0, struct.unpack_from("<h", sound.data)[0])
        mp3 = scratch / "source.mp3"
        mp3.write_bytes(sound.data[2:])
        run_ffmpeg(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "mp3", "-i", mp3, "-af",
                    f"atrim=start_sample={skip}:end_sample={skip + sound.frames}",
                    "-c:a", "pcm_s16le", destination], scratch)
        with wave.open(str(destination), "rb") as output:
            if (output.getnframes(), output.getframerate(), output.getnchannels()) != (
                    sound.frames, sound.rate, sound.channels):
                raise ValueError(f"Decoded MP3 #{sound.id} does not match its SWF metadata.")
        return

    size = sound.frames * sound.channels * sound.width
    if len(sound.data) < size:
        raise ValueError("The PCM data is shorter than the declared loop length.")
    with wave.open(str(destination), "wb") as output:
        output.setnchannels(sound.channels)
        output.setframerate(sound.rate)
        output.setsampwidth(sound.width)
        output.writeframesraw(sound.data[:size])


class LoopPlayer:
    def __init__(self, apple):
        self.apple = apple
        self.player = None
        self.session = None
        self.active = False
        if apple.cls("AVAudioSession"):
            self.session = apple.send(apple.cls("AVAudioSession"), "sharedInstance")

    def play(self, path):
        send = self.apple.send
        error = P()
        error_pointer = c.POINTER(P)
        target = send(self.apple.cls("AVAudioPlayer"), "alloc")
        player = send(target, "initWithContentsOfURL:error:", P, (P, error_pointer),
                      self.apple.url(path), c.byref(error))
        if not player:
            raise RuntimeError("AVAudioPlayer: " + self.apple.error(error))
        try:
            if self.session and not self.active:
                category = self.apple.string("AVAudioSessionCategoryPlayback")
                if not send(self.session, "setCategory:error:", Bool, (P, error_pointer),
                            category, c.byref(error)):
                    raise RuntimeError("AVAudioSession: " + self.apple.error(error))
                if not send(self.session, "setActive:error:", Bool, (Bool, error_pointer),
                            True, c.byref(error)):
                    raise RuntimeError("AVAudioSession: " + self.apple.error(error))
                self.active = True
            send(player, "setNumberOfLoops:", None, (c.c_long,), -1)
            if not send(player, "play", Bool):
                raise RuntimeError("AVAudioPlayer was unable to start playback.")
            self.stop()
        except BaseException:
            send(player, "release", None)
            raise
        self.player = player

    def stop(self):
        if self.player:
            self.apple.send(self.player, "stop", None)
            self.apple.send(self.player, "release", None)
            self.player = None

    def close(self):
        self.stop()
        if self.active:
            self.apple.send(self.session, "setActive:withOptions:error:", Bool,
                            (Bool, c.c_ulong, P), False, 1, None)


def display(sounds):
    codecs = {0: "PCM", 2: "MP3", 3: "PCM"}
    for index, sound in enumerate(sounds, 1):
        codec = codecs.get(sound.codec, f"unsupported codec {sound.codec}")
        print(f"{index:2}. SWF #{sound.id:<3}  {sound.frames / sound.rate:7.2f} s  {codec}")


def run(args):
    sounds = read_sounds(args.swf)
    if not sounds:
        raise ValueError("The SWF has no embedded DefineSound audio.")
    if args.list:
        display(sounds)
        return
    index = args.track
    if index is None:
        index = next((i for i, sound in enumerate(sounds, 1)
                      if sound.supported and sound.frames), 0)
    if not 1 <= index <= len(sounds):
        raise ValueError(f"Choose a loop number between 1 and {len(sounds)}.")

    with TemporaryDirectory(prefix="swfplay-") as directory:
        scratch = Path(directory)
        if args.export_wav:
            render_wave(sounds[index - 1], scratch / "export.wav", scratch)
            with (scratch / "export.wav").open("rb") as source, args.export_wav.open("xb") as dest:
                shutil.copyfileobj(source, dest)
            return

        apple = AppleAudio()
        controller = apple.main(lambda: LoopPlayer(apple))
        # Keep the file used by the current native player until the next one starts.
        current = None
        try:
            while True:
                try:
                    sound = sounds[index - 1]
                    target = scratch / ("loop-b.wav" if current and current.name == "loop-a.wav"
                                        else "loop-a.wav")
                    render_wave(sound, target, scratch)
                    apple.main(lambda: controller.play(target))
                    current = target
                    print(f"▶ {index}/{len(sounds)} · SWF #{sound.id} · "
                          f"{sound.frames / sound.rate:.2f} s · repeat", flush=True)
                except (OSError, RuntimeError, ValueError, wave.Error, subprocess.CalledProcessError) as error:
                    if current is None:
                        raise
                    print(error, file=sys.stderr)

                while True:
                    command = input("Loop number, l to list, q to quit > ").strip().lower()
                    if command == "q":
                        return
                    if command == "l":
                        display(sounds)
                        continue
                    if command.isascii() and command.isdecimal():
                        number = int(command)
                        if 1 <= number <= len(sounds):
                            index = number
                            break
                    print(f"Enter a loop number between 1 and {len(sounds)}, l or q.")
        except (EOFError, KeyboardInterrupt):
            print()
        finally:
            apple.main(controller.close)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("swf", type=Path)
    parser.add_argument("--track", type=int, help="loop number from the list, starting with 1")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list", action="store_true", help="list the embedded loops")
    mode.add_argument("--export-wav", type=Path, help="save the selected loop to a new WAV file")
    try:
        run(parser.parse_args())
    except (OSError, RuntimeError, ValueError, wave.Error, zlib.error,
            subprocess.CalledProcessError) as error:
        parser.exit(1, f"swfplay: {error}\n")


if __name__ == "__main__":
    main()
