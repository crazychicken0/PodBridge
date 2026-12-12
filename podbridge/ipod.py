"""iPod database backends.

* Nano7Backend  — iPod nano 6G/7G: SQLite library in iPod_Control/iTunes/iTunes Library.itlp,
                  Locations.itdb signed with hashAB (via the `ipodsync` package, MIT).
* ClassicBackend — iPod nano 2G (and other classic-iTunesDB iPods) via `pygpod`.

Both expose: list_tracks(), add_track(src, info, cover, lyrics), commit(), close().
"""
from __future__ import annotations

import logging
import random
import shutil
import sqlite3
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config, fsx, metadata
from .devices import CLASSIC_DB, NANO7, IPodInfo

log = logging.getLogger("podbridge.ipod")

MAC_EPOCH = 978307200
_NO_WINDOW = 0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0


def _mac_now() -> int:
    return int(datetime.now(timezone.utc).timestamp()) - MAC_EPOCH


def backup_device_db(dev: IPodInfo) -> Path:
    """Copy the iPod's database files (not the music) to %LOCALAPPDATA%/PodBridge/backups."""
    dest = config.BACKUP_DIR / dev.serial / time.strftime("%Y%m%d-%H%M%S")
    dest.mkdir(parents=True, exist_ok=True)
    src_itunes = dev.control / "iTunes"
    shutil.copytree(src_itunes, dest / "iTunes", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("*.ithmb"))
    art = dev.control / "Artwork" / "ArtworkDB"
    if art.exists():
        (dest / "Artwork").mkdir(exist_ok=True)
        shutil.copy2(art, dest / "Artwork" / "ArtworkDB")
    keep = int(config.load().get("keep_backups", 5))
    olds = sorted(p for p in dest.parent.iterdir() if p.is_dir())
    for old in olds[:-keep] if keep > 0 else []:
        shutil.rmtree(old, ignore_errors=True)
    log.info("backed up %s database to %s", dev.name, dest)
    return dest


def transcode_to_mp3(src: Path, dst: Path, bitrate: str | None = None) -> None:
    bitrate = bitrate or config.load().get("mp3_bitrate", "320k")
    if fsx.transcode is not None:
        return fsx.transcode(src, dst, bitrate)
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-map", "0:a:0", "-vn",
           "-c:a", "libmp3lame", "-b:a", bitrate, "-ar", "44100", "-id3v2_version", "3", str(dst)]
    r = subprocess.run(cmd, capture_output=True, text=True, creationflags=_NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg failed for {src.name}: {r.stderr.strip()[:300]}")


def _ipod_ready_mp3(src: Path, info: dict, cover: bytes | None, lyrics: str, workdir: Path,
                    bitrate: str | None = None) -> Path:
    """An MP3 copy of src with full ID3v2.3 metadata (title/artist/album/year/art/lyrics)."""
    out = workdir / f"pb{random.randint(10**6, 10**7)}.mp3"
    if src.suffix.lower() == ".mp3":
        shutil.copy2(src, out)
    else:
        transcode_to_mp3(src, out, bitrate)
    fields = {k: info.get(k) for k in metadata.FIELDS}
    metadata.write_tags(out, fields, cover=cover, lyrics=lyrics or None, only_missing=False)
    return out


# ============================================================================ nano 6G/7G
class Nano7Backend:
    kind = NANO7

    def __init__(self, dev: IPodInfo):
        from ipodsync.library import ItlpLibrary

        if dev.guid is None:
            raise RuntimeError(
                "Couldn't read this iPod's FireWire GUID, which the nano 7G needs to sign its database. "
                "Set it under Settings → FireWire GUID override (16 hex digits; Device Manager → "
                "Disk drives → Apple iPod → Details → 'Device instance path', the part after the last '\\').")
        self.dev = dev
        self.itlp = dev.control / "iTunes" / "iTunes Library.itlp"
        self.music = dev.control / "Music"
        self.artwork = dev.control / "Artwork"
        self.lib = ItlpLibrary(self.itlp)
        self.dirty = False
        self._removed: set[int] = set()
        self._tmp = Path(tempfile.mkdtemp(prefix="podbridge-"))

    def _cols(self, db: str, table: str) -> set[str]:
        try:
            return {r[1] for r in self.lib.cx[db].execute(f'PRAGMA table_info("{table}")')}
        except sqlite3.Error:
            return set()

    def _abs(self, location: str | None) -> Path | None:
        if not location:
            return None
        loc = location.replace(":", "/").lstrip("/")
        if loc.lower().startswith("ipod_control/"):
            return self.dev.root / loc
        return self.music / loc

    def list_tracks(self) -> list[dict]:
        rows = self.lib.list_tracks()
        cols = self._cols("Library.itdb", "item")
        want = [c for c in ("album_artist", "disc_number", "has_lyrics", "media_kind", "is_song") if c in cols]
        extra = {}
        if want:
            for r in self.lib.cx["Library.itdb"].execute(f"SELECT pid,{','.join(want)} FROM item"):
                extra[r["pid"]] = dict(r)
        out = []
        for t in rows:
            e = extra.get(t["pid"], {})
            if e.get("is_song") == 0 and e.get("media_kind") not in (None, 1):
                continue  # podcasts / audiobooks / voice memos: not music
            out.append({
                "id": str(t["pid"]), "title": t["title"] or "", "artist": t["artist"] or "",
                "album": t["album"] or "", "albumartist": e.get("album_artist") or "",
                "genre": t["genre"] or "", "year": t["year"] or 0, "track": t["track_number"] or 0,
                "disc": e.get("disc_number") or 0, "duration_ms": t["duration_ms"],
                "path": self._abs(t["location"]), "has_lyrics": bool(e.get("has_lyrics")),
            })
        return out

    def _pick_target(self, ext: str = ".mp3") -> tuple[str, Path]:
        folders = [d for d in self.music.glob("F[0-9][0-9]") if d.is_dir()]
        if not folders:
            (self.music / "F00").mkdir(parents=True, exist_ok=True)
            folders = [self.music / "F00"]
        for _ in range(500):
            d = random.choice(folders)
            name = "".join(random.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ") for _ in range(4)) + ext
            if not (d / name).exists():
                return f"{d.name}/{name}", d / name
        raise RuntimeError("no free file name in iPod_Control/Music")

    # ------------------------------------------------------------------ audiobooks
    def list_audiobooks(self) -> list[dict]:
        db = self.lib.cx["Library.itdb"]
        db.row_factory = sqlite3.Row
        locs = {}
        try:
            for pid, loc in self.lib.cx["Locations.itdb"].execute("SELECT item_pid, location FROM location"):
                locs[pid] = loc
        except sqlite3.Error:
            pass
        return [{"id": str(r["pid"]), "title": r["title"] or "", "author": r["album_artist"] or r["artist"] or "",
                 "album": r["album"] or "", "year": r["year"] or 0, "path": self._abs(locs.get(r["pid"]))}
                for r in db.execute("SELECT pid, title, artist, album_artist, album, year FROM item WHERE media_kind=8")]

    def add_audiobook(self, src: Path, info: dict, cover: bytes | None) -> str:
        """An audiobook is an MP3 item with media_kind 8: it shows under Music → Audiobooks,
        is left out of shuffle, and the iPod remembers where you stopped."""
        info = dict(info, album=info.get("album") or info.get("title"),
                    albumartist=info.get("author") or info.get("artist"),
                    artist=info.get("author") or info.get("artist"), genre=info.get("genre") or "Audiobook")
        pid = self.add_track(src, info, cover, "", bitrate="96k")
        cols = self._cols("Library.itdb", "item")
        upd = {k: v for k, v in (("media_kind", 8), ("is_song", 0), ("is_audio_book", 1),
                                 ("remember_bookmark", 1), ("exclude_from_shuffle", 1)) if k in cols}
        db = self.lib.cx["Library.itdb"]
        db.execute(f"UPDATE item SET {','.join(f'{k}=?' for k in upd)} WHERE pid=?", [*upd.values(), int(pid)])
        db.commit()
        return pid

    def add_track(self, src: Path, info: dict, cover: bytes | None, lyrics: str, bitrate: str | None = None) -> str:
        from ipodsync.importer import attach_cover_for_track, read_mp3_meta
        from ipodsync.library import TrackMeta

        mp3 = _ipod_ready_mp3(src, info, cover, lyrics, self._tmp, bitrate)
        location, target = self._pick_target()
        try:
            shutil.copyfile(mp3, target)
            m = read_mp3_meta(target)
            size = target.stat().st_size
            tm = TrackMeta(
                location=location, title=info.get("title") or m["title"] or src.stem,
                artist=info.get("artist") or m["artist"], album=info.get("album") or m["album"],
                genre=info.get("genre") or m["genre"], total_time_ms=m["total_time_ms"],
                track_number=int(info.get("track") or m["track_number"] or 0),
                year=int(info.get("year") or m["year"] or 0), bit_rate=m["bit_rate"],
                sample_rate=m["sample_rate"], file_size=size)
            db = self.lib.cx["Library.itdb"]
            had_artist = db.execute("SELECT 1 FROM artist WHERE name=?", (tm.artist,)).fetchone() is not None
            had_album = db.execute("SELECT 1 FROM album WHERE name=?", (tm.album,)).fetchone() is not None
            pid = self.lib.add_track(tm, date=_mac_now())
            # ipodsync builds the new row from a copy of the first song's row, artwork link included: a song
            # without a cover of its own would show that song's album art. attach_cover_for_track sets the real one.
            self._clear_art(pid, None if had_album else self.lib.album_pid_of(pid))
            self._fix_links(pid, info.get("albumartist") or tm.artist, tm.artist, had_artist, had_album)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        finally:
            mp3.unlink(missing_ok=True)
        self.dirty = True

        # Fields ipodsync doesn't set: album artist, disc/track totals, lyrics flag.
        cols = self._cols("Library.itdb", "item")
        upd = {}
        aa = info.get("albumartist") or info.get("artist") or ""
        for col, val in (("album_artist", aa), ("sort_album_artist", aa),
                         ("disc_number", int(info.get("disc") or 0)),
                         ("disc_count", int(info.get("disc_total") or 0)),
                         ("track_count", int(info.get("track_total") or 0)),
                         ("has_lyrics", 1 if lyrics else 0)):
            if col in cols:
                upd[col] = val
        if upd:
            sets = ",".join(f'"{k}"=?' for k in upd)
            self.lib.cx["Library.itdb"].execute(f"UPDATE item SET {sets} WHERE pid=?", [*upd.values(), pid])
            self.lib.cx["Library.itdb"].commit()
        if lyrics:
            self._store_lyrics(pid, lyrics)

        # Album art: thumbnails into ArtworkDB/.ithmb, linked to the track + album.
        try:
            self.artwork.mkdir(exist_ok=True)
            attach_cover_for_track(self.lib, pid, target, self.artwork)
        except Exception as e:
            log.warning("artwork for %s failed: %s", tm.title, e)
        return str(pid)

    def _clear_art(self, item_pid: int, album_pid: int | None = None) -> None:
        db = self.lib.cx["Library.itdb"]
        db.execute("UPDATE item SET artwork_status=0, artwork_cache_id=0 WHERE pid=?", (item_pid,))
        if album_pid:
            db.execute("UPDATE album SET artwork_status=0, artwork_item_pid=NULL WHERE pid=?", (album_pid,))
        db.commit()

    def inherited_art(self, linked: dict[str, str]) -> list[int]:
        """Songs that show another song's album art because the cover was copied onto them by mistake
        (older PodBridge versions): they share an artwork id with other songs, and their own file has no
        cover. `linked` maps iPod song ids to their library files. Returns their pids."""
        from . import metadata

        db = self.lib.cx["Library.itdb"]
        shared = [r[0] for r in db.execute(
            "SELECT artwork_cache_id FROM item WHERE artwork_cache_id>0 GROUP BY artwork_cache_id HAVING COUNT(*)>1")]
        bad = []
        for art in shared:
            for (pid,) in db.execute("SELECT pid FROM item WHERE artwork_cache_id=?", (art,)).fetchall():
                path = linked.get(str(pid))
                if path and Path(path).exists() and not metadata.get_cover(Path(path)):
                    bad.append(pid)
        return bad

    def drop_art(self, pids: list[int]) -> None:
        db = self.lib.cx["Library.itdb"]
        for pid in pids:
            row = db.execute("SELECT album_pid FROM item WHERE pid=?", (pid,)).fetchone()
            self._clear_art(pid)
            if row and row[0]:      # the album's cover must not point at a song that has none
                db.execute("UPDATE album SET artwork_status=0, artwork_item_pid=NULL WHERE pid=? AND artwork_item_pid=?",
                           (row[0], pid))
        db.commit()
        self.dirty = True

    def _fix_links(self, pid: int, album_artist: str, track_artist: str, had_artist: bool, had_album: bool) -> None:
        """Match iTunes' layout, which ipodsync gets wrong: the `artist` table holds ALBUM
        artists (item.artist_pid / album.artist_pid point there), and a new album row must
        not keep the album artist of the row it was cloned from."""
        from ipodsync.library import _rand_pid, _row

        db = self.lib.cx["Library.itdb"]
        db.row_factory = sqlite3.Row
        item = _row(db, "SELECT artist_pid, album_pid FROM item WHERE pid=?", (pid,))
        if album_artist.strip():
            got = _row(db, "SELECT pid FROM artist WHERE name=?", (album_artist,))
            if got:
                artist_pid = got["pid"]
            else:
                tmpl = _row(db, "SELECT * FROM artist WHERE is_unknown=0 LIMIT 1")
                artist_pid = _rand_pid()
                tmpl.update(pid=artist_pid, name=album_artist, sort_name=album_artist, name_order=0,
                            artwork_status=0, artwork_album_pid=0, album_count=1)
                db.execute(f'INSERT INTO artist ({",".join(tmpl)}) VALUES ({",".join("?" * len(tmpl))})',
                           list(tmpl.values()))
        else:
            got = _row(db, "SELECT pid FROM artist WHERE is_unknown=1")
            artist_pid = got["pid"] if got else item["artist_pid"]
        db.execute("UPDATE item SET artist_pid=? WHERE pid=?", (artist_pid, pid))
        if not had_album:
            db.execute("UPDATE album SET artist_pid=? WHERE pid=?", (artist_pid, item["album_pid"]))
        # ipodsync created an artist row for the track artist; drop it if nothing uses it now
        if not had_artist and item["artist_pid"] != artist_pid:
            db.execute("DELETE FROM artist WHERE pid=? AND NOT EXISTS (SELECT 1 FROM item WHERE artist_pid=?) "
                       "AND NOT EXISTS (SELECT 1 FROM album WHERE artist_pid=?)",
                       (item["artist_pid"], item["artist_pid"], item["artist_pid"]))
        db.commit()
        self._reset_stats(pid)

    _FRESH_STATS = {"has_been_played": 0, "date_played": 0, "play_count_user": 0, "play_count_recent": 0,
                    "date_skipped": 0, "skip_count_user": 0, "skip_count_recent": 0, "bookmark_time_ms": 0.0,
                    "bookmark_time_ms_common": 0.0, "user_rating": 0, "user_rating_common": 0,
                    "play_count_user_original": 0, "skip_count_user_original": 0}

    def replace_track(self, ipod_id: str, src: Path, info: dict, cover: bytes | None, lyrics: str) -> str:
        """Re-create a song from its (edited) library file: the old item and its file go,
        a new one takes its place in the same playlists, with the play counts and rating."""
        old = int(ipod_id)
        in_lists = [(p["id"], p["items"]) for p in self.list_playlists() if str(old) in p["items"]]
        stats = None
        try:
            dyn = self.lib.cx["Dynamic.itdb"]
            dyn.row_factory = sqlite3.Row
            r = dyn.execute("SELECT * FROM item_stats WHERE item_pid=?", (old,)).fetchone()
            stats = dict(r) if r else None
        except sqlite3.Error:
            pass
        self.remove_item(str(old))
        new = self.add_track(src, info, cover, lyrics)
        if stats:
            cols = self._cols("Dynamic.itdb", "item_stats")
            keep = {k: stats[k] for k in self._FRESH_STATS if k in stats and k in cols}
            if keep:
                dyn = self.lib.cx["Dynamic.itdb"]
                dyn.execute(f"UPDATE item_stats SET {','.join(f'{k}=?' for k in keep)} WHERE item_pid=?",
                            [*keep.values(), int(new)])
                dyn.commit()
        for pl_id, items in in_lists:
            self.set_playlist_items(pl_id, [new if i == str(old) else i for i in items], touch=False)
        return new

    def _reset_stats(self, pid: int) -> None:
        """ipodsync clones item_stats from an existing track, play/skip counts and rating included."""
        cols = self._cols("Dynamic.itdb", "item_stats")
        upd = {k: v for k, v in self._FRESH_STATS.items() if k in cols}
        if upd:
            dyn = self.lib.cx["Dynamic.itdb"]
            dyn.execute(f"UPDATE item_stats SET {','.join(f'{k}=?' for k in upd)} WHERE item_pid=?",
                        [*upd.values(), pid])
            dyn.commit()

    # ------------------------------------------------------------------ videos
    def list_videos(self) -> list[dict]:
        from .video import MOVIE, MUSIC_VIDEO, TV_SHOW

        db = self.lib.cx["Library.itdb"]
        db.row_factory = sqlite3.Row
        locs = {}
        try:
            for pid, loc in self.lib.cx["Locations.itdb"].execute("SELECT item_pid, location FROM location"):
                locs[pid] = loc
        except sqlite3.Error:
            pass
        out = []
        for r in db.execute(
                "SELECT i.pid, i.title, i.media_kind, i.artist, i.year, i.track_number, i.description, "
                "g.genre, v.series_name, v.season_number, v.episode_id, v.network_name FROM item i "
                "LEFT JOIN video_info v ON v.item_pid=i.pid LEFT JOIN genre_map g ON g.id=i.genre_id "
                "WHERE i.media_kind IN (?,?,?)",
                (MOVIE, MUSIC_VIDEO, TV_SHOW)):
            tv = r["media_kind"] == TV_SHOW
            out.append({"id": str(r["pid"]), "title": r["title"] or "", "kind": r["media_kind"],
                        "show": (r["series_name"] or "") if tv else "",
                        "artist": r["artist"] or "", "year": r["year"] or 0,
                        "season": (r["season_number"] or 0) if tv else 0,
                        "episode": (r["track_number"] or 0) if tv else 0,
                        "episode_id": (r["episode_id"] or "") if tv else "",
                        "network": r["network_name"] or "", "description": r["description"] or "",
                        "genre": "" if (r["genre"] or "").startswith("Unknown") else (r["genre"] or ""),
                        "path": self._abs(locs.get(r["pid"]))})
        return out

    def _unknown(self, table: str, name: str) -> int:
        """pid of the 'Unknown ...' row iTunes links nameless items to (created if missing)."""
        from ipodsync.library import _rand_pid, _row

        db = self.lib.cx["Library.itdb"]
        key = "id" if table == "genre_map" else "pid"
        got = _row(db, f'SELECT {key} FROM "{table}" WHERE is_unknown=1')
        if got:
            return got[key]
        tmpl = _row(db, f'SELECT * FROM "{table}" LIMIT 1')
        if tmpl is None:
            return 0
        if table == "genre_map":
            new = db.execute("SELECT COALESCE(MAX(id),0)+1 FROM genre_map").fetchone()[0]
            tmpl.update(id=new, genre=name, is_unknown=1)
        elif table == "track_artist":
            new = db.execute("SELECT COALESCE(MAX(pid),0)+1 FROM track_artist").fetchone()[0]
            tmpl.update(pid=new, name=name, sort_name=name, is_unknown=1)
        else:
            new = _rand_pid()
            tmpl.update(pid=new, name=name, is_unknown=1)
            if "sort_name" in tmpl:
                tmpl["sort_name"] = name
        db.execute(f'INSERT INTO "{table}" ({",".join(tmpl)}) VALUES ({",".join("?" * len(tmpl))})',
                   list(tmpl.values()))
        return new

    def _named(self, table: str, name: str) -> int:
        """pid of the artist/album/track_artist row with this name (created if missing)."""
        from ipodsync.library import _rand_pid, _row

        db = self.lib.cx["Library.itdb"]
        got = _row(db, f'SELECT pid FROM "{table}" WHERE name=?', (name,))
        if got:
            return got["pid"]
        tmpl = _row(db, f'SELECT * FROM "{table}" WHERE is_unknown=0 LIMIT 1') or \
            _row(db, f'SELECT * FROM "{table}" LIMIT 1')
        if table == "track_artist":
            new = db.execute("SELECT COALESCE(MAX(pid),0)+1 FROM track_artist").fetchone()[0]
        else:
            new = _rand_pid()
        tmpl.update(pid=new, name=name, sort_name=name, is_unknown=0, name_order=0)
        for k, v in (("artwork_status", 0), ("artwork_album_pid", 0), ("artwork_item_pid", 0)):
            if k in tmpl:
                tmpl[k] = v
        db.execute(f'INSERT INTO "{table}" ({",".join(tmpl)}) VALUES ({",".join("?" * len(tmpl))})',
                   list(tmpl.values()))
        return new

    def add_video(self, src: Path, info: dict) -> str:
        """Add an iPod-ready .m4v (see video.py) as a movie, music video or TV episode,
        laid out exactly like iTunes does on the nano 7G."""
        from ipodsync.library import _rand_pid, _row

        from . import video

        kind = int(info["kind"])
        vi = video.describe(src)
        location, target = self._pick_target(video.VIDEO_EXT)
        shutil.copyfile(src, target)
        size = target.stat().st_size
        db = self.lib.cx["Library.itdb"]
        db.row_factory = sqlite3.Row
        now = _mac_now()
        pid = _rand_pid()
        try:
            tmpl = (_row(db, "SELECT * FROM item WHERE media_kind=? LIMIT 1", (kind,))
                    or _row(db, "SELECT * FROM item WHERE media_kind IN (2,32,64) LIMIT 1")
                    or _row(db, "SELECT * FROM item LIMIT 1"))
            if tmpl is None:
                raise RuntimeError("the iPod's library is empty; add one song first")
            title, show = info["title"], info.get("show") or ""
            artist = info.get("artist") or ""
            if kind == video.TV_SHOW:
                artist = artist or show
            album = show if kind == video.TV_SHOW else ""
            if kind == video.MOVIE:
                artist = ""          # iTunes leaves movies without artist/album
            genre_id = None
            if info.get("genre"):
                g = _row(db, "SELECT id FROM genre_map WHERE genre=?", (info["genre"],))
                genre_id = g["id"] if g else None
            if genre_id is None:
                genre_id = self._unknown("genre_map", "Unknown Genre")
            artist_pid = self._named("artist", artist) if artist else self._unknown("artist", "Unknown Artist")
            ta_pid = self._named("track_artist", artist) if artist else self._unknown("track_artist", "Unknown Artist")
            album_pid = self._named("album", album) if album else self._unknown("album", "Unknown Album")
            if album:
                db.execute("UPDATE album SET artist_pid=? WHERE pid=? AND NOT EXISTS "
                           "(SELECT 1 FROM item WHERE album_pid=?)", (artist_pid, album_pid, album_pid))
            comp_pid = self._unknown("composer", "Unknown Composer")
            phys = db.execute("SELECT COALESCE(MAX(physical_order),-1)+1 FROM item").fetchone()[0]
            desc = (info.get("description") or "")[:255] or None
            tmpl.update(
                pid=pid, media_kind=kind, is_song=0, is_audio_book=0, is_music_video=int(kind == video.MUSIC_VIDEO),
                is_movie=int(kind == video.MOVIE), is_tv_show=int(kind == video.TV_SHOW), is_home_video=0,
                is_podcast=0, is_itunes_u=0, is_rental=0, is_voice_memo=0, is_ringtone=0, is_tone=0, is_book=0,
                is_digital_booklet=0, is_compilation=0, is_user_disabled=0, chosen_by_auto_fill=0,
                date_modified=now, year=int(info.get("year") or 0), content_rating=0, content_rating_level=0,
                remember_bookmark=int(kind != video.MUSIC_VIDEO), exclude_from_shuffle=1, part_of_gapless_album=0,
                artwork_status=0, artwork_cache_id=0, start_time_ms=0, stop_time_ms=0,
                total_time_ms=vi.duration_ms, total_burn_time_ms=None,
                track_number=int(info.get("episode") or 0) if kind == video.TV_SHOW else 0,
                track_count=0, disc_number=0, disc_count=0, bpm=0, relative_volume=0, eq_preset=None,
                genius_id=0, genre_id=genre_id, album_pid=album_pid, artist_pid=artist_pid, composer_pid=comp_pid,
                title=title, artist=artist or None, album=album or None, album_artist=(artist or None)
                if kind != video.MOVIE else None, composer=None, sort_title=title, sort_artist=artist or None,
                sort_album=album or None, sort_album_artist=None, sort_composer=None, comment=None,
                grouping=None, description=desc, description_long=None, collection_description=None,
                copyright=None, track_artist_pid=ta_pid, physical_order=phys, has_lyrics=0, date_released=0,
                album_by_artist_order=None, series_name_order=100)
            cols = self._cols("Library.itdb", "item")
            row = {k: v for k, v in tmpl.items() if k in cols}
            db.execute(f'INSERT INTO item ({",".join(row)}) VALUES ({",".join("?" * len(row))})', list(row.values()))

            # video_info / video_characteristics / avformat_info, as iTunes writes them
            vrow = _row(db, "SELECT * FROM video_info LIMIT 1") or {c: 0 for c in self._cols("Library.itdb", "video_info")}
            vrow.update(item_pid=pid, has_alternate_audio=0, has_subtitles=0, characteristics_valid=1,
                        has_closed_captions=0, is_self_contained=1, is_compressed=0, is_anamorphic=0,
                        is_hd=0, season_number=int(info.get("season") or 0), audio_language=0,
                        audio_track_index=0, audio_track_id=1, subtitle_language=0, subtitle_track_index=0,
                        subtitle_track_id=0, series_name=show if kind == video.TV_SHOW else title,
                        sort_series_name=None,
                        episode_id=(info.get("episode_id") or None) if kind == video.TV_SHOW else None,
                        episode_sort_id=int(info.get("episode") or 0) if kind == video.TV_SHOW else 0,
                        network_name=(info.get("network") or None), extended_content_rating=None, movie_info=None)
            self._insert(db, "video_info", vrow)
            self._insert(db, "video_characteristics", {
                "item_pid": pid, "sub_id": 0, "track_id": 2, "height": vi.height, "width": vi.width, "depth": 0,
                "codec": 0x61766331, "frame_rate": vi.fps, "percentage_encrypted": 0.0,
                "bit_rate": vi.video_kbps, "peak_bit_rate": vi.video_kbps, "buffer_size": 0,
                "profile": 66, "level": 30, "complexity_level": 1})
            self._insert(db, "avformat_info", {
                "item_pid": pid, "sub_id": 0, "audio_format": 502, "bit_rate": vi.audio_kbps or 128,
                "channels": 0, "sample_rate": 0.0, "duration": 0, "gapless_heuristic_info": 0,
                "gapless_encoding_delay": 0, "gapless_encoding_drain": 0, "gapless_last_frame_resynch": 0,
                "analysis_inhibit_flags": 0, "audio_fingerprint": 0, "volume_normalization_energy": 0})
            master = _row(db, "SELECT primary_container_pid AS p FROM db_info")["p"]
            iphys = db.execute("SELECT COALESCE(MAX(physical_order),-1)+1 FROM item_to_container "
                               "WHERE container_pid=?", (master,)).fetchone()[0]
            self._insert(db, "item_to_container", {"item_pid": pid, "container_pid": master, "physical_order": iphys})
            db.execute("UPDATE track_size_calc SET size=COALESCE(size,0)+? WHERE kind=?",
                       (size, "music_video" if kind == video.MUSIC_VIDEO else "video"))
            kid = _row(db, "SELECT id FROM location_kind_map WHERE kind=?", ("MPEG-4 video file",))
            if kid is None:
                new = db.execute("SELECT COALESCE(MAX(id),0)+1 FROM location_kind_map").fetchone()[0]
                db.execute("INSERT INTO location_kind_map (id, kind) VALUES (?,?)", (new, "MPEG-4 video file"))
                kid = {"id": new}

            loc = self.lib.cx["Locations.itdb"]
            loc.row_factory = sqlite3.Row
            lrow = _row(loc, "SELECT * FROM location LIMIT 1") or {}
            lrow.update(item_pid=pid, sub_id=0, base_location_id=lrow.get("base_location_id", 1),
                        location=location, extension=0x4D345620, kind_id=kid["id"],    # 'M4V '
                        date_created=now, file_size=size)
            self._insert(loc, "location", lrow)

            dyn = self.lib.cx["Dynamic.itdb"]
            dyn.row_factory = sqlite3.Row
            srow = _row(dyn, "SELECT * FROM item_stats LIMIT 1")
            if srow is not None:
                srow.update(item_pid=pid, **{k: v for k, v in self._FRESH_STATS.items() if k in srow})
                for k, v in (("audio_track_id", 1), ("subtitle_track_id", 0), ("audio_language", 0),
                             ("subtitle_language", 0), ("genius_id", 0), ("rental_expired", 0)):
                    if k in srow:
                        srow[k] = v
                self._insert(dyn, "item_stats", srow)
            for c in self.lib.cx.values():
                c.commit()
        except Exception:
            for c in self.lib.cx.values():
                c.rollback()
            target.unlink(missing_ok=True)
            raise
        self.dirty = True

        cover = video.get_cover(src)
        if cover:
            try:
                from ipodsync.artwork_writer import U64, attach_cover

                self.artwork.mkdir(exist_ok=True)
                image_id = attach_cover(self.artwork, pid % U64, cover)
                if image_id is not None:
                    self.lib.set_track_artwork(pid, image_id)
                    if album:
                        self.lib.set_album_artwork(album_pid, pid)
            except Exception as e:
                log.warning("artwork for %s failed: %s", title, e)
        log.info("added %s '%s' (%.0f MB)", video.KIND_NAMES.get(kind, "video").lower(), title, size / 2**20)
        return str(pid)

    @staticmethod
    def _insert(db, table: str, row: dict) -> None:
        cols = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
        row = {k: v for k, v in row.items() if k in cols}
        db.execute(f'INSERT INTO "{table}" ({",".join(row)}) VALUES ({",".join("?" * len(row))})',
                   list(row.values()))

    def _store_lyrics(self, pid: int, lyrics: str) -> None:
        """Mirror what iTunes writes on a real nano 7G: the lyrics text lives in the file's
        USLT tag; Extras.itdb `lyrics` gets a row with lyrics=NULL and a 32-bit checksum
        (iTunes' change marker; its exact algorithm is unknown, any non-zero value works)."""
        cols = self._cols("Extras.itdb", "lyrics")
        if not {"item_pid", "checksum", "lyrics"} <= cols:
            return
        import zlib
        ck = zlib.crc32(lyrics.encode("utf-8")) or 1
        ck = ck - (1 << 32) if ck >= 1 << 31 else ck
        try:
            self.lib.cx["Extras.itdb"].execute(
                "INSERT OR REPLACE INTO lyrics (item_pid, checksum, lyrics) VALUES (?, ?, NULL)", (pid, ck))
            self.lib.cx["Extras.itdb"].commit()
        except sqlite3.Error as e:
            log.debug("lyrics row insert failed: %s", e)

    # ------------------------------------------------------------------ removal
    def remove_item(self, ipod_id: str) -> str:
        """Delete a song / video / audiobook from the iPod: its file, its rows in every
        SQLite table and (at commit) its iTunesCDB records. Returns its title."""
        pid = int(ipod_id)
        db = self.lib.cx["Library.itdb"]
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT title, media_kind, album_pid FROM item WHERE pid=?", (pid,)).fetchone()
        if row is None:
            return ""
        kind = row["media_kind"]
        size = 0
        r = self.lib.cx["Locations.itdb"].execute("SELECT file_size FROM location WHERE item_pid=?", (pid,)).fetchone()
        if r:
            size = r[0] or 0
        for table in ("video_info", "video_characteristics"):
            try:
                db.execute(f"DELETE FROM {table} WHERE item_pid=?", (pid,))
            except sqlite3.Error:
                pass
        if kind in (2, 32, 64):   # ipodsync only subtracts from the 'audio' total
            try:
                db.execute("UPDATE track_size_calc SET size=MAX(0,COALESCE(size,0)-?) WHERE kind=?",
                           (size, "music_video" if kind == 32 else "video"))
                db.execute("UPDATE track_size_calc SET size=COALESCE(size,0)+? WHERE kind='audio'", (size,))
            except sqlite3.Error:
                pass
        try:
            self.lib.cx["Extras.itdb"].execute("DELETE FROM lyrics WHERE item_pid=?", (pid,))
        except sqlite3.Error:
            pass
        # an album whose cover came from this item: point it at another of its items
        try:
            db.execute("UPDATE album SET artwork_item_pid=(SELECT pid FROM item WHERE album_pid=? AND pid<>? LIMIT 1) "
                       "WHERE artwork_item_pid=?", (row["album_pid"], pid, pid))
        except sqlite3.Error:
            pass
        self.lib.remove_track(pid, music_dir=self.music)
        self._removed.add(pid)
        self.dirty = True
        return row["title"] or ""

    # ------------------------------------------------------------------ playlists
    def _user_playlist_where(self) -> str:
        cols = self._cols("Library.itdb", "container")
        w = ["distinguished_kind=0", "is_hidden=0", "pid<>(SELECT primary_container_pid FROM db_info)"]
        for c in ("smart_is_folder", "smart_is_dynamic", "smart_is_genius"):
            if c in cols:
                w.append(f"COALESCE({c},0)=0")
        if "smart_criteria" in cols:
            w.append("smart_criteria IS NULL")
        return " AND ".join(w)

    def _device_playlists(self) -> dict[int, tuple[Path, dict]]:
        """Playlists edited on the iPod itself. The nano keeps those as iTunes/Playlist_<pid>.plist
        (name + song ids) next to the database, until a computer syncs them in."""
        import plistlib
        out = {}
        for f in (self.dev.control / "iTunes").glob("Playlist_*.plist"):
            try:
                d = plistlib.loads(f.read_bytes())
                out[int(d["playlistPersistentID"])] = (f, d)
            except Exception:
                log.warning("couldn't read %s", f.name)
        return out

    def _drop_device_playlist(self, pl_id) -> None:
        """A change made from the computer replaces the iPod's own edit of that playlist."""
        try:
            f = self._device_playlists().get(int(pl_id))
            if f:
                f[0].unlink(missing_ok=True)
        except (OSError, ValueError):
            pass

    def list_playlists(self) -> list[dict]:
        """Ordinary user playlists (not the master, smart, Genius or built-in lists)."""
        db = self.lib.cx["Library.itdb"]
        edited = self._device_playlists()
        have = {r[0] for r in db.execute("SELECT pid FROM item")}
        out = []
        for c in db.execute(f"SELECT pid, name FROM container WHERE {self._user_playlist_where()}").fetchall():
            items = [str(r[0]) for r in db.execute(
                "SELECT item_pid FROM item_to_container WHERE container_pid=? ORDER BY physical_order",
                (c[0],))]
            name = c[1] or ""
            if c[0] in edited:                       # what the iPod itself shows is what you edited there
                d = edited[c[0]][1]
                items = [str(i) for i in d.get("trackPersistentIDs", []) if i in have]
                name = d.get("name") or name
            out.append({"id": str(c[0]), "name": name, "items": items})
        return out

    def create_playlist(self, name: str, item_ids: list[str]) -> str:
        db = self.lib.cx["Library.itdb"]
        dyn = self.lib.cx["Dynamic.itdb"]
        now = _mac_now()
        pid = random.randint(-(2**63), 2**63 - 1)
        while db.execute("SELECT 1 FROM container WHERE pid=?", (pid,)).fetchone():
            pid = random.randint(-(2**63), 2**63 - 1)
        row = {"pid": pid, "distinguished_kind": 0, "date_created": now, "date_modified": now,
               "name": name, "name_order": 0, "parent_pid": 0, "media_kinds": 1,
               "workout_template_id": 0, "is_hidden": 0, "smart_is_folder": 0, "smart_is_dynamic": 0,
               "smart_is_filtered": 0, "smart_is_genius": 0, "smart_enabled_only": 0,
               "smart_is_limited": 0, "smart_limit_kind": 0, "smart_limit_order": 0,
               "smart_evaluation_order": 0, "smart_limit_value": 0, "smart_reverse_limit_order": 0}
        self._insert(db, "container", row)
        # playback settings: copy an existing ordinary playlist's (what iTunes wrote)
        ui = None
        try:
            dyn.row_factory = sqlite3.Row
            for c in self.list_playlists():
                r = dyn.execute("SELECT * FROM container_ui WHERE container_pid=?", (int(c["id"]),)).fetchone()
                if r:
                    ui = dict(r)
                    break
        except sqlite3.Error:
            pass
        ui = ui or {"play_order": 1, "is_reversed": 0, "album_field_order": 1, "repeat_mode": 0,
                    "shuffle_items": 0, "has_been_shuffled": 0}
        ui["container_pid"] = pid
        if self._cols("Dynamic.itdb", "container_ui"):
            self._insert(dyn, "container_ui", ui)
        self.set_playlist_items(str(pid), item_ids, touch=False)
        self.dirty = True
        log.info("iPod: created playlist '%s' (%d items)", name, len(item_ids))
        return str(pid)

    def set_playlist_items(self, pl_id: str, item_ids: list[str], *, touch: bool = True) -> None:
        db = self.lib.cx["Library.itdb"]
        have = {r[0] for r in db.execute("SELECT pid FROM item")}
        ids = [int(i) for i in item_ids if int(i) in have]
        self._drop_device_playlist(pl_id)
        db.execute("DELETE FROM item_to_container WHERE container_pid=?", (int(pl_id),))
        db.executemany("INSERT INTO item_to_container (item_pid, container_pid, physical_order) VALUES (?,?,?)",
                       [(iid, int(pl_id), n) for n, iid in enumerate(ids)])
        if touch:
            db.execute("UPDATE container SET date_modified=? WHERE pid=?", (_mac_now(), int(pl_id)))
        self.dirty = True

    def rename_playlist(self, pl_id: str, name: str) -> None:
        self._drop_device_playlist(pl_id)
        self.lib.cx["Library.itdb"].execute("UPDATE container SET name=?, date_modified=? WHERE pid=?",
                                            (name, _mac_now(), int(pl_id)))
        self.dirty = True

    def delete_playlist(self, pl_id: str) -> None:
        self._drop_device_playlist(pl_id)
        self.lib.delete_playlist(int(pl_id))
        self.dirty = True

    def commit(self) -> None:
        if self.dirty:
            self.fix_orders()
            self.lib.resign(self.dev.guid)   # regenerate Locations.itdb.cbk (hashAB)
            self.dirty = False
        self.sync_cdb()

    def fix_orders(self) -> dict:
        """Recompute the *_order columns the firmware builds its menus from."""
        from .itlp_order import renumber
        return renumber(self.lib.cx["Library.itdb"])

    def orders_broken(self) -> bool:
        """True if any sort order is out of range / missing (e.g. tracks added by an older
        PodBridge or by ipodsync): those tracks load but never show in the menus."""
        db = self.lib.cx["Library.itdb"]
        bad = db.execute(
            "SELECT COUNT(*) FROM item WHERE title_order IS NULL OR title_order >= 4294967295 "
            "OR artist_order >= 4294967295 OR album_order >= 4294967295 OR album_artist_order >= 4294967295 "
            "OR album_by_artist_order IS NOT NULL").fetchone()[0]
        bad += db.execute("SELECT COUNT(*) FROM artist WHERE name_order > 4294967295").fetchone()[0]
        bad += db.execute("SELECT COUNT(*) FROM album WHERE name_order > 4294967295").fetchone()[0]
        bad += db.execute("SELECT COUNT(*) FROM track_artist WHERE name_order > 4294967295").fetchone()[0]
        return bad > 0

    def repair(self) -> bool:
        """Fix tracks a previous version left invisible. Returns True if anything changed."""
        if not self.orders_broken():
            return False
        db = self.lib.cx["Library.itdb"]
        db.row_factory = sqlite3.Row
        # albums whose album-artist came from a cloned template row: point them at their items' artist
        for a in db.execute("SELECT pid, artist_pid FROM album WHERE name_order > 4294967295").fetchall():
            arts = {r[0] for r in db.execute("SELECT artist_pid FROM item WHERE album_pid=?", (a["pid"],))}
            if len(arts) == 1:
                db.execute("UPDATE album SET artist_pid=? WHERE pid=?", (arts.pop(), a["pid"]))
        db.commit()
        self.fix_orders()
        self.lib.resign(self.dev.guid)
        return True

    def sync_cdb(self) -> list[str]:
        """The nano 7G's menus come from iTunesCDB, not the SQLite files: mirror any
        SQLite tracks into it (also repairs tracks added before this existed)."""
        from .itunescdb import reconcile

        for c in self.lib.cx.values():
            c.commit()
        if self._removed:
            from .itunescdb import remove_tracks
            gone = remove_tracks(self.itlp, self.dev.control / "iTunes" / "iTunesCDB", self.dev.guid, self._removed)
            if gone:
                log.info("iTunesCDB: removed %d item(s): %s", len(gone), ", ".join(gone[:5]))
            self._removed.clear()
        added = reconcile(self.itlp, self.dev.control / "iTunes" / "iTunesCDB", self.music, self.dev.guid)
        if added:
            log.info("iTunesCDB: added %d track(s): %s", len(added), ", ".join(added[:5]))
        from .itunescdb import sync_playlists
        changed = sync_playlists(self.itlp, self.dev.control / "iTunes" / "iTunesCDB", self.dev.guid)
        if changed:
            log.info("iTunesCDB: updated playlists: %s", ", ".join(changed))
        return added

    def close(self) -> None:
        try:
            self.lib.close()
        finally:
            shutil.rmtree(self._tmp, ignore_errors=True)


# ============================================================================ classic iTunesDB (nano 2G)
class ClassicBackend:
    kind = CLASSIC_DB

    def __init__(self, dev: IPodInfo):
        import pygpod

        self.dev = dev
        self.db = pygpod.Database(str(dev.root))
        self.dirty = False
        self._tmp = Path(tempfile.mkdtemp(prefix="podbridge-"))
        self._by_id = {}

    def _abs(self, ipod_path: str) -> Path | None:
        if not ipod_path:
            return None
        return self.dev.root / ipod_path.replace(":", "/").lstrip("/")

    def list_tracks(self) -> list[dict]:
        out = []
        for t in self.db.tracks:
            try:
                if t.media_type not in (0, 1):   # 1 = audio, 0 = audio/video; skip podcasts etc.
                    continue
            except Exception:
                pass
            tid = str(t.dbid or t.track_id)
            self._by_id[tid] = t
            out.append({
                "id": tid, "title": t.title or "", "artist": t.artist or "", "album": t.album or "",
                "albumartist": t.albumartist or "", "genre": t.genre or "", "year": t.year or 0,
                "track": t.track_number or 0, "disc": t.cd_number or 0, "duration_ms": t.duration_ms or 0,
                "path": self._abs(t.ipod_path), "has_lyrics": bool(getattr(t, "lyrics_flag", False)),
            })
        return out

    def add_track(self, src: Path, info: dict, cover: bytes | None, lyrics: str) -> str:
        # Work on a tagged copy so the file on the iPod carries lyrics + art too.
        work = self._tmp / f"pb{random.randint(10**6, 10**7)}{src.suffix.lower()}"
        shutil.copy2(src, work)
        metadata.write_tags(work, {k: info.get(k) for k in metadata.FIELDS}, cover=cover,
                            lyrics=lyrics or None, only_missing=False)
        kw = {"title": info.get("title"), "artist": info.get("artist"), "album": info.get("album"),
              "albumartist": info.get("albumartist") or info.get("artist"), "genre": info.get("genre"),
              "year": int(info.get("year") or 0), "track_number": int(info.get("track") or 0),
              "total_tracks": int(info.get("track_total") or 0), "cd_number": int(info.get("disc") or 0),
              "total_cds": int(info.get("disc_total") or 0)}
        kw = {k: v for k, v in kw.items() if v not in (None, "")}
        if cover:
            kw["cover_art"] = cover
        try:
            t = self.db.add_track(str(work), copy=True, convert=True, **kw)
        finally:
            work.unlink(missing_ok=True)
        if lyrics:
            try:
                t._set_field_and_header_u8("lyrics_flag", 0xB0, 1)
            except Exception:
                pass
        self.dirty = True
        self._tracks_by_id()[str(t.dbid or t.track_id)] = t
        return str(t.dbid or t.track_id)

    def replace_track(self, ipod_id: str, src: Path, info: dict, cover: bytes | None, lyrics: str) -> str:
        in_lists = [(p["id"], p["items"]) for p in self.list_playlists() if str(ipod_id) in p["items"]]
        self.remove_item(ipod_id)
        new = self.add_track(src, info, cover, lyrics)
        for pl_id, items in in_lists:
            self.set_playlist_items(pl_id, [new if i == str(ipod_id) else i for i in items])
        return new

    def remove_item(self, ipod_id: str) -> str:
        t = self._tracks_by_id().pop(str(ipod_id), None)
        if t is None:
            return ""
        title = t.title or ""
        self.db.remove_track(t, delete_file=True)   # file goes at the next save()
        self.dirty = True
        return title

    # ------------------------------------------------------------------ playlists
    def _tracks_by_id(self) -> dict:
        if not self._by_id:
            self.list_tracks()
        return self._by_id

    def _pl(self, pl_id: str):
        return next((p for p in self.db.playlists if str(p.playlist_id) == str(pl_id)), None)

    def list_playlists(self) -> list[dict]:
        by_tid = {t.track_id: tid for tid, t in self._tracks_by_id().items()}
        out = []
        for p in self.db.playlists:
            if p.is_master or p.is_smart or p.is_podcast:
                continue
            out.append({"id": str(p.playlist_id), "name": p.name,
                        "items": [by_tid[t] for t in p.track_ids if t in by_tid]})
        return out

    def create_playlist(self, name: str, item_ids: list[str]) -> str:
        p = self.db.create_playlist(name)
        self.set_playlist_items(str(p.playlist_id), item_ids)
        self.dirty = True
        return str(p.playlist_id)

    def set_playlist_items(self, pl_id: str, item_ids: list[str]) -> None:
        p = self._pl(pl_id)
        if p is None:
            return
        by_id = self._tracks_by_id()
        want = [by_id[i] for i in item_ids if i in by_id]
        for t in list(p.tracks):
            self.db.remove_track_from_playlist(p, t)
        for t in want:
            self.db.add_track_to_playlist(p, t)
        self.dirty = True

    def rename_playlist(self, pl_id: str, name: str) -> None:
        p = self._pl(pl_id)
        if p is not None:
            p.name = name
            self.dirty = True

    def delete_playlist(self, pl_id: str) -> None:
        p = self._pl(pl_id)
        if p is not None:
            self.db.delete_playlist(p)
            self.dirty = True

    def commit(self) -> None:
        if self.dirty:
            self.db.save()
            self.dirty = False

    def close(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)


def open_backend(dev: IPodInfo):
    return Nano7Backend(dev) if dev.kind == NANO7 else ClassicBackend(dev)
