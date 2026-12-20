"""Geometry Dash's music library: the songs the game offers in its song picker.

The game downloads a list of songs/artists/tags from its CDN (musiclibrary_02.dat: base64 of zlib text) and
fetches a song from the same CDN as <id>.ogg. This module reads that list so PodBridge can browse it and
download songs as tagged MP3s (the iPod can't play Ogg). Songs with an id below 10,000,000 come from
Newgrounds and are handled by newgrounds.py.
"""
from __future__ import annotations

import base64
import logging
import shutil
import tempfile
import threading
import time
import urllib.parse
import zlib
from pathlib import Path

import httpx

from . import config, metadata
from .newgrounds import _safe

log = logging.getLogger("podbridge.gdmusic")

CDN = "https://geometrydashfiles.b-cdn.net/music"
LIST_URL = f"{CDN}/musiclibrary_02.dat"
MAX_AGE = 24 * 3600

_lock = threading.Lock()
_cache: dict | None = None


def _decode(raw: bytes) -> str:
    raw = raw.strip()
    return zlib.decompress(base64.urlsafe_b64decode(raw + b"=" * (-len(raw) % 4)), 15 | 32).decode("utf-8", "replace")


def _fetch() -> str:
    f = config.CACHE_DIR / "gd_musiclibrary.dat"
    f.parent.mkdir(parents=True, exist_ok=True)
    if f.exists() and time.time() - f.stat().st_mtime < MAX_AGE:
        return _decode(f.read_bytes())
    try:
        r = httpx.get(LIST_URL, timeout=60, follow_redirects=True, headers={"User-Agent": ""})
        r.raise_for_status()
        text = _decode(r.content)
        f.write_bytes(r.content)
        return text
    except (httpx.HTTPError, zlib.error, ValueError):
        if f.exists():
            return _decode(f.read_bytes())          # offline: use the last copy
        raise RuntimeError("Couldn't load Geometry Dash's music list. Check your internet connection.")


def _u(s: str) -> str:
    return urllib.parse.unquote(s).strip()


def library() -> dict:
    global _cache
    with _lock:
        if _cache is None or time.time() - _cache["at"] > MAX_AGE:
            parts = _fetch().split("|")
            artists = {}
            for a in parts[1].split(";"):
                f = a.split(",")
                if len(f) >= 2:
                    artists[f[0]] = _u(f[1])
            tags = {}
            for t in parts[3].split(";"):
                f = t.split(",")
                if len(f) >= 2:
                    tags[f[0]] = f[1]
            songs = []
            for s in parts[2].split(";"):
                f = s.split(",")
                if len(f) < 6:
                    continue
                songs.append({"id": int(f[0]), "title": _u(f[1]), "artist": artists.get(f[2], "Unknown"),
                              "size": int(f[3] or 0), "seconds": int(f[4] or 0),
                              "tags": [tags[x] for x in f[5].split(".") if x in tags],
                              "order": int(f[-1] or 0) if f[-1].isdigit() else 0})
            songs.sort(key=lambda x: -x["order"])        # newest additions first
            _cache = {"at": time.time(), "songs": songs, "tags": sorted(set(tags.values()))}
        return _cache


def search(q: str = "", tag: str = "", offset: int = 0, limit: int = 60) -> dict:
    lib = library()
    words = [w for w in q.lower().split() if w]
    out = [s for s in lib["songs"]
           if (not tag or tag in s["tags"])
           and all(w in f'{s["title"]} {s["artist"]}'.lower() for w in words)]
    return {"total": len(out), "songs": out[offset:offset + limit], "tags": lib["tags"]}


def download(song_id: int) -> dict:
    """Download one song as an MP3 into <library>/Downtify/Geometry Dash/<artist>/."""
    song = next((s for s in library()["songs"] if s["id"] == song_id), None)
    if song is None:
        raise RuntimeError("That song isn't in Geometry Dash's music list.")
    if song_id < 10_000_000:
        from . import newgrounds
        return newgrounds.download(f"https://www.newgrounds.com/audio/listen/{song_id}")
    work = Path(tempfile.mkdtemp(prefix="pbgd"))
    try:
        r = httpx.get(f"{CDN}/{song_id}.ogg", timeout=180, follow_redirects=True, headers={"User-Agent": ""})
        if r.status_code != 200 or not r.content.startswith(b"OggS"):
            raise RuntimeError(f"Geometry Dash's file server doesn't have this song ({r.status_code}).")
        ogg = work / f"{song_id}.ogg"
        ogg.write_bytes(r.content)
        from .ipod import transcode_to_mp3
        mp3 = work / f"{song_id}.mp3"
        transcode_to_mp3(ogg, mp3, "320k")
        d = config.downloads_dir() / "Geometry Dash" / _safe(song["artist"], "Unknown")
        d.mkdir(parents=True, exist_ok=True)
        dest = d / f"{_safe(song['title'], 'Song')}.mp3"
        n = 2
        while dest.exists():
            dest = d / f"{_safe(song['title'], 'Song')} ({n}).mp3"
            n += 1
        shutil.copyfile(mp3, dest)
        metadata.write_tags(dest, {"title": song["title"], "artist": song["artist"], "albumartist": song["artist"],
                                   "album": "Geometry Dash", "genre": (song["tags"] or [""])[0]})
        log.info("downloaded %s - %s from Geometry Dash -> %s", song["artist"], song["title"], dest)
        return {"path": str(dest), "title": song["title"], "artist": song["artist"]}
    finally:
        shutil.rmtree(work, ignore_errors=True)
