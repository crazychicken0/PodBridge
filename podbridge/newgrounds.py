"""Newgrounds Audio Portal downloads (https://www.newgrounds.com/audio/listen/<id>), via yt-dlp.

Newgrounds puts a browser check ("NG Guard") in front of the site for programs that aren't signed in.
PodBridge doesn't try to get around it: if it blocks the download, sign in to Newgrounds in your browser
and choose that browser under Settings -> Downloads -> cookies (the same setting YouTube uses), or put a
cookies.txt exported from your browser at ~/PodBridge/newgrounds-cookies.txt. Signed-in members skip the check.
"""
from __future__ import annotations

import logging
import re
import shutil
import tempfile
import threading
from pathlib import Path

from . import config, metadata
from .downtify import COOKIE_BROWSERS

log = logging.getLogger("podbridge.newgrounds")

URL_RE = re.compile(r"https?://(?:www\.)?newgrounds\.com/audio/listen/(\d+)", re.I)
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def is_newgrounds(url: str) -> bool:
    return bool(URL_RE.match(url.strip()))


def _opts(**extra) -> dict:
    o = {"quiet": True, "no_warnings": True, "noplaylist": True, "noprogress": True}
    cookie_file = config.APP_DIR / "newgrounds-cookies.txt"
    browser = config.load().get("cookies_browser") or ""
    if cookie_file.is_file():
        o["cookiefile"] = str(cookie_file)
    elif browser in COOKIE_BROWSERS:
        o["cookiesfrombrowser"] = (browser,)
    o.update(extra)
    return o


def _explain(e: Exception) -> str:
    s = str(e)
    if "403" in s or "Forbidden" in s:
        return ("Newgrounds blocked the download with its browser check. Sign in to Newgrounds in your browser, then pick "
                "that browser in Settings -> Downloads (cookies) and try again.")
    return s.replace("ERROR: ", "")[-300:]


def info(url: str) -> dict:
    import yt_dlp
    with yt_dlp.YoutubeDL(_opts()) as ydl:
        try:
            return ydl.extract_info(url.strip(), download=False)
        except yt_dlp.utils.DownloadError as e:
            raise RuntimeError(_explain(e)) from e


def preview(url: str) -> dict:
    i = info(url)
    return {"kind": "track", "name": i.get("title") or "", "count": 1,
            "song": {"title": i.get("title") or "", "artists": i.get("uploader") or i.get("artist") or "",
                     "album": "Newgrounds", "cover": i.get("thumbnail") or "", "year": (i.get("upload_date") or "")[:4],
                     "duration": int(i.get("duration") or 0), "explicit": False, "url": url.strip()}}


def _safe(s: str, fallback: str) -> str:
    return (_BAD.sub("_", (s or "").strip()).rstrip(". ") or fallback)[:80]


def download(url: str) -> dict:
    """Download one Newgrounds song as an MP3 into <library>/Downtify/Newgrounds/<artist>/<title>.mp3."""
    import httpx
    import yt_dlp

    work = Path(tempfile.mkdtemp(prefix="pbng"))
    try:
        with yt_dlp.YoutubeDL(_opts(format="bestaudio/best", outtmpl=str(work / "%(id)s.%(ext)s"))) as ydl:
            try:
                i = ydl.extract_info(url.strip(), download=True)
            except yt_dlp.utils.DownloadError as e:
                raise RuntimeError(_explain(e)) from e
        src = next((p for p in work.iterdir() if p.stem == str(i["id"])), None)
        if src is None:
            raise RuntimeError("Newgrounds download finished but no audio file was found.")
        if src.suffix.lower() != ".mp3":
            from .ipod import transcode_to_mp3
            mp3 = work / f"{i['id']}.mp3"
            transcode_to_mp3(src, mp3, "320k")
            src = mp3
        title = i.get("title") or f"Newgrounds {i['id']}"
        artist = i.get("uploader") or i.get("artist") or "Newgrounds"
        dest_dir = config.downloads_dir() / "Newgrounds" / _safe(artist, "Newgrounds")
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{_safe(title, 'Song')}.mp3"
        n = 2
        while dest.exists():
            dest = dest_dir / f"{_safe(title, 'Song')} ({n}).mp3"
            n += 1
        shutil.copyfile(src, dest)
        cover = None
        if i.get("thumbnail"):
            try:
                r = httpx.get(i["thumbnail"], timeout=30, follow_redirects=True)
                if r.status_code == 200 and r.content[:3] == b"\xff\xd8\xff" or r.content[:8] == b"\x89PNG\r\n\x1a\n":
                    cover = r.content
            except httpx.HTTPError:
                pass
        year = (i.get("upload_date") or "")[:4]
        metadata.write_tags(dest, {"title": title, "artist": artist, "albumartist": artist, "album": "Newgrounds",
                                   "year": int(year) if year.isdigit() else 0, "genre": i.get("genre") or "",
                                   "comment": f"https://www.newgrounds.com/audio/listen/{i['id']}"},
                            cover=cover)
        log.info("downloaded %s - %s from Newgrounds -> %s", artist, title, dest)
        return {"path": str(dest), "title": title, "artist": artist}
    finally:
        shutil.rmtree(work, ignore_errors=True)
