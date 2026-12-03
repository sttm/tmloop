"""Bounded file interchange between the browser DSP and the native player."""

import shutil
from uuid import uuid4
import wave

PART_BYTES = 512 * 1024


class LoopRender:
    def __init__(self, session):
        self.session = session
        self.job = None

    def discard(self):
        if self.job:
            shutil.rmtree(self.job["folder"], ignore_errors=True)
            self.job = None

    def prepare(self, track, path, speed):
        self.discard()
        name = "dsp-" + uuid4().hex[:12]
        folder = self.session / name
        folder.mkdir()
        info = {"name": name, "speed": speed}
        try:
            with wave.open(str(path), "rb") as source:
                channels, width = source.getnchannels(), source.getsampwidth()
                frames = source.getnframes()
                expected = int(frames / speed + 0.5)
                # Limit temporary memory on iPhone while keeping the normal
                # native playback available for long or unusually large SWFs.
                if channels not in (1, 2) or width not in (1, 2) or max(expected * 2, frames * width) * channels > 48 * 1024 * 1024:
                    raise ValueError("This loop is too large for Rubber Band.")
                info.update(channels=channels, width=width, rate=source.getframerate(), frames=frames,
                            outputFrames=expected, parts=0)
                while data := source.readframes(PART_BYTES // (channels * width)):
                    (folder / f"in-{info['parts']}.pcm").write_bytes(data)
                    info["parts"] += 1
            self.job = {"track": track, "folder": folder, **info}
            return info
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise

    def finish(self, current, speed, name):
        job = self.job
        if not job or job["name"] != name:
            return None
        if (job["track"], job["speed"]) != (current, speed):
            self.discard()
            return None
        folder = job["folder"]
        expected = job["outputFrames"] * job["channels"] * 2
        destination = folder / "rendered.wav"
        with wave.open(str(destination), "wb") as output:
            output.setnchannels(job["channels"])
            output.setsampwidth(2)
            output.setframerate(job["rate"])
            for index, offset in enumerate(range(0, expected, PART_BYTES)):
                part = folder / f"out-{index}.pcm"
                if part.stat().st_size != min(PART_BYTES, expected - offset):
                    raise ValueError("The rendered loop is incomplete.")
                output.writeframesraw(part.read_bytes())
        return destination
