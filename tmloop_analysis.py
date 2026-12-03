"""Decode a bounded Essentia sample and cache per-loop estimates."""

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import struct

from swfplay import run_ffmpeg
from tmloop_lpak import render_package_audio

SAMPLE_RATE = 44100
SAMPLE_SECONDS = 30
MAX_SAMPLE_BYTES = SAMPLE_SECONDS * SAMPLE_RATE * 2
SAMPLE_OPTIONS = ("-t", str(SAMPLE_SECONDS), "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le")
CACHE_VERSION = "essentia-keybpm-v1"


def sample_name(output):
    if not 0 < output.stat().st_size <= MAX_SAMPLE_BYTES:
        raise ValueError("Invalid PCM sample size for analysis.")
    return output.name


def prepare_package_sample(package, track, session):
    output = session / "analysis.pcm"
    # Match the quantization and zero-based timeline of the intermediate WAV.
    render_package_audio(package, track, output, session,
                         filters=("aformat=sample_fmts=s16", "asetpts=N/SR/TB"), options=SAMPLE_OPTIONS)
    return sample_name(output)


def prepare_sample(sound, session, wav=None):
    output = session / "analysis.pcm"
    if wav:
        arguments = ["-i", wav]
    elif sound.codec == 2:
        if len(sound.data) <= 2:
            raise ValueError("The SWF is missing MP3 frames.")
        delay = max(0, struct.unpack_from("<h", sound.data)[0])
        length = min(sound.frames, SAMPLE_SECONDS * sound.rate)
        mp3 = session / "analysis.mp3"
        mp3.write_bytes(sound.data[2:])
        arguments = ["-f", "mp3", "-i", mp3, "-af",
                     f"atrim=start_sample={delay}:end_sample={delay + length}"]
    else:
        length = min(sound.frames, SAMPLE_SECONDS * sound.rate)
        raw = session / "analysis.raw"
        raw.write_bytes(sound.data[:length * sound.width * sound.channels])
        arguments = ["-f", "s16le" if sound.width == 2 else "u8", "-ar", str(sound.rate),
                     "-ac", str(sound.channels), "-i", raw]
    run_ffmpeg(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *arguments,
                *SAMPLE_OPTIONS, output], session)
    return sample_name(output)


class AnalysisCache:
    def __init__(self, directory, legacy_directory=None):
        self.directory = Path(directory) / "analysis"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.legacy_directory = Path(legacy_directory) / "analysis" if legacy_directory else self.directory
        self.database = self.directory / "results.sqlite3"
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS estimates (
                version TEXT NOT NULL, audio_hash TEXT NOT NULL, bpm INTEGER, key_name TEXT,
                PRIMARY KEY (version, audio_hash)
            )""")

    def connect(self):
        return sqlite3.connect(self.database)

    @staticmethod
    def put(db, track, result):
        db.execute("INSERT OR IGNORE INTO estimates VALUES (?, ?, ?, ?)",
                   (CACHE_VERSION, track["audioHash"], result.get("bpm"), result.get("key")))

    def path(self, item):
        return self.legacy_directory / f"{item['key']}.json"

    def legacy(self, item):
        try:
            data = json.loads(self.path(item).read_text(encoding="utf-8"))
            if data["version"] == CACHE_VERSION and isinstance(data["tracks"], dict):
                return data["tracks"]
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return {}

    def read(self, item):
        old = self.legacy(item)
        results = {}
        with closing(self.connect()) as db, db:
            for track in item["tracks"]:
                track_id = str(track["id"])
                if track_id in old:
                    self.put(db, track, old[track_id])
                row = db.execute("SELECT bpm, key_name FROM estimates WHERE version = ? AND audio_hash = ?",
                                 (CACHE_VERSION, track["audioHash"])).fetchone()
                if row is not None:
                    results[track_id] = {"bpm": row[0], "key": row[1]}
        return results

    def get(self, track):
        with closing(self.connect()) as db:
            row = db.execute("SELECT bpm, key_name FROM estimates WHERE version = ? AND audio_hash = ?",
                             (CACHE_VERSION, track["audioHash"])).fetchone()
        return {"bpm": row[0], "key": row[1]} if row is not None else None

    def save(self, track, result):
        bpm, key = result.get("bpm"), result.get("key")
        if bpm is not None and (type(bpm) is not int or not 50 <= bpm <= 210):
            raise ValueError("Invalid BPM estimate.")
        if key is not None and (not isinstance(key, str) or not re.fullmatch(r"[A-G][#b]? (major|minor)", key)):
            raise ValueError("Invalid key estimate.")
        estimates = {"bpm": bpm, "key": key}
        with closing(self.connect()) as db, db:
            self.put(db, track, estimates)
            bpm, key = db.execute("SELECT bpm, key_name FROM estimates WHERE version = ? AND audio_hash = ?",
                                  (CACHE_VERSION, track["audioHash"])).fetchone()
        estimates = {"bpm": bpm, "key": key}
        track["analysis"] = estimates
