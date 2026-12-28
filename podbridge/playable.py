"""An MP3 copy of a song the browser can't decode (ALAC, AIFF), for the music player."""
from __future__ import annotations

import hashlib
import os
import subprocess
import threading
from pathlib import Path

from . import config

_DIR = config.CACHE_DIR / "player"
_KEEP = 40                       # converted songs kept on disk
_lock = threading.Lock()         # one conversion at a time


def as_mp3(src: Path) -> Path:
    st = src.stat()
    name = hashlib.sha1(f"{src}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest() + ".mp3"
    out = _DIR / name
    with _lock:
        if out.exists():
            return out
        _DIR.mkdir(parents=True, exist_ok=True)
        part = out.with_suffix(".part.mp3")
        try:
            r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vn", "-b:a", "256k", str(part)],
                               capture_output=True, timeout=600,
                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            if r.returncode != 0:
                raise RuntimeError("This song can't be converted for playback")
            part.replace(out)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise RuntimeError(f"ffmpeg couldn't convert this song: {e}")
        finally:
            part.unlink(missing_ok=True)
        for old in sorted(_DIR.glob("*.mp3"), key=lambda p: p.stat().st_mtime)[:-_KEEP]:
            try:
                old.unlink()
            except OSError:
                pass             # still being played
    return out
