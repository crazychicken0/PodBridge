"""App core: owns state, library, Downtify and the background watcher loop."""
from __future__ import annotations

import collections
import logging
import shutil
import threading
import time
from pathlib import Path

from . import config, devices
from .downtify import Downtify
from .library import Library
from .state import State
from .sync import SUPPORTED, SyncEngine

log = logging.getLogger("podbridge.core")


def recycle(path) -> bool:
    """Move a file to the Recycle Bin (so a deletion can be undone); delete it if that's not possible."""
    import ctypes
    import os
    from ctypes import wintypes

    path = os.path.abspath(str(path))
    if not os.path.exists(path):
        return True
    if os.name != "nt":                      # macOS / Linux: the Trash, via send2trash
        try:
            from send2trash import send2trash
            send2trash(path)
            return True
        except Exception:
            log.debug("send2trash failed for %s", path, exc_info=True)
    try:
        if os.name != "nt":
            raise OSError("not Windows")
        class OP(ctypes.Structure):
            _fields_ = [("hwnd", wintypes.HWND), ("func", wintypes.UINT), ("src", wintypes.LPCWSTR),
                        ("dst", wintypes.LPCWSTR), ("flags", ctypes.c_ushort), ("aborted", wintypes.BOOL),
                        ("maps", ctypes.c_void_p), ("title", wintypes.LPCWSTR)]
        # FO_DELETE, FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT
        op = OP(None, 3, path + "\0", None, 0x40 | 0x10 | 0x400 | 0x4, False, None, None)
        if ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op)) == 0 and not os.path.exists(path):
            return True
    except Exception:
        log.debug("recycle failed for %s", path, exc_info=True)
    try:
        os.remove(path)
        return True
    except OSError as e:
        log.warning("couldn't delete %s: %s", path, e)
        return False


def _is_under(p: Path, root: Path) -> bool:
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _prune_empty_dirs(d, stop) -> None:
    """Remove folders left empty by a deletion, up to (not including) the library root."""
    import os
    from pathlib import Path
    d, stop = Path(d), Path(stop)
    while d != stop and stop in d.parents:
        try:
            os.rmdir(d)
        except OSError:
            return
        d = d.parent


class _RingHandler(logging.Handler):
    def __init__(self, buf):
        super().__init__(logging.INFO)
        self.buf = buf

    def emit(self, record):
        self.buf.append({"t": record.created, "level": record.levelname, "msg": record.getMessage()})


class App:
    def __init__(self):
        self.events = collections.deque(maxlen=300)
        logging.getLogger("podbridge").addHandler(_RingHandler(self.events))
        self.state = State()
        self.libs: dict[int, Library] = {}
        self.sync = SyncEngine(self.state, self.lib(config.current_library_id()), resolve=self.lib)
        self.downtify = Downtify()
        from .videojobs import VideoJobs

        def _video_done():
            # index the new video right away so a plugged-in iPod gets it without waiting
            threading.Thread(target=self._rescan_now, daemon=True).start()

        self.videos = VideoJobs(known_sources=self.state.video_sources, on_done=_video_done)
        self.ipods: dict[str, devices.IPodInfo] = {}   # drive -> info
        self._synced_drives: set[str] = set()          # drives auto-synced since they were plugged in
        self.eject_armed: dict[str, dict] = {}         # drive -> {"ran", "need_scan", "wait", "why"}: "Eject after sync"
        self._lib_version_at_sync: dict[str, int] = {}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self.audit = {"running": False, "done": 0, "total": 0, "finished": False}
        self.reconv = {"running": False, "done": 0, "total": 0, "current": "", "errors": []}
        self.review = {"running": False, "done": 0, "total": 0, "current": "", "stop": False, "checked": 0,
                       "items": [], "next_id": 0, "applied": 0, "kept": 0}
        self._seen: dict[int, list] = {}              # library id -> [version last seen, when]
        self.jfm = {"running": False, "done": 0, "total": 0, "current": "", "copied": 0, "removed": 0,
                    "errors": [], "message": "", "finished_at": 0.0, "stop": False}
        self._jfm_version = None      # library version last mirrored

    # ------------------------------------------------------------------ libraries
    def lib(self, lib_id: int) -> Library:
        if lib_id not in self.libs:
            self.libs[lib_id] = Library(self.state, lib_id)
        return self.libs[lib_id]

    @property
    def library(self) -> Library:
        """The library the window shows and downloads go into."""
        return self.lib(config.current_library_id())

    def create_library(self, name: str) -> int:
        """A new, empty library in a folder next to the main one ("<main folder> - <name>")."""
        import re
        name = " ".join(name.split())
        if not name:
            raise ValueError("Give the library a name.")
        if any(l["name"].lower() == name.lower() for l in self.state.libraries()):
            raise ValueError(f"There is already a library called “{name}”.")
        main = config.library_dir_of(1)
        safe = re.sub(r'[<>:"/\\|?*]+', "", name).strip(" .") or "Library"
        folder = main.parent / f"{main.name} - {safe}"
        n = 2
        while folder.exists() and any(folder.iterdir()):
            folder = main.parent / f"{main.name} - {safe} {n}"
            n += 1
        folder.mkdir(parents=True, exist_ok=True)
        lib_id = self.state.add_library(name, str(folder))
        log.info("created library “%s” in %s", name, folder)
        return lib_id

    def assign_library(self, drive: str, lib_id: int | None = None, new_name: str = "") -> int:
        """Choose the library an iPod uses: an existing one, or a new one with this name."""
        info = self.ipods.get(drive)
        if not info:
            raise KeyError(drive)
        if lib_id is None:
            lib_id = self.create_library(new_name)
        elif not any(l["id"] == lib_id for l in self.state.libraries()):
            raise ValueError("That library doesn't exist.")
        self.state.set_device_library(info.serial, lib_id)
        self._synced_drives.discard(drive)          # sync it now, with that library
        self._lib_version_at_sync.pop(drive, None)
        log.info("%s uses library %s", info.name, lib_id)
        self._wake.set()
        return lib_id

    def copy_to_library(self, target_id: int, paths: list[str] | None = None,
                        playlist_id: int | None = None) -> dict:
        """Copy songs (or videos), or a whole playlist with its songs, into another library. Files go
        to the same place relative to that library's folder (never overwriting); the originals stay."""
        import os
        rows = {l["id"]: Path(l["dir"]) for l in self.state.libraries()}
        if target_id not in rows:
            raise ValueError("That library doesn't exist.")
        pl = None
        if playlist_id is not None:
            pl = self.state.playlist(playlist_id)
            if not pl:
                raise ValueError("That playlist doesn't exist.")
            paths = pl["items"]
        target = rows[target_id]
        done, skipped, mapping = 0, 0, {}
        for src in paths or []:
            sp = Path(src)
            home = next((r for r in rows.values() if _is_under(sp, r)), None)
            if home is None or not sp.is_file():
                skipped += 1
                continue
            if home.resolve() == target.resolve():
                mapping[src] = src                          # already in that library
                continue
            dest = target / sp.resolve().relative_to(home.resolve())
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not dest.exists():
                    shutil.copy2(sp, dest)
                    lrc = sp.with_suffix(".lrc")
                    if lrc.is_file() and not dest.with_suffix(".lrc").exists():
                        shutil.copy2(lrc, dest.with_suffix(".lrc"))
                    done += 1
                mapping[src] = str(dest)
            except OSError as e:
                log.warning("copy %s failed: %s", sp, e)
                skipped += 1
        lib = self.lib(target_id)
        lib.scan()
        lib.scan_videos()
        out = {"copied": done, "skipped": skipped}
        if pl:
            with config.use_library(target_id):
                have = {p["name"].casefold() for p in self.state.playlists()}
                name = pl["name"]
                while name.casefold() in have:
                    name += " (copy)"
                real = {os.path.normcase(os.path.normpath(t["path"])): t["path"]
                        for t in self.state.all_tracks() + self.state.all_videos()}
                items = [real.get(os.path.normcase(os.path.normpath(mapping[i])), mapping[i])
                         for i in pl["items"] if i in mapping]
                self.state.create_playlist(name, items)
            out["playlist"] = name
        lib.version += 1
        log.info("copied %d file(s)%s to library %s", done, f" and playlist “{pl['name']}”" if pl else "", target_id)
        return out

    def delete_library(self, lib_id: int) -> None:
        """Remove a library from PodBridge (its music files stay on disk). Not the first one, and not
        one an iPod that is plugged in right now uses."""
        if lib_id == 1:
            raise ValueError("The main library can't be deleted.")
        row = next((l for l in self.state.libraries() if l["id"] == lib_id), None)
        if not row:
            raise ValueError("That library doesn't exist.")
        for info in self.ipods.values():
            if self.state.device_library(info.serial) == lib_id:
                raise ValueError(f"{info.name} is plugged in and uses this library. "
                                 "Change its library first (or eject it).")
        if self.sync.progress["running"]:
            raise ValueError("Wait for the sync to finish.")
        if lib_id == config.current_library_id():
            config.save({"active_library": 1})
            threading.Thread(target=self.downtify.restart, name="downtify-restart", daemon=True).start()
        self.state.delete_library(lib_id)
        self.libs.pop(lib_id, None)
        self._seen.pop(lib_id, None)
        log.info("deleted library “%s” (its files are still in %s)", row["name"], row["dir"])
        self._wake.set()

    def set_active_library(self, lib_id: int) -> None:
        """Show (and download into) another library. Downtify has to start again to save into its folder."""
        if not any(l["id"] == lib_id for l in self.state.libraries()):
            raise ValueError("That library doesn't exist.")
        if lib_id == config.current_library_id():
            return
        config.save({"active_library": lib_id})
        threading.Thread(target=self.downtify.restart, name="downtify-restart", daemon=True).start()
        self._wake.set()

    # ------------------------------------------------------------------ lifecycle
    def start(self):
        threading.Thread(target=self.downtify.start, name="downtify", daemon=True).start()
        threading.Thread(target=self._device_loop, name="devices", daemon=True).start()
        threading.Thread(target=self._library_loop, name="library", daemon=True).start()
        threading.Thread(target=self._audit_loop, name="video-audit", daemon=True).start()

    def stop(self):
        self._stop.set()
        self.downtify.stop()

    # ------------------------------------------------------------------ loops
    def _device_loop(self):
        """Poll for iPods every 2 s; auto-sync when one appears."""
        while not self._stop.is_set():
            try:
                present = set(devices.quick_present())
                for d in list(self.ipods):
                    if d not in present:
                        log.info("%s disconnected", self.ipods[d].name)
                        self.ipods.pop(d, None)
                        self._synced_drives.discard(d)
                for d in present - set(self.ipods):
                    info = devices.detect(d)
                    if info:
                        self.ipods[d] = info
                        self.state.touch_device(info.serial, info.name, info.model)
                        log.info("iPod connected: %s (%s) on %s", info.name, info.model, d)
                        if self.state.device_library(info.serial) is None:
                            log.info("%s is new: waiting for you to choose its library", info.name)
                cfg = config.load()
                for d, info in list(self.ipods.items()):
                    lib_id = self.state.device_library(info.serial)
                    if lib_id is None or info.kind not in SUPPORTED:
                        continue          # a new iPod waits for its library; others can't be synced yet
                    lib = self.lib(lib_id)
                    # wait until the library has been quiet for a few seconds (e.g. while you
                    # edit a playlist) so one sync carries all of it
                    seen = self._seen.setdefault(lib_id, [-1, 0.0])
                    if lib.version != seen[0]:
                        seen[0], seen[1] = lib.version, time.time()
                    settled = time.time() - seen[1] > 6
                    if not cfg["auto_sync"] or self.sync.progress["running"]:
                        continue
                    first_time = d not in self._synced_drives
                    lib_changed = settled and self._lib_version_at_sync.get(d, -1) != lib.version
                    if first_time or lib_changed:
                        self._synced_drives.add(d)
                        self._lib_version_at_sync[d] = lib.version
                        try:
                            from . import tray
                            tray.notify("PodBridge", f"Syncing {info.name}…")
                        except Exception:
                            pass
                        self.run_sync(d)
                self._eject_tick(cfg)
            except Exception:
                log.exception("device loop error")
            self._wake.wait(2)
            self._wake.clear()

    # ------------------------------------------------------------------ eject after sync
    _DL_ACTIVE = ("queued", "downloading", "pending", "converting", "processing", "searching", "resolving")

    def downloading(self) -> bool:
        """Is anything still being downloaded or converted? (songs, videos, re-encodes)"""
        if any(j.get("status") in self._DL_ACTIVE for j in self.downtify.queue()):
            return True
        if any(j.get("status") in ("queued", "downloading", "converting") for j in self.videos.list()):
            return True
        return bool(self.reconv.get("running"))

    def set_eject_after(self, drive: str, on: bool) -> None:
        if on:
            if drive not in self.ipods:
                raise KeyError(drive)
            self.eject_armed[drive] = {"ran": False, "need_scan": False, "wait": 0.0, "why": "Waiting…"}
            self._wake.set()
        else:
            self.eject_armed.pop(drive, None)

    def _eject_tick(self, cfg: dict) -> None:
        """Eject an armed iPod once its sync has finished, never while a download is going on: songs
        that arrive meanwhile are synced first, then it ejects."""
        for d in list(self.eject_armed):
            a = self.eject_armed[d]
            if d not in self.ipods:
                self.eject_armed.pop(d, None)
                continue
            if self.sync.progress["running"]:
                a["ran"], a["why"] = True, "Syncing…"
                continue
            if time.time() < a["wait"]:
                continue
            if a["ran"] and self.sync.progress.get("error"):
                log.warning("Not ejecting %s: the sync failed", self.ipods[d].name)
                self.eject_armed.pop(d, None)
                continue
            if self.downloading():
                a["need_scan"], a["why"] = True, "Waiting for downloads to finish…"
                continue
            if a["need_scan"]:                       # downloads just ended: pick the new files up before deciding
                a["need_scan"] = False
                a["why"] = "Checking for new downloads…"
                self.library.scan()
                continue
            lib = self.lib(self.state.device_library(self.ipods[d].serial) or 1)
            seen = self._seen.get(lib.lib_id, [-1, 0.0])
            settled = time.time() - seen[1] > 6
            changed = self._lib_version_at_sync.get(d, -1) != lib.version
            if not settled and changed:
                a["why"] = "Waiting for the library to settle…"
                continue
            if changed or not a["ran"]:
                if changed and cfg["auto_sync"] and a["ran"]:
                    continue                          # the normal auto-sync starts it
                self._synced_drives.add(d)
                self._lib_version_at_sync[d] = lib.version
                a.update(ran=True, wait=time.time() + 3, why="Syncing…")
                self.run_sync(d)
                continue
            self.eject_armed.pop(d, None)
            try:
                log.info("Sync finished: ejecting %s", self.ipods[d].name)
                self.eject(d)
            except Exception as e:
                log.warning("Couldn't eject %s: %s", d, e)

    def _library_loop(self):
        """Rescan the library every 20 s, so new downloads get picked up (and pushed
        right away if an iPod is plugged in)."""
        while not self._stop.is_set():
            try:
                if not self.sync.progress["running"]:
                    for row in self.state.libraries():
                        if self.lib(row["id"]).scan()["added"]:
                            self._wake.set()
                cfg = config.load()
                if cfg.get("jellyfin_mirror") and cfg.get("jellyfin_mirror_dir") \
                        and self.library.version != self._jfm_version and not self.jfm["running"] \
                        and time.time() >= getattr(self, "_jfm_retry", 0):
                    try:
                        self.mirror_jellyfin()
                    except ValueError as e:      # e.g. the NAS is off: say so once, retry in 5 minutes
                        self._jfm_retry = time.time() + 300
                        if str(e) != getattr(self, "_jfm_last_err", ""):
                            self._jfm_last_err = str(e)
                            log.warning("Jellyfin mirror skipped: %s", e)
                    else:
                        self._jfm_last_err = ""
            except Exception:
                log.exception("library scan error")
            self._stop.wait(20)

    def mirror_jellyfin(self) -> dict:
        """Copy every library song into the Jellyfin music folder, then ask Jellyfin to rescan."""
        from . import jfmirror
        from .jellyfin import Jellyfin, JellyfinError
        if self.jfm["running"]:
            return self.jfm
        cfg = config.load()
        root = jfmirror.check_folder(cfg.get("jellyfin_mirror_dir", ""), config.library_dir())   # ValueError -> caller
        version = self.library.version
        self.jfm.update(running=True, done=0, total=0, current="", copied=0, removed=0, errors=[],
                        message="Copying songs…", stop=False)

        def prog(n, total, title):
            self.jfm.update(done=n, total=total, current=title)

        def go():
            try:
                res = jfmirror.mirror(self.state, self.library.tracks(), root, prog, lambda: self.jfm["stop"])
                self.jfm.update(copied=res["copied"], removed=res["removed"], errors=res["errors"][:20])
                msg = f"{res['copied']} copied, {res['removed']} removed, {res['kept']} already there"
                if self.jfm["stop"]:
                    msg = "Stopped. " + msg
                elif cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key"):
                    if res["copied"] or res["removed"]:
                        try:
                            jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"], cfg.get("jellyfin_user", ""))
                            try:
                                jf.refresh_library()
                                msg += "; Jellyfin is rescanning"
                            finally:
                                jf.close()
                        except JellyfinError as e:
                            msg += f"; couldn't start the Jellyfin rescan ({e})"
                    if not res["errors"]:
                        self._jfm_version = version
                else:
                    msg += "; no Jellyfin address/API key set, so it will find the files on its next scheduled scan"
                    if not res["errors"]:
                        self._jfm_version = version
                self.jfm["message"] = msg
                log.info("Jellyfin mirror: %s", msg)
            except Exception as e:
                log.exception("Jellyfin mirror failed")
                self.jfm["message"] = f"Failed: {e}"
                self._jfm_version = version     # don't retry every 20 s; "Mirror now" tries again
            finally:
                self.jfm.update(running=False, finished_at=time.time())

        threading.Thread(target=go, name="jf-mirror", daemon=True).start()
        return self.jfm

    def _rescan_now(self):
        try:
            if not self.sync.progress["running"] and self.library.scan()["added"]:
                self._wake.set()
        except Exception:
            log.exception("rescan failed")

    # ------------------------------------------------------------------ actions
    def run_sync(self, drive: str):
        info = self.ipods.get(drive)
        if not info:
            raise KeyError(drive)

        def go():
            res = self.sync.sync(info)
            self._lib_version_at_sync[drive] = self.lib(self.state.device_library(info.serial) or 1).version
            try:
                import shutil
                u = shutil.disk_usage(drive)
                info.free_bytes, info.total_bytes = u.free, u.total
            except OSError:
                pass
            return res

        threading.Thread(target=go, name="sync", daemon=True).start()

    HISS_DB = -1.5          # decoded peaks above this make the iPod burst into noise (measured: bursts from about -1.3 dBFS)

    def _audit_loop(self):
        """Measure the loudest audio peak of every library video (once per file, in the background),
        to find videos made before PodBridge limited peaks before AAC. Re-checks for new files."""
        from . import video
        self._stop.wait(30)
        while not self._stop.is_set():
            try:
                done = self.state.audited()
                todo = []
                for v in self.library.videos():
                    try:
                        st = Path(v["path"]).stat()
                    except OSError:
                        continue
                    d = done.get(v["path"])
                    if not d or abs(d[0] - st.st_mtime) > 0.001 or d[1] != st.st_size:
                        todo.append((v["path"], st))
                self.audit.update(running=bool(todo), done=0, total=len(todo))
                for path, st in todo:
                    if self._stop.is_set():
                        break
                    while self.reconv["running"] or self.sync.progress["running"]:
                        self._stop.wait(5)       # don't compete with encoding or syncing
                    peak = video.audio_peak(path)
                    self.state.set_audit(path, st.st_mtime, st.st_size, peak if peak is not None else -99.0)
                    self.audit["done"] += 1
            except Exception:
                log.exception("video audio audit failed")
            self.audit["running"] = False
            self.audit["finished"] = True
            self._stop.wait(1800)

    def loud_videos(self) -> list[dict]:
        done = self.state.audited()
        out = []
        for v in self.library.videos():
            d = done.get(v["path"])
            if d and d[2] > self.HISS_DB:
                out.append({"path": v["path"], "title": v["title"], "peak": round(d[2], 1)})
        return out

    def reconvert_videos(self, paths: list[str], sync_after: bool = True) -> dict:
        """Re-encode library videos with the current audio settings and replace the copies on the
        iPod(s) at the next sync. Runs in the background; progress is in self.reconv."""
        from . import video
        r = self.reconv
        if r["running"]:
            raise RuntimeError("Videos are already being re-encoded")
        r.update(running=True, done=0, total=len(paths), current="", errors=[])

        def go():
            try:
                for p in paths:
                    r["current"] = Path(p).stem
                    try:
                        video.reconvert_in_place(p)
                        self.state.mark_reconverted(p)
                    except Exception as e:
                        log.exception("re-encode failed: %s", p)
                        r["errors"].append(f"{Path(p).name}: {e}")
                    r["done"] += 1
                self.library.scan_videos()
                if sync_after:
                    for drive in list(self.ipods):
                        if not self.sync.progress["running"]:
                            self.run_sync(drive)
            finally:
                r["running"] = False
                r["current"] = ""

        threading.Thread(target=go, name="reconvert", daemon=True).start()
        return dict(r)

    # ------------------------------------------------------------------ metadata check + review
    def check_metadata(self, paths: list[str] | None = None, recheck: bool = False) -> dict:
        """Compare songs with the iTunes Store / LRCLIB in the background and queue every
        proposed change (missing cover/year/lyrics, wrong album or artist) for review.
        Without `paths`: every song not reviewed before (or changed since)."""
        r = self.review
        if r["running"]:
            raise RuntimeError("A metadata check is already running")
        if paths:
            want = set(paths)
            rows = [t for t in self.state.all_tracks() if t["path"] in want]
        elif recheck:
            rows = self.state.all_tracks()
        else:
            rows = self.state.unreviewed_tracks()
        queued = {p["path"] for p in r["items"] if p.get("kind") != "cleanup"}
        rows = [t for t in rows if t["path"] not in queued]
        r.update(running=True, done=0, total=len(rows), current="", step="", stop=False, checked=0, job="metadata")

        def go():
            from . import metadata
            try:
                for t in rows:
                    if r["stop"]:
                        break
                    r["current"] = f"{t['artist']} - {t['title']}"
                    try:
                        s = metadata.suggest(t["path"], progress=lambda m: r.update(step=m))
                        if s["changes"] or s["cover"] or s["lyrics"]:
                            r["next_id"] += 1
                            r["items"].append({"id": r["next_id"], "path": t["path"], **s})
                        else:
                            self.state.mark_reviewed(t["path"], "ok")
                    except Exception as e:
                        log.warning("metadata check failed for %s: %s", t["path"], e)
                    r["done"] += 1
                    r["checked"] += 1
                log.info("Metadata check: %d song(s) checked, %d to review", r["checked"], len(r["items"]))
            finally:
                r["running"] = False
                r["current"] = ""
                r["step"] = ""

        threading.Thread(target=go, name="metadata-check", daemon=True).start()
        return self.review_status()

    def cleanup_titles(self, paths: list[str] | None = None) -> dict:
        """Look for website clutter in song titles and artists ("Official Video", "[From ...]", "Artist - "
        in front of the title) and queue what it finds in the same review as the metadata check.
        Without `paths`: every song whose title hasn't been looked at yet."""
        from . import cleanup, config
        r = self.review
        if r["running"]:
            raise RuntimeError("A metadata check is already running")
        if paths:
            want = set(paths)
            rows = [t for t in self.state.all_tracks() if t["path"] in want]
        else:
            rows = self.state.untitled_checked_tracks()
        queued = {p["path"] for p in r["items"] if p.get("kind") == "cleanup"}
        rows = [t for t in rows if t["path"] not in queued]
        cfg = config.load()
        model = cleanup.pick_model() if cfg.get("cleanup_use_llm", True) else ""
        r.update(running=True, done=0, total=len(rows), current="", stop=False, checked=0, job="cleanup",
                 model=model, step="built-in rules" + (f" + {model}" if model else ""))

        def go():
            from . import metadata
            try:
                for t in rows:
                    if r["stop"]:
                        break
                    r["current"] = f"{t['artist']} - {t['title']}"
                    try:
                        s = cleanup.suggest(t["title"], t["artist"], model=model)
                        if s["changes"]:
                            info = metadata.read_info(t["path"])
                            cur = {k: info[k] for k in ("title", "artist", "album", "albumartist", "genre", "year",
                                                         "track", "track_total", "disc", "disc_total", "has_cover")}
                            cur["has_lyrics"] = bool(info["lyrics"])
                            r["next_id"] += 1
                            r["items"].append({"id": r["next_id"], "path": t["path"], "kind": "cleanup",
                                               "current": cur, "changes": s["changes"], "cover": None,
                                               "lyrics": None, "match": "", "note": s["note"]})
                        else:
                            self.state.mark_title_reviewed(t["path"], "ok")
                    except Exception as e:
                        log.warning("title cleanup failed for %s: %s", t["path"], e)
                    r["done"] += 1
                    r["checked"] += 1
                log.info("Title cleanup: %d song(s) checked, %d to review", r["checked"], len(r["items"]))
            finally:
                r["running"] = False
                r["current"] = ""

        threading.Thread(target=go, name="title-cleanup", daemon=True).start()
        return self.review_status()

    def review_status(self) -> dict:
        r = self.review
        return {k: r[k] for k in ("running", "done", "total", "current", "applied", "kept")} | {
            "pending": len(r["items"]), "job": r.get("job", "metadata"),
            "step": r.get("step", ""), "model": r.get("model", "")}

    def review_items(self) -> list[dict]:
        out = []
        for it in self.review["items"]:
            c = it["current"]
            out.append({"id": it["id"], "path": it["path"], "match": it["match"], "current": c,
                        "changes": {k: {"old": c.get(k), "new": v} for k, v in it["changes"].items()},
                        "cover": bool(it["cover"]), "lyrics": (it["lyrics"] or "")[:600],
                        "has_lyrics": bool(it["lyrics"]), "note": it.get("note", ""), "source": it.get("source", ""), "lyrics_source": it.get("lyrics_source", ""),
                        "kind": it.get("kind", "metadata")})
        return out

    def review_cover(self, item_id: int) -> bytes | None:
        it = next((i for i in self.review["items"] if i["id"] == item_id), None)
        return it and it["cover"]

    def review_decide(self, item_id: int, action: str, fields: list[str] | None = None) -> dict:
        """action 'change': write the proposed values (only `fields` if given; 'cover' and
        'lyrics' count as fields); 'keep': leave the file as it is. Either way the song is
        remembered as reviewed."""
        from pathlib import Path

        from . import metadata
        r = self.review
        it = next((i for i in r["items"] if i["id"] == item_id), None)
        if it is None:
            raise KeyError(item_id)
        p = Path(it["path"])
        if action == "change":
            take = set(fields) if fields is not None else set(it["changes"]) | {"cover", "lyrics"}
            upd = {k: v for k, v in it["changes"].items() if k in take}
            cover = it["cover"] if "cover" in take else None
            lyrics = it["lyrics"] if "lyrics" in take else None
            if (upd or cover or lyrics) and p.exists():
                if not metadata.write_tags(p, upd, cover=cover, lyrics=lyrics, only_missing=False):
                    raise RuntimeError(f"Couldn't write the tags of {p.name} (is it open in another program?)")
                info = metadata.read_info(p)
                st = p.stat()
                self.state.upsert_track(str(p), st.st_mtime, st.st_size, info,
                                        metadata.match_key(info["artist"], info["title"]), True)
                self.library.version += 1
                log.info("Updated %s - %s: %s", info["artist"], info["title"],
                         ", ".join(list(upd) + (["cover"] if cover else []) + (["lyrics"] if lyrics else [])))
            r["applied"] += 1
        else:
            r["kept"] += 1
        if it.get("kind") == "cleanup":
            self.state.mark_title_reviewed(str(p), action)
        else:
            self.state.mark_reviewed(str(p), action)
        r["items"].remove(it)
        return self.review_status()

    def edit_tracks(self, paths: list[str], fields: dict, lyrics: str | None = None,
                    cover: bytes | None = None) -> list[dict]:
        """Write hand-made metadata into library songs. Empty text/0 removes a tag; cover=b""
        removes the cover. The songs count as reviewed (the metadata check leaves them alone), and
        the next sync re-creates the copies already on an iPod."""
        from . import edits
        return edits.edit_tracks(self.state, self.library, paths, fields, lyrics, cover)

    # ------------------------------------------------------------------ playlists from links
    @staticmethod
    def song_keys(s: dict) -> list[str]:
        """Match keys under which a Downtify song may appear in the library."""
        import re

        from . import metadata
        artists = s.get("artists") or ([s["artist"]] if s.get("artist") else [])
        name = s.get("name") or ""
        base = re.sub(r"\s*[\(\[].*?[\)\]]", "", name)
        first = artists[0] if artists else ""
        return [metadata.match_key(first, name), metadata.match_key(first, base),
                metadata.match_key(", ".join(artists), name)]

    def follow_playlist(self, name: str, songs: list[dict]) -> int:
        """Make a PodBridge playlist from a pasted link's songs: it is created now with what the
        library already has, and filled in as the downloads finish. Returns the playlist id."""
        name = name.strip() or "Playlist"
        existing = next((p for p in self.state.playlists() if p["name"].lower() == name.lower()), None)
        pid = existing["id"] if existing else self.state.create_playlist(name)
        self.library.version += 1
        keys = [self.song_keys(s) for s in songs]

        def collect() -> list[str]:
            by_key = {t["key"]: t["path"] for t in self.state.all_tracks()}
            out = []
            for ks in keys:
                p = next((by_key[k] for k in ks if k in by_key), None)
                if p and p not in out:
                    out.append(p)
            return out

        def fill(paths):
            cur = self.state.playlist(pid)
            if not cur:
                return False                    # deleted meanwhile
            merged = cur["items"] + [p for p in paths if p not in cur["items"]]
            if merged != cur["items"]:
                self.state.update_playlist(pid, items=merged)
                self.library.version += 1
            return True

        def go():
            quiet_since = None                 # since when nothing is downloading
            deadline = time.time() + 3 * 3600
            while time.time() < deadline and not self._stop.is_set():
                try:
                    if not self.sync.progress["running"]:
                        self.library.scan()
                    found = collect()
                    if not fill(found):
                        return
                    busy = any(j["status"] in ("queued", "downloading") for j in self.downtify.queue())
                    quiet_since = None if busy else (quiet_since or time.time())
                    # done: everything is in, or the downloads ended and the last ones never showed up
                    if len(found) >= len(songs) or (quiet_since and time.time() - quiet_since > 90):
                        break
                except Exception:
                    log.exception("playlist follow failed")
                self._stop.wait(10)
            log.info("Playlist '%s': %d of %d song(s) in the library", name, len(collect()), len(songs))

        threading.Thread(target=go, name="follow-playlist", daemon=True).start()
        return pid

    # ------------------------------------------------------------------ deleting songs
    def delete_songs(self, paths: list[str]) -> dict:
        """Delete songs from the library (to the Recycle Bin) and, at the next sync, from the iPods
        they're on. Playlists lose them too."""
        from pathlib import Path

        lib = {t["path"].lower(): t["path"] for t in self.state.all_tracks()}
        paths = [lib[p.lower()] for p in paths if p.lower() in lib]
        if not paths:
            return {"deleted": 0, "failed": 0}
        # queue the iPod removal first: the sync matches by link, so it works once the file is gone
        linked = {}
        for row in self.state.q("SELECT path, device FROM links"):
            linked.setdefault(row["path"].lower(), set()).add(row["device"])
        for p in paths:
            for d in linked.get(p.lower(), ()):
                self.state.exclude(d, [p])
        failed = []
        for p in paths:
            if not recycle(Path(p)):
                failed.append(p)
        gone = [p for p in paths if not Path(p).exists()]
        self.state.remove_tracks(gone)
        self.state.drop_from_playlists(gone)
        dl_root = Path(config.downloads_dir())
        forget = []
        for p in gone:
            pp = Path(p)
            try:
                rel = pp.relative_to(dl_root).as_posix()
            except ValueError:
                rel = None
            if rel:      # a Downtify download: its lyrics file goes too, and Downtify has to forget it
                forget.append(rel)
                pp.with_suffix(".lrc").unlink(missing_ok=True)
                if not any(x.suffix.lower() not in (".jpg", ".jpeg", ".png") for x in pp.parent.iterdir()):
                    for x in pp.parent.iterdir():      # only the cover is left
                        x.unlink(missing_ok=True)
            _prune_empty_dirs(pp.parent, self.library.root)
        if forget:
            threading.Thread(target=self.downtify.forget_deleted, args=(forget,), name="downtify-forget",
                             daemon=True).start()
        self.library.version += 1
        self._wake.set()
        log.info("Deleted %d song(s) from the library%s", len(gone), f" ({len(failed)} failed)" if failed else "")
        return {"deleted": len(gone), "failed": len(failed)}

    def removed_songs(self) -> list[str]:
        """Library songs that were taken off an iPod (and aren't on any iPod now)."""
        gone = {e["path"].lower() for e in self.state.exclusions()}
        return [t["path"] for t in self.state.all_tracks() if t["path"].lower() in gone]

    def eject(self, drive: str) -> bool:
        if self.sync.progress["running"]:
            raise RuntimeError("Wait for the sync to finish before ejecting.")
        self.eject_armed.pop(drive, None)
        ok = devices.eject(drive)
        if ok:
            self.ipods.pop(drive, None)
            self._synced_drives.discard(drive)
            log.info("Ejected %s — safe to unplug", drive)
        return ok
