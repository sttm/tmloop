"""Persist player checkpoints next to the app, outside temporary sessions."""

from datetime import datetime
import os
from threading import Lock


LOG_NAME = "TM-Loop-Diagnostics.txt"
LOG_LIMIT = 128 * 1024


def error_code(error):
    name = type(error).__name__
    return f"{name} errno={error.errno}" if isinstance(error, OSError) else name


class Diagnostics:
    def __init__(self, path):
        self.path = path
        self.lock = Lock()

    def __call__(self, message):
        line = f"{datetime.now().astimezone().isoformat(timespec='milliseconds')} pid={os.getpid()} {message}\n"
        with self.lock:
            try:
                if self.path.exists() and self.path.stat().st_size >= LOG_LIMIT:
                    with self.path.open("rb") as stream:
                        stream.seek(-(LOG_LIMIT // 2), os.SEEK_END)
                        stream.readline()
                        tail = stream.read(LOG_LIMIT // 2)
                    temporary = self.path.with_suffix(".tmp")
                    temporary.write_bytes(tail)
                    temporary.replace(self.path)
                with self.path.open("a", encoding="utf-8") as stream:
                    stream.write(line)
            except OSError:
                pass
