"""Local SWF catalog and cover extraction using the movie's own assets."""

import hashlib
import json
import struct
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET
import zlib
import zipfile

from swfplay import parse_sound, read_movie, run_ffmpeg
from tmloop_lpak import inspect_package

INDEX_VERSION = 4
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif"}


def write_json(path, value, *, previous=None):
    raw = json.dumps(value, ensure_ascii=False)
    if raw != previous:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(raw, encoding="utf-8")
        temporary.replace(path)
    return raw


def png(width, height, pixels, color=2):
    stride = width * (4 if color == 6 else 3)

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    lines = b"".join(b"\0" + pixels[i:i + stride] for i in range(0, len(pixels), stride))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, color, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(lines))
            + chunk(b"IEND", b""))


def fallback_art(path, key):
    # A square geometric cover for SWFs without an embedded bitmap.
    hue = int(key[:2], 16)
    pixels = bytearray()
    for y in range(192):
        for x in range(192):
            radius = ((x - 96) ** 2 + (y - 96) ** 2) ** 0.5
            grid = (x % 24 == 0 or y % 24 == 0)
            if radius < 11:
                color = (255, 216, 61)
            elif radius < 75 and int(radius) % 12 < 2:
                color = (72 + hue // 4, 121, 94)
            elif radius < 75:
                color = (18 + hue // 12, 43, 33)
            else:
                color = (21, 50, 41) if grid else (9 + hue // 24, 27, 23)
            pixels.extend(color)
    path.write_bytes(png(192, 192, pixels))


def normalize_flash_jpeg(data):
    # Flash sometimes concatenates a table-only JPEG and the actual image
    # with EOI/SOI. Join their headers, preserving the quantization tables.
    data = data.removeprefix(b"\xff\xd9")
    if not data.startswith(b"\xff\xd8"):
        return data
    offset = 2
    chunks, start = [], 0
    while offset + 1 < len(data) and data[offset] == 0xFF:
        marker_start = offset
        while offset < len(data) and data[offset] == 0xFF:
            offset += 1
        if offset == len(data):
            break
        marker = data[offset]
        offset += 1
        if marker == 0xDA:  # Start of scan. Do not touch entropy-coded data.
            break
        if marker == 0xD9:
            if not data.startswith(b"\xff\xd8", offset):
                break
            offset += 2
        elif marker != 0xD8:
            if offset + 2 > len(data):
                break
            length, = struct.unpack_from(">H", data, offset)
            if length < 2 or offset + length > len(data):
                break
            offset += length
            continue
        chunks.append(data[start:marker_start])
        start = offset
    if chunks:
        chunks.append(data[start:])
        return b"".join(chunks)
    return data


def image_size(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return struct.unpack_from(">II", data, 16), ".png"
    if data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 10:
        return struct.unpack_from("<HH", data, 6), ".gif"
    if data.startswith(b"\xff\xd8"):
        offset = 2
        while offset + 4 <= len(data) and data[offset] == 255:
            marker = data[offset + 1]
            offset += 2
            if marker == 255:
                offset -= 1
                continue
            if marker in (0xD8, 0xD9):
                continue
            length, = struct.unpack_from(">H", data, offset)
            if length < 2 or offset + length > len(data):
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3) and length >= 7:
                height, width = struct.unpack_from(">HH", data, offset + 3)
                return (width, height), ".jpg"
            offset += length
    return None


def bitmap(tag, data, jpeg_tables):
    if tag in (20, 36):
        if len(data) < 7:
            return None
        fmt, width, height = struct.unpack_from("<BHH", data, 2)
        offset = 8 if fmt == 3 else 7
        if fmt not in (3, 4, 5) or not width or not height or width * height > 4_000_000:
            return None
        palette_size = (data[7] + 1) if fmt == 3 and len(data) > 7 else 0
        palette_width = 4 if tag == 36 else 3
        row = ((width + 3) & ~3) if fmt == 3 else (((width * 2 + 3) & ~3) if fmt == 4 else width * 4)
        expected = row * height + palette_size * palette_width
        decoder = zlib.decompressobj()
        raw = decoder.decompress(data[offset:], expected + 1)
        if len(raw) != expected or not decoder.eof:
            return None
        pixels = bytearray()
        if fmt == 5 and tag == 20:
            # DefineBitsLossless stores XRGB.
            pixels = bytearray(width * height * 3)
            pixels[0::3], pixels[1::3], pixels[2::3] = raw[1::4], raw[2::4], raw[3::4]
        elif fmt == 5:
            for a, r, g, b in struct.iter_unpack("BBBB", raw):
                if a:
                    r, g, b = (min(255, value * 255 // a) for value in (r, g, b))
                pixels.extend((r, g, b, a))
        elif fmt == 3:
            base = palette_size * palette_width
            if not palette_size:
                return None
            for y in range(height):
                for index in raw[base + row * y:base + row * y + width]:
                    if index >= palette_size:
                        return None
                    start = index * palette_width
                    value = raw[start:start + palette_width]
                    if tag == 36 and value[3]:
                        value = bytes([*(min(255, channel * 255 // value[3])
                                         for channel in value[:3]), value[3]])
                    pixels.extend(value)
        else:
            for y in range(height):
                for value, in struct.iter_unpack("<H", raw[row * y:row * y + width * 2]):
                    pixels.extend(((value >> 10 & 31) * 255 // 31, (value >> 5 & 31) * 255 // 31,
                                   (value & 31) * 255 // 31))
        return width * height, ".png", png(width, height, pixels, 6 if tag == 36 and fmt != 4 else 2)

    if tag in (35, 90):
        offset = 8 if tag == 90 else 6
        if len(data) <= offset:
            return None
        size, = struct.unpack_from("<I", data, 2)
        end = (6 + size) if tag == 90 else (offset + size)
        if not offset < end <= len(data):
            return None
        image = bytes(data[offset:end])
    else:
        image = bytes(data[2:])
    image = normalize_flash_jpeg(image)
    if tag == 6 and jpeg_tables:
        tables = normalize_flash_jpeg(jpeg_tables)
        image = tables.removesuffix(b"\xff\xd9") + image.removeprefix(b"\xff\xd8")
    size = image_size(image)
    if size:
        (width, height), extension = size
        return width * height, extension, image
    return None


def names_from_tag(data):
    if len(data) < 2:
        return {}
    count, = struct.unpack_from("<H", data)
    payload = bytes(data)
    names = {}
    offset = 2
    for _ in range(count):
        if offset + 2 > len(payload):
            break
        sound_id, = struct.unpack_from("<H", payload, offset)
        end = payload.find(b"\0", offset + 2)
        if end == -1:
            break
        names[sound_id] = payload[offset + 2:end].decode("utf-8", "replace").strip()[:120]
        offset = end + 1
    return names


def save_cover(cover_directory, key, cover, sidecar, *, resize=True):
    if sidecar:
        try:
            data = sidecar.read_bytes()
        except OSError:
            data = b""
        info = image_size(data)
        if info:
            (width, height), extension = info
            cover = width * height, extension, data
    if not cover:
        destination = cover_directory / (key + ".png")
        fallback_art(destination, key)
        return destination.name
    _, extension, data = cover
    info = image_size(data)
    if resize and info and (max(info[0]) > 1400 or extension == ".gif"):
        # UIKit and the carousel reuse a small, static cover for large originals.
        try:
            with TemporaryDirectory(prefix="cover-", dir=cover_directory) as directory:
                scratch = Path(directory)
                source, output = scratch / ("source" + extension), scratch / "cover.png"
                source.write_bytes(data)
                run_ffmpeg(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                            "-i", source, "-vf",
                            "scale=w=768:h=768:force_original_aspect_ratio=decrease",
                            "-frames:v", "1", "-threads", "1", output], scratch)
                data, extension = output.read_bytes(), ".png"
        except (OSError, RuntimeError, subprocess.CalledProcessError):
            pass
    destination = cover_directory / (key + extension)
    destination.write_bytes(data)
    return destination.name


def inspect_movie(path, key, cover_directory, stamp, sidecar=None, sidecar_stamp=None):
    version, fps, frame_count, tags = read_movie(path)
    sounds, names = [], {}
    info, cover, jpeg_tables = {}, None, b""
    for tag, data in tags:
        if tag == 14:
            sound = parse_sound(data)
            sounds.append({"id": sound.id, "seconds": sound.frames / sound.rate,
                           "audioHash": hashlib.sha256(data[2:]).hexdigest(),
                           "codec": {0: "PCM", 2: "MP3", 3: "PCM"}.get(sound.codec, str(sound.codec)),
                           "playable": sound.supported and sound.frames > 0})
        elif tag in (56, 76):
            names.update(names_from_tag(data))
        elif tag == 77 and len(data) < 128_000:
            try:
                metadata = ET.fromstring(bytes(data).rstrip(b"\0"))
                for name in ("title", "creator"):
                    value = next(("".join(node.itertext()).strip() for node in metadata.iter()
                                  if node.tag.rsplit("}", 1)[-1].lower() == name), "")
                    if value:
                        info[name] = value[:200]
            except ET.ParseError:
                pass
        elif tag == 8:
            jpeg_tables = bytes(data)
        elif tag in (6, 20, 21, 35, 36, 90):
            try:
                candidate = bitmap(tag, data, jpeg_tables)
                if candidate and (not cover or cover[0] < candidate[0]):
                    cover = candidate
            except (ValueError, zlib.error, struct.error):
                pass
    for index, sound in enumerate(sounds, 1):
        sound["title"] = names.get(sound["id"]) or f"Loop {index:02d}"
    # Keep the album key stable for old analysis cache migration. The cover
    # key is independent so a new sidecar or extractor bypasses WebKit's cache.
    art_key = hashlib.sha256(repr((key, INDEX_VERSION, sidecar_stamp)).encode()).hexdigest()[:24]
    cover_name = save_cover(cover_directory, art_key, cover, sidecar)
    return {"key": key, "stamp": stamp, "filename": path.name, "title": info.get("title", path.stem),
            "artist": info.get("creator", ""), "version": version, "fps": fps, "frames": frame_count,
            "size": stamp[0], "cover": cover_name, "tracks": sounds, "format": "SWF",
            "indexVersion": INDEX_VERSION, "sidecar": sidecar_stamp}


def inspect_lpak(path, key, cover_directory, stamp, sidecar, sidecar_stamp):
    return lpak_entry(path, key, cover_directory, stamp, sidecar, sidecar_stamp, *inspect_package(path))


def lpak_entry(path, key, cover_directory, stamp, sidecar, sidecar_stamp, project, tracks, images, *, resize=True):
    cover = None
    for data in images:
        data = normalize_flash_jpeg(data)
        info = image_size(data)
        if info:
            (width, height), extension = info
            if cover is None or width * height > cover[0]:
                cover = width * height, extension, data
    art_key = hashlib.sha256(repr((key, INDEX_VERSION, sidecar_stamp)).encode()).hexdigest()[:24]
    cover_name = save_cover(cover_directory, art_key, cover, sidecar, resize=resize)
    title, artist = project.get("name"), project.get("artist")
    return {
        "key": key, "stamp": stamp, "filename": path.name,
        "title": title.strip()[:200] if isinstance(title, str) and title.strip() else path.stem,
        "artist": artist.strip()[:200] if isinstance(artist, str) else "",
        "size": stamp[0], "cover": cover_name, "tracks": tracks, "format": "LPAK",
        "indexVersion": INDEX_VERSION, "sidecar": sidecar_stamp,
    }


class Library:
    def __init__(self, root, storage):
        self.root, self.storage = root, storage
        self.covers = storage / "covers"
        self.covers.mkdir(parents=True, exist_ok=True)
        self.paths = {}

    @staticmethod
    def identity(path, stamp=None):
        if stamp is None:
            stat = path.stat()
            stamp = [stat.st_size, stat.st_mtime_ns]
        encoded = json.dumps([str(path), stamp], ensure_ascii=True).encode()
        return hashlib.sha256(encoded).hexdigest()[:24], stamp

    def inspect_import(self, name, prepared=None):
        path = self.root / name
        if prepared:
            stamp, project, tracks, images = prepared
            key, _ = self.identity(path, stamp)
            return lpak_entry(path, key, self.covers, stamp, None, None, project, tracks, images, resize=False)
        key, stamp = self.identity(path)
        sidecar = next((candidate for candidate in self.root.iterdir()
                        if candidate.stem.casefold() == path.stem.casefold()
                        and candidate.suffix.lower() in IMAGE_EXTENSIONS
                        and not candidate.is_symlink() and candidate.is_file()), None)
        sidecar_stamp = None
        if sidecar:
            stat = sidecar.stat()
            sidecar_stamp = [sidecar.name, stat.st_size, stat.st_mtime_ns]
        # This runs in the download thread, which doesn't own a-Shell's FFmpeg session.
        return lpak_entry(path, key, self.covers, stamp, sidecar, sidecar_stamp, *inspect_package(path), resize=False)

    def scan(self, previous=None):
        try:
            cached = json.loads((self.storage / "library.json").read_text(encoding="utf-8"))
            cached = {item["key"]: item for item in cached if isinstance(item, dict)}
        except (OSError, ValueError, KeyError, TypeError):
            cached = {item["key"]: item for item in previous or []}
        entries, errors, paths = [], [], {}
        migrated_titles = False
        files = sorted(self.root.iterdir(), key=lambda entry: entry.name.casefold())
        sidecars = {file.stem.casefold(): file for file in files
                    if file.suffix.lower() in IMAGE_EXTENSIONS and file.is_file() and not file.is_symlink()}
        for path in files:
            suffix = path.suffix.lower()
            if suffix not in (".swf", ".lpak") or path.is_symlink() or not path.is_file():
                continue
            try:
                key, stamp = self.identity(path)
                item = cached.get(key)
                sidecar = sidecars.get(path.stem.casefold())
                sidecar_stamp = None
                if sidecar:
                    image_stat = sidecar.stat()
                    sidecar_stamp = [sidecar.name, image_stat.st_size, image_stat.st_mtime_ns]
                if (not item or item.get("indexVersion") != INDEX_VERSION
                        or item.get("sidecar") != sidecar_stamp
                        or not (self.covers / item["cover"]).is_file()):
                    inspect = inspect_lpak if suffix == ".lpak" else inspect_movie
                    item = inspect(path, key, self.covers, stamp, sidecar, sidecar_stamp)
                for number, track in enumerate(item["tracks"], 1):
                    if track["title"] == f"Луп {number:02d}":
                        track["title"] = f"Loop {number:02d}"
                        migrated_titles = True
                paths[key] = path
                entries.append(item)
            except (OSError, ValueError, RuntimeError, KeyError, zipfile.BadZipFile, zlib.error) as error:
                errors.append(f"{path.name} — {error}")
        if migrated_titles or entries != list(cached.values()):
            write_json(self.storage / "library.json", entries)
        self.paths = paths
        return entries, errors
