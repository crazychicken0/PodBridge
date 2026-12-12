"""Two-way sync between the local library and an iPod.

Rules (per device):
  * pull: every iPod track not linked to a library file and not matching one by
          artist+title is copied into <library>/From iPod/Artist/Album/, with full tags.
  * push: every library track not linked/matched to an iPod track is added to the iPod.
  * links remember pairs, so a song you delete locally is NOT pulled back again,
    and nothing is ever deleted from the iPod or the library by a sync.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path

from . import companion, config, fsx, metadata
from .devices import CLASSIC_DB, NANO7, SHUFFLE, IPodInfo
from .ipod import backup_device_db, open_backend
from . import shuffle
from .library import Library
from .state import State

log = logging.getLogger("podbridge.sync")

_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _pkey(p) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _safe(s: str, fallback: str) -> str:
    s = _BAD.sub("_", (s or "").strip()).rstrip(". ")
    return (s or fallback)[:80]


SUPPORTED = (NANO7, CLASSIC_DB, SHUFFLE)      # what can be synced; other kinds are only recognised


class SyncEngine:
    def __init__(self, state: State, library: Library, resolve=None):
        self.state = state
        self.library = library
        self.resolve = resolve          # library id -> Library: each iPod syncs with its own library
        self.lock = threading.Lock()
        self._excl: set[str] = set()
        self.progress = {"running": False, "device": None, "phase": "", "done": 0, "total": 0,
                         "current": "", "last_result": None, "error": None}

    def _p(self, **kw):
        self.progress.update(kw)

    @staticmethod
    def _sig(path) -> str:
        try:
            return metadata.content_sig(path)
        except Exception:
            return ""

    @staticmethod
    def _text_differs(t: dict, it: dict) -> bool:
        """Do the library song's tags differ from what the iPod shows for its copy?"""
        def s(v):
            return str(v or "").strip()

        def n(v):
            try:
                return int(v or 0)
            except (TypeError, ValueError):
                return 0
        if any(s(t.get(k)) != s(it.get(k)) for k in ("title", "artist", "album", "genre") if k in it):
            return True
        if "albumartist" in it and (s(t.get("albumartist")) or s(t.get("artist"))) != (
                s(it.get("albumartist")) or s(it.get("artist"))):
            return True
        return any(n(t.get(k)) != n(it.get(k)) for k in ("year", "track", "disc") if k in it)

    def _plan_updates(self, dev: IPodInfo, ipod_tracks: list[dict], lib_tracks: list[dict]):
        """Linked songs whose library file was edited (tags, lyrics or cover) after their copy
        on the iPod was made. Returns [(library track, link, new signature)]."""
        ipod_by_id = {t["id"]: t for t in ipod_tracks}
        lib_by_path = {_pkey(t["path"]): t for t in lib_tracks}
        reviewed = {_pkey(r["path"]): r for r in self.state.q("SELECT path, decision, at FROM meta_reviews")}
        out = []
        for l in self.state.links(dev.serial):
            t, it = lib_by_path.get(_pkey(l["path"])), ipod_by_id.get(l["ipod_id"])
            if t is None or it is None or _pkey(t["path"]) in self._excl:
                continue
            old = l.get("sig") or ""
            try:
                st = Path(t["path"]).stat()
            except OSError:
                continue
            if old.startswith(f"{st.st_mtime_ns}:{st.st_size}|"):
                continue                                  # not touched since the iPod copy was made
            cur = self._sig(t["path"])
            if not cur:
                continue
            if old:
                changed = old.split("|", 1)[1] != cur.split("|", 1)[1]
            else:       # linked before edits were tracked: go by the tags and the review log
                r = reviewed.get(_pkey(t["path"]))
                changed = self._text_differs(t, it) or bool(
                    r and r["decision"] in ("change", "manual") and (r["at"] or 0) > (l["linked"] or 0))
            if changed:
                out.append((t, l, cur))
            else:
                self.state.set_link_sig(dev.serial, l["ipod_id"], cur)
        return out

    # ------------------------------------------------------------------ plan
    def _plan(self, dev: IPodInfo, ipod_tracks: list[dict], lib_tracks: list[dict], cfg: dict):
        links = self.state.links(dev.serial)
        linked_ipod = {l["ipod_id"]: l for l in links}
        # Windows paths are case-insensitive: "Synthet\x.mp3" and "synthet\x.mp3" are one file.
        linked_paths = {_pkey(l["path"]) for l in links}
        ipod_by_key: dict[str, list[dict]] = {}
        for t in ipod_tracks:
            ipod_by_key.setdefault(metadata.match_key(t["artist"], t["title"]), []).append(t)
        lib_by_key: dict[str, list[dict]] = {}
        for t in lib_tracks:
            lib_by_key.setdefault(t["key"], []).append(t)

        new_links = []
        to_push = []
        if cfg["push_to_ipod"]:
            for t in lib_tracks:
                if _pkey(t["path"]) in linked_paths:
                    continue
                match = next((it for it in ipod_by_key.get(t["key"], []) if it["id"] not in linked_ipod), None)
                if match:
                    new_links.append((match["id"], t["path"], t["key"]))
                    linked_ipod[match["id"]] = {"path": t["path"]}
                    linked_paths.add(_pkey(t["path"]))
                elif _pkey(t["path"]) not in self._excl:
                    to_push.append(t)

        to_pull = []
        for t in ipod_tracks:
            if t["id"] in linked_ipod:
                continue
            key = metadata.match_key(t["artist"], t["title"])
            match = next((lt for lt in lib_by_key.get(key, []) if _pkey(lt["path"]) not in linked_paths), None)
            if match:
                new_links.append((t["id"], match["path"], key))
                linked_ipod[t["id"]] = {"path": match["path"]}
                linked_paths.add(_pkey(match["path"]))
            elif cfg["pull_from_ipod"]:
                to_pull.append(t)
        return new_links, to_push, to_pull

    def _plan_videos(self, dev: IPodInfo, ipod_videos: list[dict], *, push: bool, pull: bool):
        """Match library and iPod videos (by kind+show+title, then remembered).
        Returns (new links, library videos to push, iPod-only videos to copy into the library)."""
        links = self.state.links(dev.serial)
        linked_ipod = {l["ipod_id"] for l in links}
        linked_paths = {_pkey(l["path"]) for l in links}
        by_key: dict[str, list[dict]] = {}
        for v in ipod_videos:
            by_key.setdefault(Library.video_key(v), []).append(v)
        new_links, to_push = [], []
        for v in self.library.videos():
            if _pkey(v["path"]) in linked_paths:
                continue
            match = next((iv for iv in by_key.get(v["key"], []) if iv["id"] not in linked_ipod), None)
            if match:
                new_links.append((match["id"], v["path"], v["key"]))
                linked_ipod.add(match["id"])
                linked_paths.add(_pkey(v["path"]))
            elif push and _pkey(v["path"]) not in self._excl:
                to_push.append(v)
        to_pull = [v for v in ipod_videos if v["id"] not in linked_ipod] if pull else []
        return new_links, to_push, to_pull

    # ------------------------------------------------------------------ run
    def sync(self, dev: IPodInfo) -> dict:
        """Sync one iPod with the library it uses."""
        if self.lock.locked():
            return {"error": "a sync is already running"}
        if dev.kind not in SUPPORTED:
            return {"error": f"{dev.model} isn't supported yet", "device": dev.name, "errors": []}
        lib_id = self.state.device_library(dev.serial) or 1
        if self.resolve:
            self.library = self.resolve(lib_id)
        with config.use_library(lib_id):
            return self._sync(dev)

    def _sync(self, dev: IPodInfo) -> dict:
        if not self.lock.acquire(blocking=False):
            return {"error": "a sync is already running"}
        cfg = config.load()
        result = {"device": dev.name, "pushed": 0, "pulled": 0, "linked": 0, "errors": []}
        backend = None
        if dev.kind == SHUFFLE:           # no database to merge: a one-way mirror (see shuffle.py)
            try:
                self._p(running=True, device=dev.name, phase="Starting", done=0, total=0, current="", error=None)
                result = shuffle.sync(self, dev)
                return result
            except Exception as e:
                log.exception("shuffle sync failed")
                result["errors"].append(str(e))
                self._p(error=str(e))
                return result
            finally:
                self._p(running=False, phase="Done", current="", last_result=result)
                self.lock.release()
        try:
            self._p(running=True, device=dev.name, phase="Scanning library", done=0, total=0, current="",
                    error=None)
            self.library.scan()
            lib_tracks = self.library.tracks()

            self._p(phase="Reading iPod")
            backend = open_backend(dev)
            ipod_tracks = backend.list_tracks()
            ipod_videos = backend.list_videos() if hasattr(backend, "list_videos") else []
            log.info("%s: %d tracks on iPod, %d in library", dev.name, len(ipod_tracks), len(lib_tracks))

            ipod_books = backend.list_audiobooks() if hasattr(backend, "list_audiobooks") else []
            # Forget links to iPod tracks that no longer exist (e.g. iPod was restored).
            ids = {t["id"] for t in ipod_tracks} | {v["id"] for v in ipod_videos} | {b["id"] for b in ipod_books}
            stale = [l["ipod_id"] for l in self.state.links(dev.serial) if l["ipod_id"] not in ids]
            if stale:
                self.state.unlink_ipod_ids(dev.serial, stale)

            # ---- songs that got another song's album art by mistake (older versions): take it off
            if hasattr(backend, "inherited_art"):
                try:
                    wrong = backend.inherited_art({l["ipod_id"]: l["path"] for l in self.state.links(dev.serial)})
                    if wrong:
                        self._p(phase="Backing up iPod database")
                        backup_device_db(dev)
                        backend.drop_art(wrong)
                        self._p(phase="Writing iPod database")
                        backend.commit()
                        log.info("%s: removed wrongly copied album art from %d song(s)", dev.name, len(wrong))
                except Exception as e:
                    log.exception("album art repair failed")
                    result["errors"].append(f"album art repair: {e}")

            # ---- changes made on the iPod in the PodBridge Companion app (companion.py)
            comp = None
            if dev.kind == NANO7 and companion.enabled(dev):
                comp = companion.apply_changes(self, dev, backend, ipod_tracks, cfg)
                if comp is not None:
                    result["companion"] = {"applied": comp.applied, "failed": len(comp.errors),
                                           "waiting": len(comp.keep)}
                    result["errors"] += comp.errors
                    if comp.removed_ids:
                        self.state.unlink_ipod_ids(dev.serial, comp.removed_ids)
                        self.state.forget_ipod_items(dev.serial, comp.removed_ids)
                        ipod_tracks = [t for t in ipod_tracks if t["id"] not in comp.removed_ids]
                    if comp.library_changed:
                        self.library.scan()
                        lib_tracks = self.library.tracks()

            # ---- remove what you took off this iPod in PodBridge (the library copy stays)
            self._excl = {_pkey(e["path"]) for e in self.state.exclusions(dev.serial)}
            result["removed"] = len(comp.removed_ids) if comp else 0
            removed_ids: set[str] = set(comp.removed_ids) if comp else set()
            did_backup = bool(comp and comp.backed_up)
            # re-encoded library videos: take the old copy off so the new one is added below
            redo = {_pkey(p) for p in self.state.reconverted_paths()}
            doomed = [l for l in self.state.links(dev.serial) if _pkey(l["path"]) in self._excl | redo]
            if doomed and hasattr(backend, "remove_item"):
                self._p(phase="Backing up iPod database")
                backup_device_db(dev)
                did_backup = True
                for l in doomed:
                    self._p(phase="Removing from iPod", current=Path(l["path"]).stem)
                    try:
                        title = backend.remove_item(l["ipod_id"])
                        removed_ids.add(l["ipod_id"])
                        result["removed"] += 1
                        log.info("removed from %s: %s", dev.name, title or l["path"])
                    except Exception as e:
                        log.exception("remove failed: %s", l["path"])
                        result["errors"].append(f"remove {Path(l['path']).name}: {e}")
                if removed_ids:
                    self.state.unlink_ipod_ids(dev.serial, removed_ids)
                    self.state.forget_ipod_items(dev.serial, removed_ids)
                    self._p(phase="Writing iPod database", current="")
                    backend.commit()
                    ipod_tracks = [t for t in ipod_tracks if t["id"] not in removed_ids]
                    ipod_videos = [v for v in ipod_videos if v["id"] not in removed_ids]
                    ipod_books = [b for b in ipod_books if b["id"] not in removed_ids]

            new_links, to_push, to_pull = self._plan(dev, ipod_tracks, lib_tracks, cfg)
            vid_links, vids_to_push, vids_to_pull = self._plan_videos(
                dev, ipod_videos,
                push=hasattr(backend, "add_video") and cfg.get("videos_to_ipod", True) and cfg["push_to_ipod"],
                pull=cfg["pull_from_ipod"])
            book_links, books_to_push, books_to_pull = self._plan_books(
                dev, ipod_books, push=hasattr(backend, "add_audiobook") and cfg["push_to_ipod"],
                pull=cfg["pull_from_ipod"])
            for ipod_id, path, key in new_links:
                self.state.link(dev.serial, ipod_id, path, key, sig=self._sig(path))
            for ipod_id, path, key in vid_links + book_links:
                self.state.link(dev.serial, ipod_id, path, key)
            result["linked"] = len(new_links) + len(vid_links) + len(book_links)
            result["videos"] = 0
            result["videos_pulled"] = 0
            result["audiobooks"] = 0
            result["audiobooks_pulled"] = 0
            result["updated"] = 0
            to_update = []
            if hasattr(backend, "replace_track") and cfg["push_to_ipod"]:
                to_update = self._plan_updates(dev, ipod_tracks, lib_tracks)
            total = (len(to_push) + len(to_pull) + len(vids_to_push) + len(vids_to_pull)
                     + len(books_to_push) + len(books_to_pull) + len(to_update))
            self._p(total=total)

            # ---- songs edited in PodBridge: re-create them on the iPod with the new tags / lyrics / cover
            if to_update:
                if not did_backup:
                    self._p(phase="Backing up iPod database")
                    backup_device_db(dev)
                    did_backup = True
                for t, l, cur in to_update:
                    src = Path(t["path"])
                    self._p(phase="Updating songs on the iPod", current=f"{t['artist']} - {t['title']}")
                    try:
                        info = metadata.read_info(src)
                        new_id = backend.replace_track(l["ipod_id"], src, info, metadata.get_cover(src),
                                                       info.get("lyrics") or "")
                        self.state.unlink_ipod_ids(dev.serial, [l["ipod_id"]])
                        self.state.link(dev.serial, new_id, str(src), t["key"], sig=cur)
                        self.state.replace_ipod_item(dev.serial, l["ipod_id"], new_id)
                        result["updated"] += 1
                        log.info("updated on %s: %s - %s", dev.name, info["artist"], info["title"])
                        if result["updated"] % 25 == 0:
                            backend.commit()
                    except Exception as e:
                        log.exception("update failed: %s", src)
                        result["errors"].append(f"update {src.name}: {e}")
                    self._p(done=self.progress["done"] + 1)
                self._p(phase="Writing iPod database", current="")
                backend.commit()

            # ---- pull audiobooks: iPod -> library (read-only on the iPod)
            for b in books_to_pull:
                self._p(phase="Copying audiobooks from iPod", current=b["title"])
                try:
                    path = self._pull_book(b)
                    if path:
                        self.state.link(dev.serial, b["id"], str(path), Library.book_key(self._ipod_book(b)))
                        result["audiobooks_pulled"] += 1
                except Exception as e:
                    log.exception("audiobook pull failed: %s", b.get("title"))
                    result["errors"].append(f"pull {b.get('title')}: {e}")
                self._p(done=self.progress["done"] + 1)
            if books_to_pull:
                self.library.scan_audiobooks()

            # ---- pull videos: iPod -> library (read-only on the iPod)
            for v in vids_to_pull:
                self._p(phase="Copying videos from iPod", current=v["title"])
                try:
                    path = self._pull_video(v)
                    if path:
                        self.state.link(dev.serial, v["id"], str(path), Library.video_key(v))
                        result["videos_pulled"] += 1
                except Exception as e:
                    log.exception("video pull failed: %s", v.get("title"))
                    result["errors"].append(f"pull {v.get('title')}: {e}")
                self._p(done=self.progress["done"] + 1)
            if vids_to_pull:
                self.library.scan_videos()

            # ---- pull: iPod -> library (read-only on the iPod)
            for t in to_pull:
                self._p(phase="Copying from iPod", current=f"{t['artist']} - {t['title']}")
                try:
                    path = self._pull_one(t)
                    if path:
                        self.state.link(dev.serial, t["id"], str(path), metadata.match_key(t["artist"], t["title"]),
                                        sig=self._sig(path))
                        result["pulled"] += 1
                except Exception as e:
                    log.exception("pull failed: %s", t.get("title"))
                    result["errors"].append(f"pull {t.get('title')}: {e}")
                self._p(done=self.progress["done"] + 1)
            if to_pull:
                self.library.scan()

            # ---- push: library -> iPod
            if to_push or vids_to_push or books_to_push:
                need = sum(int(Path(t["path"]).stat().st_size) for t in to_push + vids_to_push + books_to_push
                           if Path(t["path"]).exists())
                free = fsx.disk_usage(dev.drive).free
                if need > free - 50 * 2**20:
                    result["errors"].append(f"Not enough space on the iPod: need {need/2**20:.0f} MB, "
                                            f"have {free/2**20:.0f} MB. Some songs were skipped.")
                if not did_backup:
                    self._p(phase="Backing up iPod database")
                    backup_device_db(dev)
                    did_backup = True
                budget = free - 50 * 2**20
                for t in to_push:
                    src = Path(t["path"])
                    self._p(phase="Adding to iPod", current=f"{t['artist']} - {t['title']}")
                    try:
                        if not src.exists():
                            continue
                        size = src.stat().st_size
                        if size > budget:
                            continue
                        info = metadata.read_info(src)
                        cover = metadata.get_cover(src)
                        ipod_id = backend.add_track(src, info, cover, info.get("lyrics") or "")
                        budget -= size
                        self.state.link(dev.serial, ipod_id, str(src), t["key"], sig=self._sig(src))
                        result["pushed"] += 1
                        # commit every 25 songs so an unplug mid-sync loses little
                        if result["pushed"] % 25 == 0:
                            backend.commit()
                    except Exception as e:
                        log.exception("push failed: %s", src)
                        result["errors"].append(f"add {src.name}: {e}")
                    self._p(done=self.progress["done"] + 1)
                for v in vids_to_push:
                    src = Path(v["path"])
                    self._p(phase="Adding videos to iPod", current=v["title"])
                    try:
                        if not src.exists():
                            continue
                        size = src.stat().st_size
                        if size > budget:
                            result["errors"].append(f"{v['title']}: not enough space on the iPod")
                            continue
                        from .video import read_tags
                        ipod_id = backend.add_video(src, read_tags(src))
                        budget -= size
                        self.state.link(dev.serial, ipod_id, str(src), v["key"])
                        self.state.clear_reconverted(str(src))
                        result["videos"] += 1
                        backend.commit()       # videos are big: commit each one
                    except Exception as e:
                        log.exception("video push failed: %s", src)
                        result["errors"].append(f"add {src.name}: {e}")
                    self._p(done=self.progress["done"] + 1)
                for b in books_to_push:
                    src = Path(b["path"])
                    self._p(phase="Adding audiobooks to iPod (converting can take a while)", current=b["title"])
                    try:
                        if not src.exists():
                            continue
                        size = src.stat().st_size
                        if size > budget:
                            result["errors"].append(f"{b['title']}: not enough space on the iPod")
                            continue
                        info = dict(metadata.read_info(src), title=b["title"], author=b["author"],
                                    year=b["year"])
                        ipod_id = backend.add_audiobook(src, info, metadata.get_cover(src))
                        budget -= size
                        self.state.link(dev.serial, ipod_id, str(src), b["key"])
                        result["audiobooks"] += 1
                        backend.commit()
                    except Exception as e:
                        log.exception("audiobook push failed: %s", src)
                        result["errors"].append(f"add {src.name}: {e}")
                    self._p(done=self.progress["done"] + 1)
                self._p(phase="Writing iPod database", current="")
                backend.commit()
            elif hasattr(backend, "sync_cdb"):
                # nano 7G: repair tracks an older version left invisible (bad sort orders)
                # or that are in the SQLite library but not in iTunesCDB
                from .itunescdb import reconcile
                missing = reconcile(backend.itlp, dev.control / "iTunes" / "iTunesCDB", backend.music,
                                    dev.guid, dry_run=True)
                if missing or backend.orders_broken():
                    self._p(phase="Repairing iPod database")
                    backup_device_db(dev)
                    if backend.repair():
                        log.info("%s: repaired sort orders", dev.name)
                    backend.sync_cdb()

            # ---- playlists, both ways
            if hasattr(backend, "list_playlists") and cfg.get("sync_playlists", True):
                self._p(phase="Syncing playlists", current="")
                try:
                    pres = self._sync_playlists(dev, backend, backed_up=bool(
                        did_backup or to_push or vids_to_push or books_to_push or removed_ids or to_update))
                    result["playlists"] = pres
                except Exception as e:
                    log.exception("playlist sync failed")
                    result["errors"].append(f"playlists: {e}")

            # ---- NanoApps (nano 7G with the NanoApps firmware)
            if dev.kind == NANO7:
                try:
                    ares = self._sync_apps(dev)
                    if ares:
                        result["apps"] = ares
                except Exception as e:
                    log.exception("app sync failed")
                    result["errors"].append(f"apps: {e}")

            # ---- what the Companion app lists (songs, playlists, how its changes went)
            if dev.kind == NANO7 and companion.enabled(dev):
                try:
                    companion.export(dev, backend, comp)
                except Exception as e:
                    log.exception("companion export failed")
                    result["errors"].append(f"PodBridge Companion files: {e}")

            self.state.touch_device(dev.serial, dev.name, dev.model, synced=True)
            log.info("sync %s done: %s", dev.name, result)
            return result
        except Exception as e:
            log.exception("sync failed")
            result["errors"].append(str(e))
            self._p(error=str(e))
            return result
        finally:
            if backend is not None:
                try:
                    backend.close()
                except Exception:
                    pass
            self._p(running=False, phase="Done", current="", last_result=result)
            self.lock.release()

    def _sync_playlists(self, dev: IPodInfo, backend, *, backed_up: bool) -> dict:
        """Two-way playlist sync. Each linked pair remembers both sides as of the last sync:
        whichever side changed since wins (the library if both did). New playlists on
        either side are copied to the other; a playlist deleted on one side is deleted on
        the other unless it was also edited there."""
        links = self.state.links(dev.serial)
        to_ipod = {_pkey(l["path"]): l["ipod_id"] for l in links}
        to_path = {l["ipod_id"]: l["path"] for l in links}
        ipls = {p["id"]: p for p in backend.list_playlists()}
        lpls = {p["id"]: p for p in self.state.playlists()}
        plinks = {l["playlist_id"]: l for l in self.state.playlist_links(dev.serial)}
        stats = {"to_ipod": 0, "from_ipod": 0, "deleted": 0}
        snap: list[tuple[int, str]] = []     # (library id, iPod id) whose snapshot to record
        state = {"touched": False}

        def touch():
            if not state["touched"]:
                if not backed_up:
                    self._p(phase="Backing up iPod database")
                    backup_device_db(dev)
                state["touched"] = True

        def ipod_ids(paths, keep=()):
            ids = [to_ipod[_pkey(p)] for p in paths if _pkey(p) in to_ipod]
            # keep iPod entries we can't map to a library file (so a push never drops them)
            return ids + [i for i in keep if i not in to_path and i not in ids]

        def push(lp, ip):
            touch()
            if ip is None:
                new_id = backend.create_playlist(lp["name"], ipod_ids(lp["items"]))
            else:
                new_id = ip["id"]
                if ip["name"] != lp["name"]:
                    backend.rename_playlist(new_id, lp["name"])
                backend.set_playlist_items(new_id, ipod_ids(lp["items"], ip["items"]))
            stats["to_ipod"] += 1
            snap.append((lp["id"], new_id))
            log.info("playlist '%s' -> iPod", lp["name"])

        def pull(lp_id, ip):
            items = [to_path[i] for i in ip["items"] if i in to_path]
            if lp_id is None:
                lp_id = self.state.create_playlist(ip["name"], items)
            else:
                self.state.update_playlist(lp_id, name=ip["name"], items=items)
            self.library.version += 1
            stats["from_ipod"] += 1
            if hasattr(backend, "_device_playlists") and int(ip["id"]) in backend._device_playlists():
                touch()      # made on the iPod: write it into the database too, then the iPod's own copy goes
                backend.set_playlist_items(ip["id"], ip["items"])
                backend.rename_playlist(ip["id"], ip["name"])
            snap.append((lp_id, ip["id"]))
            log.info("playlist '%s' <- iPod (%d songs)", ip["name"], len(items))

        linked_ipod = set()
        for pid, link in plinks.items():
            lp, ip = lpls.get(pid), ipls.get(link["ipod_pl"])
            if ip:
                linked_ipod.add(ip["id"])
            lib_changed = lp is not None and (lp["name"] != link["lib_name"] or lp["items"] != link["lib_items"])
            ipod_changed = ip is not None and (ip["name"] != link["ipod_name"] or ip["items"] != link["ipod_items"])
            if lp is None and ip is None:
                self.state.drop_playlist_link(dev.serial, pid)
            elif lp is None:                      # deleted in PodBridge
                touch()
                backend.delete_playlist(ip["id"])
                self.state.drop_playlist_link(dev.serial, pid)
                stats["deleted"] += 1
                log.info("playlist '%s' deleted from iPod", ip["name"])
            elif ip is None:                      # gone from the iPod
                if lib_changed:
                    push(lp, None)
                else:
                    self.state.delete_playlist(pid)
                    self.state.drop_playlist_link(dev.serial, pid)
                    self.library.version += 1
                    stats["deleted"] += 1
            elif lib_changed:
                push(lp, ip)
            elif ipod_changed:
                pull(pid, ip)
        linked_lib = set(plinks)

        # iPod playlists PodBridge hasn't seen: adopt a same-named library one, else import
        by_name = {}
        for lp in lpls.values():
            if lp["id"] not in linked_lib:
                by_name.setdefault(lp["name"].casefold(), lp)
        for ip in ipls.values():
            if ip["id"] in linked_ipod:
                continue
            lp = by_name.pop(ip["name"].casefold(), None)
            if lp is not None:
                linked_lib.add(lp["id"])
                if lp["items"]:
                    push(lp, ip)
                else:
                    pull(lp["id"], ip)
            else:
                pull(None, ip)
        # library playlists not on this iPod yet
        for lp in lpls.values():
            if lp["id"] not in linked_lib:
                push(lp, None)

        if state["touched"]:
            self._p(phase="Writing iPod database")
            backend.commit()
        elif hasattr(backend, "sync_cdb"):
            # nano 7G: keep iTunesCDB's playlists in step with the SQLite library
            from .itunescdb import sync_playlists
            if sync_playlists(backend.itlp, dev.control / "iTunes" / "iTunesCDB", dev.guid, dry_run=True):
                touch()
                backend.sync_cdb()
        if snap:
            fresh_i = {p["id"]: p for p in backend.list_playlists()}
            for lp_id, ip_id in snap:
                lp, ip = self.state.playlist(lp_id), fresh_i.get(ip_id)
                if lp and ip:
                    self.state.set_playlist_link(dev.serial, lp_id, ip_id, lp["name"], lp["items"],
                                                 ip["name"], ip["items"])
        return stats

    def _sync_apps(self, dev: IPodInfo) -> dict | None:
        """Copy library apps to the iPod's Apps / Data folders; update changed ones; remove
        ones you took off this iPod or deleted from the library."""
        from . import nanoapps

        apps = nanoapps.library_apps()
        installs = {r["app_id"]: r for r in self.state.app_installs(dev.serial)}
        if not apps and not installs:
            return None
        if not nanoapps.nanoapps_present(dev.root):
            log.info("%s: NanoApps isn't installed on this iPod, so %d app(s) wait. Setup guide: %s",
                     dev.name, len(apps), nanoapps.GUIDE)
            return {"waiting": len(apps), "reason": "NanoApps isn't installed on this iPod"}
        by_id = {a["id"]: a for a in apps}
        stats = {"installed": 0, "updated": 0, "removed": 0}
        for app_id, inst in installs.items():
            a = by_id.get(app_id)
            if a is None or _pkey(a["dir"]) in self._excl:
                self._p(phase="Removing apps", current=(a or {}).get("name") or app_id)
                nanoapps.uninstall(dev.root, inst["dests"])
                self.state.drop_app_install(dev.serial, app_id)
                stats["removed"] += 1
                log.info("app %s removed from %s", (a or {}).get("name") or app_id, dev.name)
        for a in apps:
            if _pkey(a["dir"]) in self._excl:
                continue
            inst = installs.get(a["id"])
            app_dests = [d for _, d in a["plan"] if d.startswith("Apps/")]
            present = all((dev.root / d).exists() for d in app_dests)
            if inst and inst["added"] == a["added"] and present:
                continue
            if a.get("size", 0) > fsx.disk_usage(dev.drive).free - 50 * 2**20:
                raise RuntimeError(f"not enough space on the iPod for {a['name']}")
            self._p(phase="Installing apps", current=a["name"])
            dests = nanoapps.install(dev.root, a)
            if inst:
                stale = [d for d in inst["dests"] if d not in dests]
                if stale:
                    nanoapps.uninstall(dev.root, stale)
            self.state.set_app_install(dev.serial, a["id"], a.get("version") or "", a["added"], dests)
            stats["updated" if inst else "installed"] += 1
            log.info("app %s %s on %s", a["name"], "updated" if inst else "installed", dev.name)
        return stats if any(stats.values()) else None

    @staticmethod
    def _ipod_book(b: dict) -> dict:
        # on the iPod the book title is in the album when there is one (like the library)
        return {"title": b["album"] or b["title"], "author": b["author"]}

    def _plan_books(self, dev: IPodInfo, ipod_books: list[dict], *, push: bool, pull: bool):
        """Same as _plan_videos, for audiobooks (matched by author + title)."""
        links = self.state.links(dev.serial)
        linked_ipod = {l["ipod_id"] for l in links}
        linked_paths = {_pkey(l["path"]) for l in links}
        by_key: dict[str, list[dict]] = {}
        for b in ipod_books:
            by_key.setdefault(Library.book_key(self._ipod_book(b)), []).append(b)
        new_links, to_push = [], []
        for b in self.library.audiobooks():
            if _pkey(b["path"]) in linked_paths:
                continue
            match = next((ib for ib in by_key.get(b["key"], []) if ib["id"] not in linked_ipod), None)
            if match:
                new_links.append((match["id"], b["path"], b["key"]))
                linked_ipod.add(match["id"])
                linked_paths.add(_pkey(b["path"]))
            elif push and _pkey(b["path"]) not in self._excl:
                to_push.append(b)
        to_pull = [b for b in ipod_books if b["id"] not in linked_ipod] if pull else []
        return new_links, to_push, to_pull

    def _pull_book(self, b: dict) -> Path | None:
        from .video import safe_name, unique_path

        src: Path | None = b.get("path")
        if not src or not src.exists():
            log.warning("iPod file missing for audiobook %s", b["title"])
            return None
        info = self._ipod_book(b)
        d = config.audiobooks_dir() / safe_name(info["author"], "Unknown Author")
        d.mkdir(parents=True, exist_ok=True)
        dest = unique_path(d / f"{safe_name(info['title'], 'Audiobook')}{src.suffix.lower()}")
        try:
            fsx.materialize(src)
            shutil.copyfile(src, dest)
            metadata.write_tags(dest, {"title": b["title"], "album": info["title"], "artist": b["author"],
                                       "albumartist": b["author"], "year": b["year"]}, only_missing=True)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        t0 = time.time() - 60
        os.utime(dest, (t0, t0))
        dest = dest.resolve()
        log.info("pulled audiobook %s -> %s", info["title"], dest)
        return dest

    def _pull_video(self, v: dict) -> Path | None:
        """Copy a video that's only on the iPod into <library>/Videos/From iPod, tagged so
        it matches the iPod entry again (and stays a movie / TV show / music video)."""
        from . import video

        src: Path | None = v.get("path")
        if not src or not src.exists():
            log.warning("iPod file missing for video %s", v["title"])
            return None
        kind_dir = {video.MOVIE: "Movies", video.TV_SHOW: "TV Shows", video.MUSIC_VIDEO: "Music Videos"}
        dest_dir = config.videos_dir() / "From iPod" / kind_dir.get(v["kind"], "Movies")
        if v["kind"] == video.TV_SHOW and v.get("show"):
            dest_dir = dest_dir / _safe(v["show"], "Unknown Show")
        dest_dir.mkdir(parents=True, exist_ok=True)
        name = video.safe_name(v["title"] or src.stem)
        if v["kind"] == video.TV_SHOW and v.get("episode"):
            name = f"{int(v['season'] or 0)}x{int(v['episode']):02d} {name}"
        ext = src.suffix.lower() if src.suffix.lower() in (".m4v", ".mp4", ".mov") else video.VIDEO_EXT
        dest = video.unique_path(dest_dir / f"{name}{video.VIDEO_EXT}")
        tmp = dest.with_name(dest.stem + ".part" + ext)
        try:
            fsx.materialize(src)
            shutil.copyfile(src, tmp)
            try:
                cur = video.read_tags(tmp)
            except Exception:
                cur = {}
            # the iPod's database is the source of truth; keep the file's own cover / extras
            video.write_tags(
                tmp, title=v["title"] or cur.get("title") or src.stem, kind=v["kind"],
                artist=v.get("artist") or cur.get("artist", ""), year=v.get("year") or cur.get("year", 0),
                description=v.get("description") or cur.get("description", ""),
                show=v.get("show") or cur.get("show", ""), season=v.get("season") or cur.get("season", 0),
                episode=v.get("episode") or cur.get("episode", 0),
                episode_id=v.get("episode_id") or cur.get("episode_id", ""),
                network=v.get("network") or cur.get("network", ""), genre=v.get("genre") or cur.get("genre", ""),
                source=cur.get("source", ""))
            tmp.replace(dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            dest.unlink(missing_ok=True)
            raise
        t0 = time.time() - 60
        os.utime(dest, (t0, t0))
        dest = dest.resolve()
        log.info("pulled video %s -> %s", v["title"], dest)
        return dest

    def _pull_one(self, t: dict) -> Path | None:
        src: Path | None = t["path"]
        if not src or not src.exists():
            log.warning("iPod file missing for %s - %s", t["artist"], t["title"])
            return None
        artist = t["albumartist"] or t["artist"] or "Unknown Artist"
        album = t["album"] or "Unknown Album"
        prefix = f"{int(t['track']):02d} " if t.get("track") else ""
        name = _safe(f"{prefix}{t['title']}", src.stem)
        ext = src.suffix.lower()
        if ext == ".m4p":
            log.info("%s is DRM-protected (old iTunes Store purchase); copying anyway", t["title"])
        dest_dir = config.from_ipod_dir() / _safe(artist, "Unknown Artist") / _safe(album, "Unknown Album")
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{name}{ext}"
        n = 2
        while dest.exists():
            dest = dest_dir / f"{name} ({n}){ext}"
            n += 1
        try:
            fsx.materialize(src)
            shutil.copyfile(src, dest)
            # Fill in anything missing in the file's own tags from the iPod database.
            fields = {"title": t["title"], "artist": t["artist"], "album": t["album"],
                      "albumartist": t["albumartist"], "genre": t["genre"], "year": t["year"],
                      "track": t["track"], "disc": t["disc"]}
            metadata.write_tags(dest, fields, only_missing=True)
            # Cover art / lyrics / year: embedded already? otherwise fetch them.
            metadata.enrich(dest, online=config.load()["fetch_missing_metadata"])
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        # mtime in the past so the library scanner doesn't treat it as "still being written"
        t0 = time.time() - 60
        os.utime(dest, (t0, t0))
        dest = dest.resolve()  # the real on-disk spelling (folder may differ only in case)
        log.info("pulled %s - %s -> %s", t["artist"], t["title"], dest)
        return dest
