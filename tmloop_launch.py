"""Start the long-lived owner as a direct a-Shell command, outside dash."""

from contextlib import contextmanager
import ctypes as c
import json
import os
from pathlib import Path
import plistlib
import re
from urllib.parse import quote
from uuid import uuid4

from swflibrary import write_json
from swfplay import Bool, P

COMMAND = "python3-tmloop-native"


def shell_argument(value):
    value = str(value)
    if any(char in value for char in "\0\r\n\x1e"):
        raise ValueError("The path contains an unsupported control character.")
    return "'" + value.replace("'", "'\\''") + "'"


def request_launch(audio, folder, entry, tickets):
    process = c.CDLL(None)
    flag = c.c_bool.in_dll(process, "joinMainThread")

    def bundle_path(key):
        bundle = audio.send(audio.cls("NSBundle"), "mainBundle")
        value = audio.send(bundle, key)
        return Path(audio.send(value, "UTF8String", c.c_char_p).decode())

    def launch():
        if flag.value:
            raise RuntimeError("The native player is already running. Close it with Exit.")
        resources = bundle_path("resourcePath")
        with (resources / "commandDictionary.plist").open("rb") as stream:
            definition = plistlib.load(stream).get("python3")
        if not isinstance(definition, list) or len(definition) != 4:
            raise RuntimeError("a-Shell has no python3 command configured.")
        with (bundle_path("bundlePath") / "Info.plist").open("rb") as stream:
            info = plistlib.load(stream)
        scheme = next((scheme for item in info.get("CFBundleURLTypes", [])
                       for scheme in item.get("CFBundleURLSchemes", [])
                       if re.fullmatch("ashell[a-zA-Z0-9]*", scheme)), None)
        if not scheme:
            raise RuntimeError("a-Shell has no command launch URL scheme.")
        registry = tickets / "commands.plist"
        registry.write_bytes(plistlib.dumps({COMMAND: [*definition[:3], "no"]}))
        process.addCommandList.argtypes, process.addCommandList.restype = [P], P
        error = process.addCommandList(audio.string(registry))
        if error:
            raise RuntimeError(audio.error(error))

        audio.framework("UIKit")
        token = uuid4().hex
        ticket = tickets / (token + ".json")
        command = " ".join([COMMAND, shell_argument(entry), "--joined", token])
        url = audio.send(audio.cls("NSURL"), "URLWithString:", P, (P,),
                         audio.string(scheme + "://" + quote(command, safe="")))
        app = audio.send(audio.cls("UIApplication"), "sharedApplication")
        if not url or not audio.send(app, "canOpenURL:", Bool, (P,), url):
            raise RuntimeError("a-Shell was unable to launch TM Loop.")
        write_json(ticket, {"folder": str(folder), "pid": os.getpid()})
        flag.value = True
        try:
            options = audio.send(audio.cls("NSDictionary"), "dictionary")
            audio.send(app, "openURL:options:completionHandler:", None, (P, P, P), url, options, None)
        except BaseException:
            flag.value = False
            ticket.unlink(missing_ok=True)
            raise

    audio.main(launch)


@contextmanager
def joined_launch(tickets, token):
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid launch token.")
    ticket = tickets / (token + ".json")
    data = json.loads(ticket.read_text(encoding="utf-8"))
    flag = c.c_bool.in_dll(c.CDLL(None), "joinMainThread")
    if data["pid"] != os.getpid() or not flag.value:
        raise RuntimeError("This launch has expired. Run tmloop again.")
    try:
        ticket.unlink()
        yield Path(data["folder"])
    finally:
        flag.value = False
