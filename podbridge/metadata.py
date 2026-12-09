"""Read / write / enrich audio metadata: title, artist, album, album artist, year,
genre, track & disc numbers, embedded cover art and embedded (unsynced) lyrics.

Formats: MP3 (ID3v2.3), M4A/AAC/ALAC (MP4 atoms), FLAC, Ogg Vorbis/Opus.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from pathlib import Path

import httpx
import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import (APIC, ID3, ID3NoHeaderError, TALB, TCON, TDRC, TIT2, TPE1, TPE2,
                         TPOS, TRCK, USLT)
from mutagen.mp4 import MP4, MP4Cover

log = logging.getLogger("podbridge.metadata")

AUDIO_EXTS = {".mp3", ".m4a", ".m4p", ".aac", ".mp4", ".flac", ".ogg", ".opus", ".wav", ".aif", ".aiff"}
USER_AGENT = "PodBridge/1.0 (personal iPod sync tool)"

FIELDS = ("title", "artist", "album", "albumartist", "genre", "year",
          "track", "track_total", "disc", "disc_total")


# ---------------------------------------------------------------- helpers
def _first(v):
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    return None if v is None else str(v)


def _num_pair(v) -> tuple[int, int]:
    """'3/12' -> (3, 12); '3' -> (3, 0)."""
    s = _first(v) or ""
    m = re.match(r"\s*(\d+)\s*(?:/\s*(\d+))?", s)
    if not m:
        return 0, 0
    return int(m.group(1)), int(m.group(2) or 0)


def _year(v) -> int:
    m = re.search(r"(\d{4})", _first(v) or "")
    return int(m.group(1)) if m else 0


def strip_lrc(text: str) -> str:
    """Turn LRC (time-synced) lyrics into plain text; the iPod only shows plain lyrics."""
    lines = []
    for line in text.splitlines():
        if re.match(r"^\s*\[(ar|ti|al|by|offset|length|re|ve|au):", line, re.I):
            continue
        lines.append(re.sub(r"\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]", "", line).strip())
    out = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", out)


def norm(s: str) -> str:
    """Normalise a string for matching (case/accents/punctuation-insensitive)."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\s*[\(\[](feat|ft|with)\.?[^\)\]]*[\)\]]", "", s)   # drop (feat. X)
    s = re.sub(r"\s+-\s+(\d{4}\s+)?remaster(ed)?.*$", "", s)
    s = re.sub(r"^the\s+", "", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def match_key(artist: str, title: str) -> str:
    a = norm((artist or "").split(",")[0].split("&")[0].split(" feat")[0])
    return f"{a}|{norm(title)}"


# ---------------------------------------------------------------- reading
def read_info(path: str | Path) -> dict:
    """All metadata of an audio file (never raises for tag problems)."""
    path = Path(path)
    info = {k: "" for k in ("title", "artist", "album", "albumartist", "genre")}
    info.update(year=0, track=0, track_total=0, disc=0, disc_total=0, duration_ms=0,
                bitrate=0, samplerate=44100, lyrics="", has_cover=False, ext=path.suffix.lower())
    try:
        f = mutagen.File(path)
    except Exception as e:  # corrupt file
        log.warning("cannot read %s: %s", path, e)
        f = None
    if f is None:
        info["title"], info["title_from_filename"] = path.stem, True
        return info
    if f.info:
        info["duration_ms"] = int((getattr(f.info, "length", 0) or 0) * 1000)
        info["bitrate"] = int((getattr(f.info, "bitrate", 0) or 0) // 1000)
        info["samplerate"] = int(getattr(f.info, "sample_rate", 44100) or 44100)
    tags = f.tags
    if tags is None:
        info["title"], info["title_from_filename"] = path.stem, True
        return info

    if isinstance(tags, ID3):
        g = lambda k: _first(tags[k].text) if k in tags else ""  # noqa: E731
        info.update(title=g("TIT2"), artist=g("TPE1"), album=g("TALB"), albumartist=g("TPE2"),
                    genre=g("TCON"), year=_year(g("TDRC") or g("TYER")))
        info["track"], info["track_total"] = _num_pair(g("TRCK"))
        info["disc"], info["disc_total"] = _num_pair(g("TPOS"))
        uslt = tags.getall("USLT")
        info["lyrics"] = uslt[0].text if uslt else ""
        info["has_cover"] = bool(tags.getall("APIC"))
    elif isinstance(f, MP4):
        g = lambda k: _first(tags.get(k)) or ""  # noqa: E731
        info.update(title=g("\xa9nam"), artist=g("\xa9ART"), album=g("\xa9alb"), albumartist=g("aART"),
                    genre=g("\xa9gen"), year=_year(g("\xa9day")), lyrics=g("\xa9lyr"))
        if tags.get("trkn"):
            info["track"], info["track_total"] = tags["trkn"][0]
        if tags.get("disk"):
            info["disc"], info["disc_total"] = tags["disk"][0]
        info["has_cover"] = bool(tags.get("covr"))
    else:  # Vorbis comments (FLAC / Ogg / Opus)
        g = lambda k: _first(tags.get(k)) or ""  # noqa: E731
        info.update(title=g("title"), artist=g("artist"), album=g("album"), albumartist=g("albumartist"),
                    genre=g("genre"), year=_year(g("date") or g("year")),
                    lyrics=g("lyrics") or g("unsyncedlyrics"))
        info["track"], t2 = _num_pair(g("tracknumber"))
        info["track_total"] = t2 or _num_pair(g("tracktotal") or g("totaltracks"))[0]
        info["disc"], d2 = _num_pair(g("discnumber"))
        info["disc_total"] = d2 or _num_pair(g("disctotal") or g("totaldiscs"))[0]
        info["has_cover"] = bool(getattr(f, "pictures", None)) or "metadata_block_picture" in tags
    if not info["title"]:
        info["title"] = path.stem
        info["title_from_filename"] = True
    info["lyrics"] = info["lyrics"] or ""
    return info


def get_cover(path: str | Path) -> bytes | None:
    try:
        f = mutagen.File(path)
    except Exception:
        return None
    if f is None or f.tags is None:
        return None
    if isinstance(f.tags, ID3):
        pics = f.tags.getall("APIC")
        if pics:
            front = [p for p in pics if p.type == 3]
            return (front or pics)[0].data
    elif isinstance(f, MP4):
        covr = f.tags.get("covr")
        if covr:
            return bytes(covr[0])
    elif isinstance(f, FLAC):
        if f.pictures:
            return f.pictures[0].data
    else:
        import base64
        b = f.tags.get("metadata_block_picture")
        if b:
            try:
                return Picture(base64.b64decode(b[0])).data
            except Exception:
                return None
    return None


def content_sig(path: str | Path) -> str:
    """'mtime:size|hash': the hash covers every tag, the lyrics and the cover art, so a
    file that was only touched (same tags) can be told from one that was edited."""
    import hashlib
    import json
    path = Path(path)
    st = path.stat()
    info = read_info(path)
    h = hashlib.md5(json.dumps([info[k] for k in FIELDS] + [info["lyrics"]]).encode("utf-8"))
    h.update(get_cover(path) or b"")
    return f"{st.st_mtime_ns}:{st.st_size}|{h.hexdigest()}"


# ---------------------------------------------------------------- writing
def _mime(data: bytes) -> str:
    return "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"


def write_tags(path: str | Path, fields: dict | None = None, *, cover: bytes | None = None,
               lyrics: str | None = None, only_missing: bool = True, allow_empty: bool = False) -> bool:
    """Write metadata into the file. With only_missing, existing values are kept.

    With allow_empty, an empty value ("" or 0) removes that tag; likewise lyrics="" removes
    the lyrics and cover=b"" removes the cover. Returns True if the file was changed.
    """
    path = Path(path)
    fields = {k: v for k, v in (fields or {}).items()
              if k in FIELDS and v is not None and (allow_empty or v not in ("", 0))}
    cur = read_info(path)
    if only_missing:
        fields = {k: v for k, v in fields.items()
                  if not cur.get(k) or (k == "title" and cur.get("title_from_filename"))}
        if cur["has_cover"]:
            cover = None
        if cur["lyrics"]:
            lyrics = None
    if not fields and cover is None and lyrics is None:
        return False

    ext = path.suffix.lower()
    try:
        if ext == ".mp3":
            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                tags = ID3()
            simple = {"title": TIT2, "artist": TPE1, "album": TALB, "albumartist": TPE2, "genre": TCON}
            for k, frame in simple.items():
                if k in fields:
                    if fields[k] in ("", 0):
                        tags.delall(frame.__name__)
                    else:
                        tags.setall(frame.__name__, [frame(encoding=3, text=str(fields[k]))])
            if "year" in fields:
                tags.delall("TYER")
                if fields["year"] in ("", 0):
                    tags.delall("TDRC")
                else:
                    tags.setall("TDRC", [TDRC(encoding=3, text=str(fields["year"]))])
            if "track" in fields or "track_total" in fields:
                t, tt = fields.get("track", cur["track"]), fields.get("track_total", cur["track_total"])
                if not t and not tt:
                    tags.delall("TRCK")
                else:
                    tags.setall("TRCK", [TRCK(encoding=3, text=f"{t}/{tt}" if tt else str(t))])
            if "disc" in fields or "disc_total" in fields:
                d, dt = fields.get("disc", cur["disc"]), fields.get("disc_total", cur["disc_total"])
                if not d and not dt:
                    tags.delall("TPOS")
                else:
                    tags.setall("TPOS", [TPOS(encoding=3, text=f"{d}/{dt}" if dt else str(d))])
            if lyrics is not None:
                if lyrics:
                    tags.setall("USLT", [USLT(encoding=3, lang="eng", desc="", text=lyrics)])
                else:
                    tags.delall("USLT")
            if cover is not None:
                if cover:
                    tags.setall("APIC", [APIC(encoding=3, mime=_mime(cover), type=3, desc="Cover", data=cover)])
                else:
                    tags.delall("APIC")
            tags.save(path, v2_version=3)   # ID3v2.3: what iPods/iTunes read most reliably
        elif ext in (".m4a", ".m4p", ".mp4", ".aac", ".m4b"):
            f = MP4(path)
            if f.tags is None:
                f.add_tags()
            t = f.tags
            m = {"title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb", "albumartist": "aART",
                 "genre": "\xa9gen"}
            for k, atom in m.items():
                if k in fields:
                    if fields[k] in ("", 0):
                        t.pop(atom, None)
                    else:
                        t[atom] = [str(fields[k])]
            if "year" in fields:
                if fields["year"] in ("", 0):
                    t.pop("\xa9day", None)
                else:
                    t["\xa9day"] = [str(fields["year"])]
            if "track" in fields or "track_total" in fields:
                a, b = (int(fields.get("track", cur["track"]) or 0),
                        int(fields.get("track_total", cur["track_total"]) or 0))
                if a or b:
                    t["trkn"] = [(a, b)]
                else:
                    t.pop("trkn", None)
            if "disc" in fields or "disc_total" in fields:
                a, b = (int(fields.get("disc", cur["disc"]) or 0),
                        int(fields.get("disc_total", cur["disc_total"]) or 0))
                if a or b:
                    t["disk"] = [(a, b)]
                else:
                    t.pop("disk", None)
            if lyrics is not None:
                if lyrics:
                    t["\xa9lyr"] = [lyrics]
                else:
                    t.pop("\xa9lyr", None)
            if cover is not None:
                if cover:
                    fmt = MP4Cover.FORMAT_PNG if _mime(cover) == "image/png" else MP4Cover.FORMAT_JPEG
                    t["covr"] = [MP4Cover(cover, imageformat=fmt)]
                else:
                    t.pop("covr", None)
            f.save()
        else:
            f = mutagen.File(path)
            if f is None:
                return False
            if f.tags is None:
                f.add_tags()
            t = f.tags
            m = {"title": "title", "artist": "artist", "album": "album", "albumartist": "albumartist",
                 "genre": "genre", "year": "date", "track": "tracknumber", "track_total": "tracktotal",
                 "disc": "discnumber", "disc_total": "disctotal"}
            for k, key in m.items():
                if k in fields:
                    if fields[k] in ("", 0):
                        if key in t:
                            del t[key]
                    else:
                        t[key] = [str(fields[k])]
            if lyrics is not None:
                if lyrics:
                    t["lyrics"] = [lyrics]
                elif "lyrics" in t:
                    del t["lyrics"]
            if cover is not None:
                if isinstance(f, FLAC):
                    f.clear_pictures()
                elif "metadata_block_picture" in t:
                    del t["metadata_block_picture"]
                if cover:
                    pic = Picture()
                    pic.type, pic.mime, pic.data = 3, _mime(cover), cover
                    if isinstance(f, FLAC):
                        f.add_picture(pic)
                    else:
                        import base64
                        t["metadata_block_picture"] = [base64.b64encode(pic.write()).decode()]
            f.save()
        return True
    except Exception as e:
        log.warning("could not write tags to %s: %s", path, e)
        return False


# ---------------------------------------------------------------- online lookups
_client: httpx.Client | None = None


def _http() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(timeout=15, headers={"User-Agent": USER_AGENT}, follow_redirects=True)
    return _client


def lookup_lyrics(artist: str, title: str, album: str = "", duration_ms: int = 0) -> str:
    """Plain lyrics from LRCLIB (free, no key). Empty string if none."""
    if not artist or not title:
        return ""
    try:
        params = {"artist_name": artist, "track_name": title}
        if album:
            params["album_name"] = album
        if duration_ms:
            params["duration"] = round(duration_ms / 1000)
        r = _http().get("https://lrclib.net/api/get", params=params)
        if r.status_code != 200:
            r = _http().get("https://lrclib.net/api/search",
                            params={"artist_name": artist, "track_name": title})
            data = r.json() if r.status_code == 200 else []
            data = data[0] if data else {}
        else:
            data = r.json()
        if data.get("instrumental"):
            return ""
        return (data.get("plainLyrics") or strip_lrc(data.get("syncedLyrics") or "")).strip()
    except Exception as e:
        log.info("lyrics lookup failed for %s - %s: %s", artist, title, e)
        return ""


_itunes_lock = __import__("threading").Lock()
_itunes_last = [0.0]
ITUNES_GAP = 3.1          # the iTunes Search API allows roughly 20 requests a minute


def itunes_search(term: str, limit: int = 15) -> list[dict]:
    """iTunes Search API song results, politely rate-limited (retries once when throttled)."""
    import time
    for attempt in range(2):
        with _itunes_lock:
            wait = _itunes_last[0] + ITUNES_GAP - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                r = _http().get("https://itunes.apple.com/search",
                                params={"term": term, "media": "music", "entity": "song", "limit": limit})
            except Exception as e:
                log.info("iTunes lookup failed for %r: %s", term, e)
                return []
            finally:
                _itunes_last[0] = time.monotonic()
            if r.status_code in (403, 429) and attempt == 0:
                log.info("iTunes Search is throttling us; waiting a minute")
                _itunes_last[0] = time.monotonic() + 60
                continue
            try:
                return r.json().get("results", []) if r.status_code == 200 else []
            except ValueError:
                return []
    return []


def _deezer_detail(r: dict) -> dict:
    """Fill in year, track/disc numbers and album size for a Deezer hit (one extra request each)."""
    try:
        t = _http().get(f"https://api.deezer.com/track/{r['_id']}").json()
        r = dict(r, releaseDate=t.get("release_date") or "", trackNumber=t.get("track_position") or 0,
                 discNumber=t.get("disk_number") or 0)
        alb = t.get("album") or {}
        if alb.get("id"):
            a = _http().get(f"https://api.deezer.com/album/{alb['id']}").json()
            r["trackCount"] = a.get("nb_tracks") or 0
            g = (a.get("genres") or {}).get("data") or []
            if g:
                r["primaryGenreName"] = g[0].get("name", "")
            r["collectionArtistName"] = (a.get("artist") or {}).get("name", "")
            r["discCount"] = max([x.get("disk_number", 1) for x in (a.get("tracks") or {}).get("data", [])] or [0])
    except Exception as e:
        log.info("Deezer detail failed: %s", e)
    return r


def deezer_search(term: str, limit: int = 15) -> list[dict]:
    """Deezer's public search (no key), shaped like iTunes results so suggest() can treat them alike."""
    try:
        r = _http().get("https://api.deezer.com/search", params={"q": term, "limit": limit})
        data = r.json().get("data", []) if r.status_code == 200 else []
    except Exception as e:
        log.info("Deezer lookup failed for %r: %s", term, e)
        return []
    out = []
    for d in data:
        alb = d.get("album") or {}
        out.append({"artistName": (d.get("artist") or {}).get("name", ""), "trackName": d.get("title", ""),
                    "collectionName": alb.get("title", ""), "artworkUrl100": alb.get("cover_xl") or alb.get("cover_big"),
                    "_id": d.get("id"), "_detail": _deezer_detail})
    return out


_mb_last = [0.0]


def musicbrainz_search(term: str, limit: int = 10) -> list[dict]:
    """MusicBrainz recordings (1 request a second allowed), shaped like iTunes results. No cover art."""
    import time
    wait = _mb_last[0] + 1.1 - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    try:
        r = _http().get("https://musicbrainz.org/ws/2/recording",
                        params={"query": term, "fmt": "json", "limit": limit})
        data = r.json().get("recordings", []) if r.status_code == 200 else []
    except Exception as e:
        log.info("MusicBrainz lookup failed for %r: %s", term, e)
        return []
    finally:
        _mb_last[0] = time.monotonic()
    out = []
    for d in data:
        if d.get("score", 0) < 85:
            continue
        credit = "".join((c.get("name", "") + c.get("joinphrase", "")) for c in d.get("artist-credit", []))
        for rel in d.get("releases", [])[:1] or [{}]:
            out.append({"artistName": credit, "trackName": d.get("title", ""), "collectionName": rel.get("title", ""),
                        "releaseDate": rel.get("date", ""),
                        "trackNumber": 0})
    return out


def lookup_itunes(artist: str, title: str, album: str = "") -> dict:
    """Cover art (600x600) + year + album/genre/track numbers from the iTunes Search API."""
    if not artist or not title:
        return {}
    results = itunes_search(f"{artist} {title}")
    want = match_key(artist, title)
    best = None
    for res in results:
        if match_key(res.get("artistName", ""), res.get("trackName", "")) == want:
            if album and norm(res.get("collectionName", "")) == norm(album):
                best = res
                break
            best = best or res
    if not best:
        # Store titles often carry extras: "Amish Paradise (Parody of ...)", "Song - Remastered".
        # Compare without them, but don't take a remix/live/karaoke take of a plain title.
        def base(s: str) -> str:
            s = re.sub(r"\s*[\(\[].*?[\)\]]", "", s or "")
            return norm(re.split(r"\s+-\s+", s)[0])
        alt = re.compile(r"remix|live|karaoke|instrumental|version|acoustic|in the style of|demo|edit|mix\b", re.I)
        mine_alt = bool(alt.search(title))
        want_artist = norm(artist.split(",")[0])
        for res in results:
            rt = res.get("trackName", "")
            if norm((res.get("artistName", "") or "").split(",")[0]) != want_artist or base(rt) != base(title):
                continue
            if alt.search(rt) and not mine_alt:
                continue
            best = res
            break
    if not best:
        return {}
    out = {"year": _year(best.get("releaseDate")), "album": best.get("collectionName", ""),
           "genre": best.get("primaryGenreName", ""), "track": best.get("trackNumber") or 0,
           "track_total": best.get("trackCount") or 0, "disc": best.get("discNumber") or 0,
           "disc_total": best.get("discCount") or 0}
    art = best.get("artworkUrl100")
    if art:
        try:
            r = _http().get(art.replace("100x100bb", "600x600bb"))
            if r.status_code == 200 and r.content[:2] in (b"\xff\xd8", b"\x89P"):
                out["cover"] = r.content
        except Exception:
            pass
    return out


# ---------------------------------------------------------------- review suggestions
_ALT = re.compile(r"remix|\blive\b|karaoke|instrumental|version|acoustic|in the style of|\bdemo\b|\bedit\b|"
                  r"sped up|slowed|nightcore|cover|\bmix\b", re.I)


def _base_title(s: str) -> str:
    s = re.sub(r"\s*[\(\[].*?[\)\]]", "", s or "")
    return norm(re.split(r"\s+-\s+", s)[0])


def _primary(artist: str) -> str:
    a = re.sub(r"\s*-\s*topic$|vevo$|\s+official$", "", (artist or "").strip(), flags=re.I)
    a = re.split(r",|;|/|&|\bfeat\.?|\bft\.?|\bwith\b|\bx\b", a, flags=re.I)[0]
    return norm(a)


def _close(a: str, b: str, ratio: float = 0.75) -> bool:
    from difflib import SequenceMatcher
    if not a or not b:
        return False
    return a == b or (min(len(a), len(b)) >= 4 and (a in b or b in a)) or SequenceMatcher(None, a, b).ratio() >= ratio


def _artist_parts(artist: str) -> list[str]:
    a = re.sub(r"\s*-\s*topic$|vevo$", "", (artist or "").strip(), flags=re.I)
    return [norm(p) for p in re.split(r",|;|/|&|\bfeat\.?|\bft\.?|\bwith\b|\band\b|\bx\b", a, flags=re.I) if norm(p)]


def _artist_close(a: str, b: str) -> bool:
    """Same artist, allowing small spelling differences and co-credits
    ("Minecraft & Amos Roddy" counts as Amos Roddy)."""
    if _close(_primary(a), _primary(b)):
        return True
    return any(_close(x, y, 0.85) for x in _artist_parts(a) for y in _artist_parts(b))


def _title_close(a: str, b: str) -> bool:
    """Same song title, allowing extras in brackets and a small typo ("Precepice")."""
    from difflib import SequenceMatcher
    na, nb, ba, bb = norm(a), norm(b), _base_title(a), _base_title(b)
    if na == nb or (ba and ba == bb):
        return True
    return min(len(ba), len(bb)) >= 5 and SequenceMatcher(None, ba, bb).ratio() >= 0.85


def _album_base(s: str) -> str:
    s = re.sub(r"\s+-\s+(single|ep)$", "", (s or "").strip(), flags=re.I)
    s = re.sub(r"\s*[\(\[][^\)\]]*(deluxe|expanded|remaster|anniversary|bonus|special|edition|version)[^\)\]]*[\)\]]",
               "", s, flags=re.I)
    return norm(s)


def _album_same(a: str, b: str) -> bool:
    """Same release, ignoring edition / remaster / '- Single' and small wording differences."""
    from difflib import SequenceMatcher
    bare = lambda s: norm(re.sub(r"\s*[\(\[].*?[\)\]]|\s+-\s+.*$", "", s or ""))  # noqa: E731
    if len(bare(a)) >= 6 and bare(a) == bare(b):
        return True
    a, b = _album_base(a), _album_base(b)
    if not a or not b:
        return a == b
    return a == b or SequenceMatcher(None, a, b).ratio() >= 0.85 or (min(len(a), len(b)) >= 8 and (a in b or b in a))


def _album_exists(artist: str, album: str) -> bool:
    """Is `album` a real release by this artist in the store? (Then the file's album isn't
    wrong, the song is just on more than one release.)"""
    import time
    with _itunes_lock:
        wait = _itunes_last[0] + ITUNES_GAP - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            r = _http().get("https://itunes.apple.com/search",
                            params={"term": artist + " " + re.sub(r"[(\[].*?[)\]]", "", album).strip(),
                                    "media": "music", "entity": "album", "limit": 15})
            res = r.json().get("results", []) if r.status_code == 200 else []
        except Exception:
            return True          # can't tell: don't call it wrong
        finally:
            _itunes_last[0] = time.monotonic()
    return any(_album_same(x.get("collectionName", ""), album) and _artist_close(x.get("artistName", ""), artist)
               for x in res)


def suggest(path: str | Path, *, want_lyrics: bool = True, progress=None) -> dict:
    """Compare a song's tags with the iTunes Store listing (and LRCLIB for lyrics) and
    return proposed changes for the user to review:
      {"current": {...}, "changes": {field: new}, "cover": bytes|None, "lyrics": str|None,
       "match": "Artist - Title (Album)" or ""}
    Album / artist are proposed only when the store has this same song (title matches,
    artist is the same or nearly so), so a different song is never suggested."""
    path = Path(path)
    info = read_info(path)
    cur = {k: info[k] for k in ("title", "artist", "album", "albumartist", "genre", "year", "track",
                                 "track_total", "disc", "disc_total", "has_cover")}
    cur["has_lyrics"] = bool(info["lyrics"])
    out = {"current": cur, "changes": {}, "cover": None, "lyrics": None, "match": ""}
    if not info["title"] or info.get("title_from_filename") and not info["artist"]:
        return out
    mine_alt = bool(_ALT.search(info["title"]))
    best = None
    source = ""
    # iTunes first; niche songs it doesn't have are looked up on Deezer, then MusicBrainz
    for source, fetch in (("the iTunes Store", itunes_search), ("Deezer", deezer_search),
                          ("MusicBrainz", musicbrainz_search)):
        if not info["artist"]:
            break
        if progress:
            progress(f"searching {source}")
        cands = fetch(f"{info['artist']} {info['title']}")
        ok = [r for r in cands
              if _title_close(r.get("trackName", ""), info["title"])
              and _artist_close(r.get("artistName", ""), info["artist"])
              and (mine_alt or not _ALT.search(r.get("trackName", "")))]
        if ok:
            # the release the file already names wins; otherwise prefer albums over singles,
            # and non-compilations
            same = [r for r in ok if _album_same(r.get("collectionName", ""), info["album"])]

            def rank(r):
                c = r.get("collectionName", "")
                return (bool(re.search(r"-\s*(single|ep)$", c, re.I)),
                        (r.get("collectionArtistName") or "").lower() == "various artists")
            best = same[0] if same else sorted(ok, key=rank)[0]
            if best.get("_detail"):
                best = best["_detail"](best)
            break
    ch = out["changes"]
    out["source"] = source if best else ""
    if best:
        out["match"] =f"{best.get('artistName', '')} - {best.get('trackName', '')} ({best.get('collectionName', '')})"
        s_artist = best.get("artistName", "")
        s_album = best.get("collectionName", "")
        # a misspelled title ("Precepice" -> "Precipice"); store extras like "(Parody of ...)" don't count
        s_title = best.get("trackName", "")
        if _base_title(s_title) != _base_title(info["title"]) and norm(s_title) != norm(info["title"]):
            ch["title"] = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*$", "", s_title) if not re.search(
                r"[\(\[]", info["title"]) else s_title
        # artist: only a spelling fix of the main artist, never swapping in a co-credit
        if _primary(s_artist) != _primary(info["artist"]) and _close(_primary(s_artist), _primary(info["artist"])):
            ch["artist"] = s_artist
            if info["albumartist"] and _primary(info["albumartist"]) == _primary(info["artist"]):
                ch["albumartist"] = s_artist
        album_changed = False
        if s_album and not _album_same(s_album, info["album"]) and not (
                info["album"] and _album_exists(info["artist"], info["album"])):
            ch["album"] = s_album
            album_changed = True
            for k, v in (("track", best.get("trackNumber")), ("track_total", best.get("trackCount")),
                         ("disc", best.get("discNumber")), ("disc_total", best.get("discCount"))):
                if v and v != info[k]:
                    ch[k] = v
            if not info["albumartist"]:
                aa = best.get("collectionArtistName") or ch.get("artist") or info["artist"]
                if aa:
                    ch["albumartist"] = aa
        y = _year(best.get("releaseDate"))
        if y and (not info["year"] or (album_changed and y != info["year"])):
            ch["year"] = y
        if not info["genre"] and best.get("primaryGenreName"):
            ch["genre"] = best["primaryGenreName"]
        if (not info["has_cover"] or album_changed) and best.get("artworkUrl100"):
            try:
                r = _http().get(best["artworkUrl100"].replace("100x100bb", "600x600bb"))
                if r.status_code == 200 and r.content[:2] in (b"\xff\xd8", b"\x89P"):
                    out["cover"] = r.content
            except Exception:
                pass
    elif not info["has_cover"]:
        out["cover"] = _folder_cover(path)
    if want_lyrics and not info["lyrics"]:
        a = ch.get("artist", info["artist"])
        out["lyrics"] = _sidecar_lyrics(path) or None
        out["lyrics_source"] = "a .lrc/.txt file next to the song" if out["lyrics"] else ""
        if not out["lyrics"]:
            if progress:
                progress("looking for lyrics on LRCLIB")
            out["lyrics"] = lookup_lyrics(a, info["title"], ch.get("album", info["album"]),
                                          info["duration_ms"]) or None
            out["lyrics_source"] = "LRCLIB" if out["lyrics"] else ""
    return out


def _folder_cover(path: Path) -> bytes | None:
    for name in ("cover.jpg", "cover.png", "folder.jpg", "folder.png", "front.jpg", "album.jpg"):
        p = path.parent / name
        if p.exists():
            return p.read_bytes()
    return None


def _sidecar_lyrics(path: Path) -> str:
    for p in (path.with_suffix(".lrc"), path.with_suffix(".txt")):
        if p.exists():
            try:
                return strip_lrc(p.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                pass
    return ""


def enrich(path: str | Path, *, online: bool = True) -> dict:
    """Make sure the file carries full metadata: cover art, lyrics, year, album info.

    Sources in order: what's already embedded -> sidecar files (.lrc, cover.jpg) ->
    LRCLIB (lyrics) / iTunes Search API (cover, year, album, genre, track numbers).
    Returns the (updated) read_info().
    """
    path = Path(path)
    info = read_info(path)
    lyrics = None
    cover = None
    fields: dict = {}

    # Lyrics embedded by Downtify as synced LRC show timestamps on the iPod: clean them.
    if info["lyrics"] and re.search(r"\[\d{1,2}:\d{2}", info["lyrics"]):
        write_tags(path, lyrics=strip_lrc(info["lyrics"]), only_missing=False)
        info = read_info(path)

    if not info["lyrics"]:
        lyrics = _sidecar_lyrics(path) or None
    if not info["has_cover"]:
        cover = _folder_cover(path)

    if online:
        if not info["lyrics"] and not lyrics:
            lyrics = lookup_lyrics(info["artist"], info["title"], info["album"], info["duration_ms"]) or None
        need_it = (not info["has_cover"] and cover is None) or not info["year"] or not info["album"] \
            or not info["genre"]
        if need_it:
            it = lookup_itunes(info["artist"], info["title"], info["album"])
            if it:
                if cover is None and not info["has_cover"]:
                    cover = it.pop("cover", None)
                it.pop("cover", None)
                # only take album/track numbers from iTunes when we have no album at all
                if info["album"]:
                    for k in ("album", "track", "track_total", "disc", "disc_total"):
                        it.pop(k, None)
                fields.update(it)
    if not info["albumartist"] and info["artist"]:
        fields["albumartist"] = info["artist"].split(",")[0].strip()

    if fields or cover or lyrics:
        if write_tags(path, fields, cover=cover, lyrics=lyrics, only_missing=True):
            info = read_info(path)
    return info
