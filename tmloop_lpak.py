"""Read and write the Looper Player ZIP package format."""

from hashlib import sha256
from io import BytesIO
import json
import math
from pathlib import Path, PurePosixPath
import shutil
import sys
from tempfile import TemporaryDirectory
import zipfile

from swfplay import run_ffmpeg

sys.path.insert(0, str(Path(__file__).with_name("vendor")))
from mutagen import File as audio_info, MutagenError

MANIFEST_LIMIT = 4 * 1024 * 1024
MEDIA_LIMIT = 128 * 1024 * 1024
AUDIO_SUFFIXES = {".aac", ".aif", ".aiff", ".caf", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav"}
IMAGE_SUFFIXES = {".gif", ".jpeg", ".jpg", ".png"}


def read_member(archive, name, limit=MEDIA_LIMIT):
    info = archive.getinfo(name)
    if info.is_dir() or not 0 < info.file_size <= limit:
        raise ValueError(f"Invalid LPAK member size: {name}")
    return archive.read(info)


def member_name(archive, value, suffixes):
    if not isinstance(value, str) or "\\" in value or "\0" in value:
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or path.suffix.lower() not in suffixes:
        return None
    name = path.as_posix()
    for candidate in (name, "assets/" + name):
        try:
            if not archive.getinfo(candidate).is_dir():
                return candidate
        except KeyError:
            pass
    return None


def metadata(data, filename):
    try:
        data_file = BytesIO(data)
        data_file.name = filename
        record = audio_info(data_file)
        info = record.info if record is not None else None
        length = info.length if info else None
        if length is not None and math.isfinite(length) and length > 0:
            return length, getattr(info, "sample_rate", None), getattr(info, "channels", None)
    except (MutagenError, ValueError, AttributeError):
        pass
    return None, None, None


def loop_points(entity, seconds, rate, channels):
    start, end = entity.get("loopStart", 0), entity.get("loopEnd")
    # Looper Player stores interleaved sample counts.
    if type(start) is not int or type(end) is not int or not 0 <= start < end or not rate or not channels:
        return None
    first, last = start // channels, end // channels
    if first >= last or (seconds and last > round(seconds * rate) + rate // 20):
        return None
    return first, last


def audio_member(number, suffix):
    return f"assets/audio/{number:03d}{suffix.lower()}"


def package_track(number, label, member, digest, duration, points=None):
    return {
        "id": number, "title": label.strip()[:160] if isinstance(label, str) and label.strip() else f"Loop {number:02d}",
        "seconds": duration, "codec": PurePosixPath(member).suffix[1:].upper(),
        "playable": True, "member": member, "clip": points,
        "audioHash": sha256(digest + repr(points).encode()).hexdigest(),
    }


def inspect_package(path):
    with zipfile.ZipFile(path) as archive:
        manifest = json.loads(read_member(archive, "project.json", MANIFEST_LIMIT))
        if not isinstance(manifest, dict) or not isinstance(manifest.get("entities"), list):
            raise ValueError("The LPAK has no valid project.json entity list.")
        project = manifest.get("project")
        project = project if isinstance(project, dict) else {}
        tracks, pictures, assets = [], [], {}
        for entity in manifest["entities"]:
            if not isinstance(entity, dict):
                continue
            image = member_name(archive, entity.get("imagePath"), IMAGE_SUFFIXES)
            if image and entity.get("type") == "image":
                pictures.append(image)
            member = member_name(archive, entity.get("audioFilePath"), AUDIO_SUFFIXES)
            if not member:
                continue
            if member not in assets:
                contents = read_member(archive, member)
                assets[member] = (sha256(contents).digest(), *metadata(contents, member))
            digest, length, rate, channels = assets[member]
            points = loop_points(entity, length, rate, channels)
            duration = (points[1] - points[0]) / rate if points else length
            tracks.append(package_track(len(tracks) + 1, entity.get("buttonText"), member, digest, duration, points))
        images = []
        for name in dict.fromkeys(pictures):
            try:
                images.append(read_member(archive, name, 24 * 1024 * 1024))
            except ValueError:
                pass
        return project, tracks, images


def render_package_audio(package, track, output, session, *, filters=(), options=("-c:a", "pcm_s16le")):
    with TemporaryDirectory(prefix="lpak-audio-", dir=session) as directory:
        scratch = Path(directory)
        source = scratch / ("source" + PurePosixPath(track["member"]).suffix.lower())
        with zipfile.ZipFile(package) as archive:
            info = archive.getinfo(track["member"])
            if not 0 < info.file_size <= MEDIA_LIMIT:
                raise ValueError("The embedded audio is too large.")
            with archive.open(info) as media, source.open("wb") as target:
                shutil.copyfileobj(media, target)
        arguments = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                     "-i", source, "-map", "0:a:0"]
        if track.get("clip"):
            first, last = track["clip"]
            filters = (f"atrim=start_sample={first}:end_sample={last}", *filters)
        if filters:
            arguments += ["-af", ",".join(filters)]
        run_ffmpeg([*arguments, *options, output], scratch)


def write_package(archive, title, artist, source, cover, tracks, *, source_node=None, progress=None):
    # Stock Looper Player layouts use an image entity and audio buttons.
    canvas = 500
    stride, columns = 56, 4
    x_padding, y_padding = 10, canvas if cover else 0
    entities = []
    if cover:
        image = f"images/cover{cover.suffix.lower()}"
        archive.write(cover, "assets/" + image)
        entities.append({"type": "image", "id": "cover", "name": "Cover", "imagePath": image,
                         "x": 0, "y": 0, "width": canvas, "height": canvas, "visible": True,
                         "opacity": 1, "zOrder": 0})
    for index, (name, path) in enumerate(tracks):
        number = index + 1
        if progress:
            progress(number, len(tracks))
        member = audio_member(number, path.suffix)
        archive.write(path, member)
        entities.append({"type": "button", "id": f"loop_{number}", "name": name,
                         "buttonText": name, "fontSize": 14, "visible": True, "opacity": 1,
                         "x": x_padding + index % columns * 122, "y": y_padding + index // columns * stride + 8,
                         "width": 112, "height": 46, "zOrder": number,
                         "audioFilePath": member.removeprefix("assets/"), "loopAudio": True})
    height = y_padding + math.ceil(len(tracks) / columns) * stride + x_padding
    project = {"name": title, "artist": artist, "source": source,
               "previewWidth": canvas, "previewHeight": height}
    if source_node:
        project["sourceNode"] = source_node
    archive.writestr("project.json", json.dumps({"project": project, "entities": entities}, ensure_ascii=False))
