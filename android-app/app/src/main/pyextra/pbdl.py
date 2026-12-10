"""Music downloader for the Android app (a small stand-in for Downtify).

Accepts YouTube / YouTube Music links (video, playlist), Spotify links (track, album, playlist)
and plain "artist - title" searches. Audio comes from YouTube via yt-dlp, is converted to MP3 by
the app's ffmpeg, tagged, and filed as <library>/Downtify/<Artist>/<Album>/<Title>.mp3.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
import time
from pathlib import Path

import httpx

log = logging.getLogger("pbdl")
JS_RUNTIMES = {"quickjs": {}}      # the Android app solves YouTube challenges in a WebView (see pbandroid)
UA = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/124 Mobile Safari/537.36"
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe(s: str, fallback: str) -> str:
    s = _BAD.sub("_", (s or "").strip()).rstrip(". ")
    return (s or fallback)[:80]


def kind_of(text: str) -> str:
    t = text.strip()
    if re.match(r"https?://(open\.)?spotify\.com/", t) or t.startswith("spotify:"):
        return "spotify"
    if re.match(r"https?://([\w-]+\.)?(youtube\.com|youtu\.be)/", t):
        return "youtube"
    return "search"


# ---------------------------------------------------------------- Spotify (no account: public embed pages)
def spotify_tracks(url: str) -> tuple[str, list[dict]]:
    m = re.search(r"(track|album|playlist)[/:]([A-Za-z0-9]+)", url)
    if not m:
        raise ValueError("couldn't read that Spotify link")
    typ, sid = m.groups()
    r = httpx.get(f"https://open.spotify.com/embed/{typ}/{sid}", headers={"User-Agent": UA},
                  timeout=30, follow_redirects=True)
    r.raise_for_status()
    mm = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', r.text, re.S)
    if not mm:
        raise ValueError("Spotify didn't return the song list (the link may be private)")
    ent = json.loads(mm.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    name = ent.get("name") or ent.get("title") or typ
    out = []
    if typ == "track":
        arts = [a["name"] for a in ent.get("artists", []) if a.get("name")]
        out.append({"title": ent.get("name") or ent.get("title"), "artist": ", ".join(arts) or ent.get("subtitle", ""),
                    "album": (ent.get("albumOfTrack") or {}).get("name", ""), "duration": (ent.get("duration") or 0) / 1000})
    else:
        for t in ent.get("trackList", []):
            out.append({"title": t.get("title"), "artist": t.get("subtitle", ""),
                        "album": name if typ == "album" else "", "duration": (t.get("duration") or 0) / 1000})
    return name, [t for t in out if t["title"]]


_ytm = None


def ytm_find(artist: str, title: str, duration: float = 0) -> dict | None:
    """Best YouTube Music song for artist+title."""
    global _ytm
    from ytmusicapi import YTMusic
    if _ytm is None:
        _ytm = YTMusic()
    res = _ytm.search(f"{artist} {title}".strip(), filter="songs", limit=6)
    best, score = None, 1e9
    for i, s in enumerate(res):
        if not s.get("videoId"):
            continue
        d = abs((s.get("duration_seconds") or 0) - duration) if duration else 0
        sc = d * 2 + i
        if sc < score:
            best, score = s, sc
    return best


# ---------------------------------------------------------------- download one YouTube video
def _clean_artist(a: str) -> str:
    return re.sub(r"\s*-\s*Topic$", "", a or "").strip()


def _fields_from_info(info: dict, hint: dict | None) -> dict:
    hint = hint or {}
    title = hint.get("title") or info.get("track") or info.get("title") or "Unknown"
    artist = hint.get("artist") or info.get("artist") or _clean_artist(info.get("uploader") or info.get("channel") or "")
    if not info.get("track") and not hint.get("title") and " - " in title:
        a, _, t = title.partition(" - ")       # "Artist - Title" video names
        artist, title = artist if info.get("artist") else a.strip(), t.strip()
    f = {"title": title, "artist": artist, "album": hint.get("album") or info.get("album") or "",
         "year": info.get("release_year") or 0}
    if info.get("track_number"):
        f["track"] = info["track_number"]
    return f


def _cover(info: dict) -> bytes | None:
    thumbs = [t for t in info.get("thumbnails") or [] if t.get("url", "").startswith("http")]
    thumbs.sort(key=lambda t: (t.get("preference") or 0, (t.get("width") or 0) * (t.get("height") or 0)))
    for t in reversed(thumbs[-4:]):
        try:
            r = httpx.get(t["url"], timeout=20, headers={"User-Agent": UA})
            if r.status_code == 200 and len(r.content) > 2000:
                out = _square_jpeg(r.content)
                if out[:3] == b"\xff\xd8\xff":          # only keep what really decoded as an image
                    return out
        except Exception:
            continue
    return None


def _square_jpeg(data: bytes) -> bytes:
    """YouTube Music thumbnails are 16:9 with the cover in the middle: crop to a square."""
    try:
        from io import BytesIO
        from PIL import Image
        im = Image.open(BytesIO(data)).convert("RGB")
        w, h = im.size
        if w > h * 1.2:
            s = h
            im = im.crop(((w - s) // 2, 0, (w - s) // 2 + s, s))
        im.thumbnail((600, 600))
        out = BytesIO()
        im.save(out, "JPEG", quality=90)
        return out.getvalue()
    except Exception:
        return data


def ydl_opts(outdir: Path, progress=None) -> dict:
    o = {
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl": str(outdir / "%(id)s.%(ext)s"),
        "quiet": True, "no_warnings": True, "noprogress": True,
        "js_runtimes": JS_RUNTIMES,
        "remote_components": set(),          # use the bundled yt-dlp-ejs solver, never download one
        "retries": 5, "fragment_retries": 5, "socket_timeout": 30,
        "ignoreerrors": False, "noplaylist": True,
        "logger": _YLog(),
    }
    if progress:
        o["progress_hooks"] = [lambda d: progress(d)]
    return o


class _YLog:
    def debug(self, m):
        if m.startswith("[debug]"):
            return
        log.info("yt-dlp: %s", m)

    def info(self, m):
        log.info("yt-dlp: %s", m)

    def warning(self, m):
        log.warning("yt-dlp: %s", m)

    def error(self, m):
        log.error("yt-dlp: %s", m)


def download_video(video_url: str, hint: dict | None, transcode, say, dest_root: Path) -> Path:
    """One YouTube video -> tagged MP3 in the library. `transcode(src, dst, bitrate)` makes the MP3."""
    from yt_dlp import YoutubeDL
    from podbridge import metadata

    tmp = Path(tempfile.mkdtemp(prefix="pbdl"))
    try:
        with YoutubeDL(ydl_opts(tmp)) as ydl:
            say("Looking up the audio...")
            info = ydl.extract_info(video_url, download=False)
            if info.get("_type") == "playlist":
                info = info["entries"][0]
            say(f"Downloading: {info.get('title')}")
            info = ydl.extract_info(info.get("webpage_url") or video_url, download=True)
            src = Path(ydl.prepare_filename(info))
        if not src.exists():
            cands = [p for p in tmp.iterdir() if p.is_file()]
            if not cands:
                raise RuntimeError("yt-dlp finished but left no file")
            src = cands[0]
        f = _fields_from_info(info, hint)
        say(f"Converting to MP3: {f['title']}")
        mp3 = tmp / "out.mp3"
        transcode(src, mp3, "320k")
        metadata.write_tags(mp3, f, cover=_cover(info), only_missing=False)
        d = dest_root / _safe(f["artist"], "Unknown Artist") / _safe(f["album"], "Singles")
        d.mkdir(parents=True, exist_ok=True)
        dest = d / f"{_safe(f['title'], 'Track')}.mp3"
        n = 2
        while dest.exists():
            dest = d / f"{_safe(f['title'], 'Track')} ({n}).mp3"
            n += 1
        shutil.move(str(mp3), dest)
        t0 = time.time() - 60                 # so the library scan doesn't treat it as still being written
        import os
        os.utime(dest, (t0, t0))
        return dest
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def add(text: str, transcode, say, dest_root: Path, cancelled=lambda: False) -> list[Path]:
    """Handle whatever the user pasted. Returns the files added."""
    text = text.strip()
    k = kind_of(text)
    done: list[Path] = []
    errors = 0
    if k == "youtube":
        from yt_dlp import YoutubeDL
        with YoutubeDL({**ydl_opts(Path(tempfile.gettempdir())), "extract_flat": "in_playlist", "noplaylist": False,
                        "skip_download": True}) as ydl:
            say("Reading the link...")
            info = ydl.extract_info(text, download=False)
        entries = info.get("entries")
        urls = [e.get("url") or f"https://www.youtube.com/watch?v={e['id']}" for e in entries if e] if entries \
            else [info.get("webpage_url") or text]
        say(f"{len(urls)} song(s) found")
        jobs = [(u, None) for u in urls]
    elif k == "spotify":
        name, tr = spotify_tracks(text)
        say(f"Spotify: {name} ({len(tr)} song(s))")
        jobs = []
        for t in tr:
            hit = ytm_find(t["artist"], t["title"], t.get("duration") or 0)
            if not hit:
                say(f"No match on YouTube Music: {t['artist']} - {t['title']}")
                errors += 1
                continue
            jobs.append((f"https://music.youtube.com/watch?v={hit['videoId']}", t))
    else:
        hit = ytm_find("", text)
        if not hit:
            raise RuntimeError(f"nothing found for \"{text}\"")
        a = ", ".join(x["name"] for x in hit.get("artists", []))
        jobs = [(f"https://music.youtube.com/watch?v={hit['videoId']}",
                 {"title": hit["title"], "artist": a, "album": (hit.get("album") or {}).get("name", "")})]
    for i, (u, hint) in enumerate(jobs, 1):
        if cancelled():
            say("Cancelled")
            break
        say(f"[{i}/{len(jobs)}]")
        try:
            done.append(download_video(u, hint, transcode, say, dest_root))
            say(f"Added: {done[-1].stem}")
        except Exception as e:
            errors += 1
            say(f"Failed: {e}")
            log.exception("download failed: %s", u)
    say(f"Done: {len(done)} added" + (f", {errors} failed" if errors else ""))
    return done
