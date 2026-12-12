"""Persistent state: the library index and library<->iPod track links."""
from __future__ import annotations

import json
import sqlite3
import threading
import time

import os
from . import config
from .config import STATE_DB

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    path TEXT PRIMARY KEY,
    mtime REAL, size INTEGER,
    key TEXT,
    title TEXT, artist TEXT, album TEXT, albumartist TEXT, genre TEXT,
    year INTEGER, track INTEGER, disc INTEGER, duration_ms INTEGER,
    has_cover INTEGER, has_lyrics INTEGER, ext TEXT,
    enriched INTEGER DEFAULT 0,
    added REAL
);
CREATE INDEX IF NOT EXISTS tracks_key ON tracks(key);

-- One row per (device, iPod track) that is known to correspond to a library file.
-- A link whose library file was deleted means "user removed it locally": we do NOT
-- pull it back from the iPod.
CREATE TABLE IF NOT EXISTS links (
    device TEXT, ipod_id TEXT, path TEXT, key TEXT, linked REAL,
    PRIMARY KEY (device, ipod_id)
);
CREATE INDEX IF NOT EXISTS links_path ON links(device, path);

-- Converted, iPod-ready videos under <library>/Videos.
CREATE TABLE IF NOT EXISTS videos (
    path TEXT PRIMARY KEY,
    mtime REAL, size INTEGER,
    key TEXT, kind INTEGER,
    title TEXT, artist TEXT, show TEXT, season INTEGER, episode INTEGER, year INTEGER,
    duration_ms INTEGER, has_cover INTEGER, source TEXT, added REAL
);

-- Uploaded audiobooks under <library>/Audiobooks.
CREATE TABLE IF NOT EXISTS audiobooks (
    path TEXT PRIMARY KEY,
    mtime REAL, size INTEGER, key TEXT,
    title TEXT, author TEXT, narrator TEXT, year INTEGER,
    duration_ms INTEGER, has_cover INTEGER, added REAL
);

-- Playlists. Items are library file paths (songs or videos), in order.
CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, created REAL, modified REAL
);
CREATE TABLE IF NOT EXISTS playlist_items (
    playlist_id INTEGER, position INTEGER, path TEXT
);
CREATE INDEX IF NOT EXISTS playlist_items_pl ON playlist_items(playlist_id, position);
-- Library playlist <-> iPod playlist, with what both sides looked like after the last
-- sync (JSON lists), so a change on either side can be told apart and carried over.
CREATE TABLE IF NOT EXISTS playlist_links (
    device TEXT, playlist_id INTEGER, ipod_pl TEXT,
    lib_name TEXT, lib_items TEXT, ipod_name TEXT, ipod_items TEXT,
    PRIMARY KEY (device, playlist_id)
);

-- Songs whose metadata the user has reviewed (or that needed nothing), so the next
-- check skips them unless the file changes.
CREATE TABLE IF NOT EXISTS meta_reviews (
    path TEXT PRIMARY KEY, mtime REAL, size INTEGER, decision TEXT, at REAL
);

-- Library videos that were re-encoded: the old copy on each iPod is replaced at the next sync.
-- Files PodBridge copied into the Jellyfin music folder (see jfmirror.py).
CREATE TABLE IF NOT EXISTS jf_mirror (src TEXT PRIMARY KEY, dest TEXT, size INTEGER, mtime REAL);
CREATE TABLE IF NOT EXISTS reconverted (path TEXT PRIMARY KEY, at REAL);

-- Loudest audio peak (dB, decoded) of each library video, to find ones that clip on the iPod.
CREATE TABLE IF NOT EXISTS video_audit (path TEXT PRIMARY KEY, mtime REAL, size INTEGER, peak REAL);

-- Same idea for the title cleanup: songs whose title and artist were looked at.
CREATE TABLE IF NOT EXISTS title_reviews (
    path TEXT PRIMARY KEY, mtime REAL, size INTEGER, decision TEXT, at REAL
);

-- Library files the user removed from an iPod: deleted there at the next sync and
-- never sent to that iPod again (until they're put back).
CREATE TABLE IF NOT EXISTS ipod_exclusions (
    device TEXT, path TEXT, at REAL, PRIMARY KEY (device, path)
);

-- NanoApps apps copied to an iPod: what was copied where, so updates and removals
-- touch exactly those folders.
CREATE TABLE IF NOT EXISTS app_installs (
    device TEXT, app_id TEXT, version TEXT, added REAL, dests TEXT, at REAL,
    PRIMARY KEY (device, app_id)
);

CREATE TABLE IF NOT EXISTS devices (
    device TEXT PRIMARY KEY, name TEXT, model TEXT, last_seen REAL, last_sync REAL
);

-- Libraries: each iPod uses one. Library 1 is the original (its folder is the library_dir setting,
-- dir stays NULL); others have a folder of their own.
CREATE TABLE IF NOT EXISTS libraries (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, dir TEXT
);
"""


class State:
    def __init__(self, path=STATE_DB):
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)
        try:   # sig: what the library file looked like when its copy on the iPod was made
            self.db.execute("ALTER TABLE links ADD COLUMN sig TEXT")
        except sqlite3.OperationalError:
            pass
        for stmt in ("ALTER TABLE devices ADD COLUMN library_id INTEGER",
                     "ALTER TABLE playlists ADD COLUMN library_id INTEGER"):
            try:
                self.db.execute(stmt)
            except sqlite3.OperationalError:
                pass
        if not self.db.execute("SELECT 1 FROM libraries").fetchone():
            self.db.execute("INSERT INTO libraries (id, name, dir) VALUES (1, ?, NULL)", ("My library",))
        # iPods that were synced before there were several libraries belong to the original one
        self.db.execute("UPDATE devices SET library_id=1 WHERE library_id IS NULL AND device IN (SELECT device FROM links)")
        self.db.commit()
        config._lookup = self._library_folder

    # -------- generic
    def q(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self.db.execute(sql, args)]

    def x(self, sql, args=()):
        with self._lock:
            self.db.execute(sql, args)
            self.db.commit()

    # -------- libraries
    def _library_folder(self, lib_id: int):
        """Folder of a library; None for the original one (it lives in the library_dir setting)."""
        r = self.db.execute("SELECT dir FROM libraries WHERE id=?", (lib_id,)).fetchone()
        return r["dir"] if r and r["dir"] else None

    def _scoped(self, rows: list[dict]) -> list[dict]:
        """Only the rows inside the current library's folder (see config.use_library)."""
        root = str(config.library_dir()).rstrip("\\/").lower() + os.sep
        return [r for r in rows if r["path"].lower().startswith(root)]

    def libraries(self) -> list[dict]:
        rows = self.q("SELECT id, name, dir FROM libraries ORDER BY id")
        for r in rows:
            r["dir"] = str(config.library_dir_of(r["id"]))
        return rows

    def add_library(self, name: str, folder: str) -> int:
        with self._lock:
            cur = self.db.execute("INSERT INTO libraries (name, dir) VALUES (?,?)", (name, folder))
            self.db.commit()
            return cur.lastrowid

    def rename_library(self, lib_id: int, name: str):
        self.x("UPDATE libraries SET name=? WHERE id=?", (name, lib_id))

    def delete_library(self, lib_id: int) -> None:
        """Forget a library: its playlists and index rows go, iPods that used it are asked again.
        The music files in its folder are not touched."""
        folder = str(config.library_dir_of(lib_id)).rstrip("\\/").lower() + os.sep
        with self._lock:
            self.db.execute("DELETE FROM playlist_items WHERE playlist_id IN "
                            "(SELECT id FROM playlists WHERE library_id=?)", (lib_id,))
            self.db.execute("DELETE FROM playlists WHERE library_id=?", (lib_id,))
            for tbl in ("tracks", "videos", "audiobooks"):
                self.db.execute(f"DELETE FROM {tbl} WHERE lower(path) LIKE ? ESCAPE '!'",
                                (folder.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%",))
            devs = [r["device"] for r in self.db.execute("SELECT device FROM devices WHERE library_id=?", (lib_id,))]
            for d in devs:       # their copies were made from this library: start fresh when they pick another
                for tbl in ("links", "playlist_links", "ipod_exclusions"):
                    self.db.execute(f"DELETE FROM {tbl} WHERE device=?", (d,))
            self.db.execute("UPDATE devices SET library_id=NULL WHERE library_id=?", (lib_id,))
            self.db.execute("DELETE FROM libraries WHERE id=?", (lib_id,))
            self.db.commit()

    def device_library(self, device: str) -> int | None:
        """The library an iPod uses; None until the user has chosen one."""
        r = self.q("SELECT library_id FROM devices WHERE device=?", (device,))
        return r[0]["library_id"] if r else None

    def set_device_library(self, device: str, lib_id: int):
        self.x("UPDATE devices SET library_id=? WHERE device=?", (lib_id, device))

    # -------- library index
    def upsert_track(self, path: str, mtime: float, size: int, info: dict, key: str, enriched: bool):
        with self._lock:
            self.db.execute(
                """INSERT INTO tracks (path,mtime,size,key,title,artist,album,albumartist,genre,year,track,disc,
                       duration_ms,has_cover,has_lyrics,ext,enriched,added)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime,size=excluded.size,key=excluded.key,
                       title=excluded.title,artist=excluded.artist,album=excluded.album,
                       albumartist=excluded.albumartist,genre=excluded.genre,year=excluded.year,
                       track=excluded.track,disc=excluded.disc,duration_ms=excluded.duration_ms,
                       has_cover=excluded.has_cover,has_lyrics=excluded.has_lyrics,ext=excluded.ext,
                       enriched=MAX(tracks.enriched, excluded.enriched)""",
                (path, mtime, size, key, info["title"], info["artist"], info["album"], info["albumartist"],
                 info["genre"], info["year"], info["track"], info["disc"], info["duration_ms"],
                 int(info["has_cover"]), int(bool(info["lyrics"])), info["ext"], int(enriched), time.time()))
            self.db.commit()

    def all_tracks(self) -> list[dict]:
        return self._scoped(self.q("SELECT * FROM tracks ORDER BY artist COLLATE NOCASE, album COLLATE NOCASE, disc, track"))

    def remove_tracks(self, paths):
        with self._lock:
            self.db.executemany("DELETE FROM tracks WHERE path=?", [(p,) for p in paths])
            self.db.commit()

    # -------- videos
    def upsert_video(self, path: str, mtime: float, size: int, info: dict, key: str):
        with self._lock:
            self.db.execute(
                """INSERT OR REPLACE INTO videos (path,mtime,size,key,kind,title,artist,show,season,episode,year,
                       duration_ms,has_cover,source,added)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,COALESCE((SELECT added FROM videos WHERE path=?),?))""",
                (path, mtime, size, key, info["kind"], info["title"], info["artist"], info["show"], info["season"],
                 info["episode"], info["year"], info["duration_ms"], int(info["has_cover"]), info["source"],
                 path, time.time()))
            self.db.commit()

    def all_videos(self) -> list[dict]:
        return self._scoped(self.q("SELECT * FROM videos ORDER BY kind, show COLLATE NOCASE, season, episode, title COLLATE NOCASE"))

    def remove_videos(self, paths):
        with self._lock:
            self.db.executemany("DELETE FROM videos WHERE path=?", [(p,) for p in paths])
            self.db.commit()

    # -------- audiobooks
    def upsert_audiobook(self, path: str, mtime: float, size: int, info: dict, key: str):
        with self._lock:
            self.db.execute(
                """INSERT OR REPLACE INTO audiobooks (path,mtime,size,key,title,author,narrator,year,duration_ms,
                       has_cover,added)
                   VALUES (?,?,?,?,?,?,?,?,?,?,COALESCE((SELECT added FROM audiobooks WHERE path=?),?))""",
                (path, mtime, size, key, info["title"], info["author"], info.get("narrator") or "",
                 int(info.get("year") or 0), int(info.get("duration_ms") or 0), int(bool(info.get("has_cover"))),
                 path, time.time()))
            self.db.commit()

    def all_audiobooks(self) -> list[dict]:
        return self._scoped(self.q("SELECT * FROM audiobooks ORDER BY author COLLATE NOCASE, title COLLATE NOCASE"))

    def remove_audiobooks(self, paths):
        with self._lock:
            self.db.executemany("DELETE FROM audiobooks WHERE path=?", [(p,) for p in paths])
            self.db.commit()

    def video_sources(self) -> set[str]:
        return {r["source"] for r in self.q("SELECT source FROM videos WHERE source<>''")}

    # -------- links
    def links(self, device: str) -> list[dict]:
        return self.q("SELECT * FROM links WHERE device=?", (device,))

    def link(self, device: str, ipod_id: str, path: str, key: str, sig: str = ""):
        self.x("INSERT OR REPLACE INTO links (device, ipod_id, path, key, linked, sig) VALUES (?,?,?,?,?,?)",
               (device, str(ipod_id), path, key, time.time(), sig))

    def set_link_sig(self, device: str, ipod_id: str, sig: str):
        self.x("UPDATE links SET sig=? WHERE device=? AND ipod_id=?", (sig, device, str(ipod_id)))

    def replace_ipod_item(self, device: str, old: str, new: str):
        """An iPod item was re-created under a new id: keep the playlist snapshots in step so
        the swap doesn't look like a playlist edit made on the iPod."""
        old, new = str(old), str(new)
        with self._lock:
            rows = self.db.execute("SELECT playlist_id, ipod_items FROM playlist_links WHERE device=?",
                                   (device,)).fetchall()
            for r in rows:
                items = json.loads(r["ipod_items"] or "[]")
                if old in [str(i) for i in items]:
                    items = [new if str(i) == old else i for i in items]
                    self.db.execute("UPDATE playlist_links SET ipod_items=? WHERE device=? AND playlist_id=?",
                                    (json.dumps(items), device, r["playlist_id"]))
            self.db.commit()

    def unlink_ipod_ids(self, device: str, ids):
        with self._lock:
            self.db.executemany("DELETE FROM links WHERE device=? AND ipod_id=?", [(device, str(i)) for i in ids])
            self.db.commit()

    # -------- NanoApps installs
    def app_installs(self, device: str | None = None) -> list[dict]:
        rows = self.q("SELECT * FROM app_installs" + (" WHERE device=?" if device else ""),
                      (device,) if device else ())
        for r in rows:
            r["dests"] = json.loads(r["dests"] or "[]")
        return rows

    def set_app_install(self, device: str, app_id: str, version: str, added: float, dests: list[str]):
        self.x("INSERT OR REPLACE INTO app_installs VALUES (?,?,?,?,?,?)",
               (device, app_id, version, added, json.dumps(dests), time.time()))

    def drop_app_install(self, device: str, app_id: str):
        self.x("DELETE FROM app_installs WHERE device=? AND app_id=?", (device, app_id))

    # -------- removed from an iPod
    def exclusions(self, device: str | None = None) -> list[dict]:
        if device is None:
            return self.q("SELECT * FROM ipod_exclusions")
        return self.q("SELECT * FROM ipod_exclusions WHERE device=?", (device,))

    def exclude(self, device: str, paths):
        with self._lock:
            self.db.executemany("INSERT OR REPLACE INTO ipod_exclusions VALUES (?,?,?)",
                                [(device, p, time.time()) for p in paths])
            self.db.commit()

    def include(self, device: str, paths):
        with self._lock:
            self.db.executemany("DELETE FROM ipod_exclusions WHERE device=? AND lower(path)=lower(?)",
                                [(device, p) for p in paths])
            self.db.commit()

    def include_all(self, paths):
        """Put back on every iPod (e.g. you installed an app again)."""
        with self._lock:
            self.db.executemany("DELETE FROM ipod_exclusions WHERE lower(path)=lower(?)", [(p,) for p in paths])
            self.db.commit()

    def forget_ipod_items(self, device: str, ids):
        """Drop removed iPod items from the playlist snapshots, so their disappearance
        doesn't look like a playlist edit made on the iPod."""
        ids = {str(i) for i in ids}
        with self._lock:
            rows = self.db.execute("SELECT playlist_id, ipod_items FROM playlist_links WHERE device=?",
                                   (device,)).fetchall()
            for r in rows:
                items = json.loads(r["ipod_items"] or "[]")
                left = [i for i in items if str(i) not in ids]
                if len(left) != len(items):
                    self.db.execute("UPDATE playlist_links SET ipod_items=? WHERE device=? AND playlist_id=?",
                                    (json.dumps(left), device, r["playlist_id"]))
            self.db.commit()

    # -------- playlists
    def playlists(self) -> list[dict]:
        pls = self.q("SELECT * FROM playlists WHERE COALESCE(library_id,1)=? ORDER BY name COLLATE NOCASE",
                     (config.current_library_id(),))
        items: dict[int, list[str]] = {}
        for r in self.q("SELECT playlist_id, path FROM playlist_items ORDER BY playlist_id, position"):
            items.setdefault(r["playlist_id"], []).append(r["path"])
        for p in pls:
            p["items"] = items.get(p["id"], [])
        return pls

    def playlist(self, pid: int) -> dict | None:
        r = self.q("SELECT * FROM playlists WHERE id=?", (pid,))
        if not r:
            return None
        r[0]["items"] = [x["path"] for x in self.q(
            "SELECT path FROM playlist_items WHERE playlist_id=? ORDER BY position", (pid,))]
        return r[0]

    def create_playlist(self, name: str, items: list[str] = ()) -> int:
        now = time.time()
        with self._lock:
            cur = self.db.execute("INSERT INTO playlists (name, created, modified, library_id) VALUES (?,?,?,?)",
                                  (name, now, now, config.current_library_id()))
            pid = cur.lastrowid
            self.db.executemany("INSERT INTO playlist_items VALUES (?,?,?)",
                                [(pid, i, p) for i, p in enumerate(items)])
            self.db.commit()
        return pid

    def update_playlist(self, pid: int, *, name: str | None = None, items: list[str] | None = None):
        with self._lock:
            if name is not None:
                self.db.execute("UPDATE playlists SET name=? WHERE id=?", (name, pid))
            if items is not None:
                self.db.execute("DELETE FROM playlist_items WHERE playlist_id=?", (pid,))
                self.db.executemany("INSERT INTO playlist_items VALUES (?,?,?)",
                                    [(pid, i, p) for i, p in enumerate(items)])
            self.db.execute("UPDATE playlists SET modified=? WHERE id=?", (time.time(), pid))
            self.db.commit()

    def drop_from_playlists(self, paths):
        """Take songs out of every playlist (their files are gone)."""
        with self._lock:
            self.db.executemany("DELETE FROM playlist_items WHERE lower(path)=lower(?)", [(p,) for p in paths])
            for r in self.db.execute("SELECT DISTINCT playlist_id FROM playlist_items").fetchall():
                rows = self.db.execute("SELECT rowid FROM playlist_items WHERE playlist_id=? ORDER BY position",
                                       (r[0],)).fetchall()
                for i, row in enumerate(rows):
                    self.db.execute("UPDATE playlist_items SET position=? WHERE rowid=?", (i, row[0]))
            self.db.execute("UPDATE playlists SET modified=?", (time.time(),))
            self.db.commit()

    def delete_playlist(self, pid: int):
        with self._lock:
            self.db.execute("DELETE FROM playlists WHERE id=?", (pid,))
            self.db.execute("DELETE FROM playlist_items WHERE playlist_id=?", (pid,))
            self.db.commit()

    def playlist_links(self, device: str) -> list[dict]:
        import json
        out = self.q("SELECT * FROM playlist_links WHERE device=?", (device,))
        for r in out:
            r["lib_items"] = json.loads(r["lib_items"] or "[]")
            r["ipod_items"] = json.loads(r["ipod_items"] or "[]")
        return out

    def set_playlist_link(self, device: str, playlist_id: int, ipod_pl: str, lib_name: str,
                          lib_items: list[str], ipod_name: str, ipod_items: list[str]):
        import json
        self.x("INSERT OR REPLACE INTO playlist_links VALUES (?,?,?,?,?,?,?)",
               (device, playlist_id, str(ipod_pl), lib_name, json.dumps(lib_items), ipod_name,
                json.dumps(ipod_items)))

    def drop_playlist_link(self, device: str, playlist_id: int):
        self.x("DELETE FROM playlist_links WHERE device=? AND playlist_id=?", (device, playlist_id))

    # -------- metadata reviews
    def mark_reviewed(self, path: str, decision: str):
        import os
        try:
            st = os.stat(path)
        except OSError:
            return
        self.x("INSERT OR REPLACE INTO meta_reviews VALUES (?,?,?,?,?)",
               (path, st.st_mtime, st.st_size, decision, time.time()))

    def audited(self) -> dict[str, tuple]:
        return {r["path"]: (r["mtime"], r["size"], r["peak"]) for r in self.q("SELECT * FROM video_audit")}

    def set_audit(self, path: str, mtime: float, size: int, peak: float):
        self.x("INSERT OR REPLACE INTO video_audit VALUES (?,?,?,?)", (path, mtime, size, peak))

    def mark_reconverted(self, path: str):
        self.x("INSERT OR REPLACE INTO reconverted VALUES (?,?)", (path, time.time()))

    def reconverted_paths(self) -> set[str]:
        return {r["path"].lower() for r in self.q("SELECT path FROM reconverted")}

    def clear_reconverted(self, path: str):
        self.x("DELETE FROM reconverted WHERE lower(path)=lower(?)", (path,))

    def mark_title_reviewed(self, path: str, decision: str):
        import os
        try:
            st = os.stat(path)
        except OSError:
            return
        self.x("INSERT OR REPLACE INTO title_reviews VALUES (?,?,?,?,?)",
               (path, st.st_mtime, st.st_size, decision, time.time()))

    def untitled_checked_tracks(self) -> list[dict]:
        """Library songs whose title hasn't been looked at, or that changed on disk since."""
        return self._scoped(self.q("""SELECT t.* FROM tracks t LEFT JOIN title_reviews r ON r.path = t.path
                         WHERE r.path IS NULL OR ABS(r.mtime - t.mtime) > 0.001 OR r.size <> t.size
                         ORDER BY t.artist COLLATE NOCASE, t.album COLLATE NOCASE, t.disc, t.track"""))

    def unreviewed_tracks(self) -> list[dict]:
        """Library songs never checked, or changed on disk since they were."""
        return self._scoped(self.q("""SELECT t.* FROM tracks t LEFT JOIN meta_reviews r ON r.path = t.path
                         WHERE r.path IS NULL OR ABS(r.mtime - t.mtime) > 0.001 OR r.size <> t.size
                         ORDER BY t.artist COLLATE NOCASE, t.album COLLATE NOCASE, t.disc, t.track"""))

    # -------- devices
    def touch_device(self, device: str, name: str, model: str, synced: bool = False):
        now = time.time()
        with self._lock:
            self.db.execute(
                """INSERT INTO devices (device, name, model, last_seen, last_sync) VALUES (?,?,?,?,?)
                   ON CONFLICT(device) DO UPDATE SET
                   name=excluded.name, model=excluded.model, last_seen=excluded.last_seen,
                   last_sync=COALESCE(excluded.last_sync, devices.last_sync)""",
                (device, name, model, now, now if synced else None))
            self.db.commit()
