"""App core: owns state, library, Downtify and the background watcher loop."""
from __future__ import annotations

import collections
import logging
import threading
import time

from . import config, devices
from .downtify import Downtify
from .library import Library
from .state import State
from .sync import SyncEngine

log = logging.getLogger("podbridge.core")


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
        self.library = Library(self.state)
        self.sync = SyncEngine(self.state, self.library)
        self.downtify = Downtify()
        from .videojobs import VideoJobs

        def _video_done():
            # index the new video right away so a plugged-in iPod gets it without waiting
            threading.Thread(target=self._rescan_now, daemon=True).start()

        self.videos = VideoJobs(known_sources=self.state.video_sources, on_done=_video_done)
        self.ipods: dict[str, devices.IPodInfo] = {}   # drive -> info
        self._synced_drives: set[str] = set()          # drives auto-synced since they were plugged in
        self._lib_version_at_sync: dict[str, int] = {}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self.review = {"running": False, "done": 0, "total": 0, "current": "", "stop": False, "checked": 0,
                       "items": [], "next_id": 0, "applied": 0, "kept": 0}
        self._seen_version, self._seen_at = -1, 0.0

    # ------------------------------------------------------------------ lifecycle
    def start(self):
        threading.Thread(target=self.downtify.start, name="downtify", daemon=True).start()
        threading.Thread(target=self._device_loop, name="devices", daemon=True).start()
        threading.Thread(target=self._library_loop, name="library", daemon=True).start()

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
                cfg = config.load()
                # wait until the library has been quiet for a few seconds (e.g. while you
                # edit a playlist) so one sync carries all of it
                if self.library.version != self._seen_version:
                    self._seen_version, self._seen_at = self.library.version, time.time()
                settled = time.time() - self._seen_at > 6
                for d, info in list(self.ipods.items()):
                    if not cfg["auto_sync"] or self.sync.progress["running"]:
                        continue
                    first_time = d not in self._synced_drives
                    lib_changed = settled and self._lib_version_at_sync.get(d, -1) != self.library.version
                    if first_time or lib_changed:
                        self._synced_drives.add(d)
                        self._lib_version_at_sync[d] = self.library.version
                        self.run_sync(d)
            except Exception:
                log.exception("device loop error")
            self._wake.wait(2)
            self._wake.clear()

    def _library_loop(self):
        """Rescan the library every 20 s, so new downloads get picked up (and pushed
        right away if an iPod is plugged in)."""
        while not self._stop.is_set():
            try:
                if not self.sync.progress["running"]:
                    res = self.library.scan()
                    if res["added"]:
                        self._wake.set()
            except Exception:
                log.exception("library scan error")
            self._stop.wait(20)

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
            res =self.sync.sync(info)
            self._lib_version_at_sync[drive] = self.library.version
            try:
                import shutil
                u = shutil.disk_usage(drive)
                info.free_bytes, info.total_bytes = u.free, u.total
            except OSError:
                pass
            return res

        threading.Thread(target=go, name="sync", daemon=True).start()

    # ------------------------------------------------------------------ metadata check + review
    def check_metadata(self, paths: list[str] | None = None) -> dict:
        """Compare songs with the iTunes Store / LRCLIB in the background and queue every
        proposed change (missing cover/year/lyrics, wrong album or artist) for review.
        Without `paths`: every song not reviewed before (or changed since)."""
        r = self.review
        if r["running"]:
            raise RuntimeError("A metadata check is already running")
        if paths:
            want = set(paths)
            rows = [t for t in self.state.all_tracks() if t["path"] in want]
        else:
            rows = self.state.unreviewed_tracks()
        queued = {p["path"] for p in r["items"]}
        rows = [t for t in rows if t["path"] not in queued]
        r.update(running=True, done=0, total=len(rows), current="", stop=False, checked=0)

        def go():
            from . import metadata
            try:
                for t in rows:
                    if r["stop"]:
                        break
                    r["current"] = f"{t['artist']} - {t['title']}"
                    try:
                        s = metadata.suggest(t["path"])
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

        threading.Thread(target=go, name="metadata-check", daemon=True).start()
        return self.review_status()

    def review_status(self) -> dict:
        r = self.review
        return {k: r[k] for k in ("running", "done", "total", "current", "applied", "kept")} | {
            "pending": len(r["items"])}

    def review_items(self) -> list[dict]:
        out = []
        for it in self.review["items"]:
            c = it["current"]
            out.append({"id": it["id"], "path": it["path"], "match": it["match"], "current": c,
                        "changes": {k: {"old": c.get(k), "new": v} for k, v in it["changes"].items()},
                        "cover": bool(it["cover"]), "lyrics": (it["lyrics"] or "")[:600],
                        "has_lyrics": bool(it["lyrics"])})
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
        self.state.mark_reviewed(str(p), action)
        r["items"].remove(it)
        return self.review_status()

    def edit_tracks(self, paths: list[str], fields: dict, lyrics: str | None = None,
                    cover: bytes | None = None) -> list[dict]:
        """Write hand-made metadata into library songs. Empty text/0 removes a tag; cover=b""
        removes the cover. The songs count as reviewed (the metadata check leaves them alone), and
        the next sync re-creates the copies already on an iPod."""
        from pathlib import Path

        from . import metadata
        clean = {}
        for k, v in fields.items():
            if k not in metadata.FIELDS:
                continue
            if k in ("year", "track", "track_total", "disc", "disc_total"):
                try:
                    v = int(str(v).strip() or 0)
                except ValueError:
                    raise RuntimeError(f"“{v}” isn't a number ({k.replace('_', ' ')})")
                if v < 0 or v > 9999:
                    raise RuntimeError(f"{k.replace('_', ' ')} is out of range")
            else:
                v = str(v).strip()
            clean[k] = v
        out = []
        for p in map(Path, paths):
            if not p.exists():
                raise RuntimeError(f"{p.name} no longer exists")
            if not metadata.write_tags(p, clean, cover=cover, lyrics=lyrics, only_missing=False, allow_empty=True):
                if clean or cover is not None or lyrics is not None:
                    raise RuntimeError(f"Couldn't write the tags of {p.name} (is it open in another program?)")
            info = metadata.read_info(p)
            st = p.stat()
            self.state.upsert_track(str(p), st.st_mtime, st.st_size, info,
                                    metadata.match_key(info["artist"], info["title"]), True)
            self.state.mark_reviewed(str(p), "manual")
            out.append(info)
            log.info("Edited %s - %s: %s", info["artist"], info["title"],
                     ", ".join(list(clean) + (["cover"] if cover is not None else [])
                               + (["lyrics"] if lyrics is not None else [])))
        self.library.version += 1
        return out

    def eject(self, drive: str) -> bool:
        if self.sync.progress["running"]:
            raise RuntimeError("Wait for the sync to finish before ejecting.")
        ok = devices.eject(drive)
        if ok:
            self.ipods.pop(drive, None)
            self._synced_drives.discard(drive)
            log.info("Ejected %s — safe to unplug", drive)
        return ok
