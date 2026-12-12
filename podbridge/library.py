"""The local music library: a folder tree, indexed into the state DB."""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

from . import config, metadata
from .state import State

log = logging.getLogger("podbridge.library")

# Files still being written (Downtify staging, partial copies) are skipped until stable.
_SETTLE_SECONDS = 5


class Library:
    """One library: a folder of music, videos and audiobooks. Every iPod uses one (see state.libraries)."""

    def __init__(self, state: State, lib_id: int = 1):
        self.state = state
        self.lib_id = lib_id
        self._lock = threading.Lock()
        self.version = 0          # bumps whenever the set of tracks changes

    @property
    def root(self) -> Path:
        return config.library_dir_of(self.lib_id)

    def _iter_files(self):
        for dirpath, dirnames, filenames in os.walk(self.root):
            # <library>/Videos and /Audiobooks are indexed separately, not as songs
            dirnames[:] = [d for d in dirnames if not d.startswith(".")
                           and not (Path(dirpath) == self.root and d.lower() in ("videos", "audiobooks", "apps"))]
            for fn in filenames:
                if Path(fn).suffix.lower() in metadata.AUDIO_EXTS and not fn.startswith("."):
                    yield Path(dirpath) / fn

    @staticmethod
    def video_key(info: dict) -> str:
        return f"video|{info['kind']}|{metadata.norm(info.get('show') or '')}|{metadata.norm(info['title'])}"

    def scan_videos(self) -> dict:
        """Index the converted videos in <library>/Videos (*.m4v)."""
        with config.use_library(self.lib_id):
            return self._scan_videos()

    def _scan_videos(self) -> dict:
        from . import video

        root = config.videos_dir()
        known = {v["path"]: v for v in self.state.all_videos()}
        seen, added, now = set(), 0, time.time()
        for p in root.rglob("*" + video.VIDEO_EXT):
            if p.name.startswith(".") or ".part" in p.name:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if now - st.st_mtime < _SETTLE_SECONDS:
                continue
            sp = str(p)
            seen.add(sp)
            k = known.get(sp)
            if k and abs((k["mtime"] or 0) - st.st_mtime) < 0.001 and k["size"] == st.st_size:
                continue
            try:
                info = video.read_tags(p)
            except Exception as e:
                log.warning("skipping video %s: %s", p, e)
                continue
            self.state.upsert_video(sp, st.st_mtime, st.st_size, info, self.video_key(info))
            if not k:
                added += 1
                log.info("library: added video %s", info["title"])
        gone = [p for p in known if p not in seen and not Path(p).exists()]
        if gone:
            self.state.remove_videos(gone)
        return {"added": added, "removed": len(gone), "changed": 0}

    def scan(self, *, enrich: bool | None = None) -> dict:
        """Index new/changed files, drop removed ones. Returns counts."""
        with config.use_library(self.lib_id):
            return self._scan(enrich)

    def _scan(self, enrich: bool | None) -> dict:
        if enrich is None:
            enrich = config.load()["fetch_missing_metadata"]
        with self._lock:
            known = {t["path"]: t for t in self.state.all_tracks()}
            seen = set()
            added = changed = 0
            now = time.time()
            for p in self._iter_files():
                sp = str(p)
                try:
                    st = p.stat()
                except OSError:
                    continue
                if now - st.st_mtime < _SETTLE_SECONDS:
                    continue  # still being written
                seen.add(sp)
                k = known.get(sp)
                if k and abs((k["mtime"] or 0) - st.st_mtime) < 0.001 and k["size"] == st.st_size \
                        and (k["enriched"] or not enrich):
                    continue
                try:
                    info = metadata.enrich(p, online=True) if enrich else metadata.read_info(p)
                    st = p.stat()  # enrich may have rewritten tags
                except Exception as e:
                    log.warning("skipping %s: %s", p, e)
                    continue
                self.state.upsert_track(sp, st.st_mtime, st.st_size, info,
                                        metadata.match_key(info["artist"], info["title"]), enrich)
                if k:
                    changed += 1
                else:
                    added += 1
                    log.info("library: added %s - %s", info["artist"], info["title"])
            gone = [p for p in known if p not in seen and not Path(p).exists()]
            if gone:
                self.state.remove_tracks(gone)
            try:
                vres = self.scan_videos()
            except Exception:
                log.exception("video scan failed")
                vres = {"added": 0, "removed": 0}
            try:
                bres = self.scan_audiobooks()
            except Exception:
                log.exception("audiobook scan failed")
                bres = {"added": 0, "removed": 0}
            extra_add, extra_rm = vres["added"] + bres["added"], vres["removed"] + bres["removed"]
            if added or gone or changed or extra_add or extra_rm:
                self.version += 1
            return {"added": added + extra_add, "changed": changed, "removed": len(gone) + extra_rm}

    # ------------------------------------------------------------------ audiobooks
    BOOK_EXTS = {".mp3", ".m4a", ".m4b", ".aac", ".flac", ".ogg", ".opus", ".wav"}

    @staticmethod
    def book_key(info: dict) -> str:
        return f"book|{metadata.norm(info.get('author') or '')}|{metadata.norm(info['title'])}"

    @staticmethod
    def read_book(p: Path) -> dict:
        """A book's title is its album tag when there is one (single-file books often carry a
        chapter or part name as the song title), the author its album artist or artist."""
        i = metadata.read_info(p)
        return {"title": i["album"] or i["title"] or p.stem, "author": i["albumartist"] or i["artist"],
                "year": i["year"], "duration_ms": i["duration_ms"], "has_cover": i["has_cover"],
                "genre": i["genre"]}

    def scan_audiobooks(self) -> dict:
        with config.use_library(self.lib_id):
            return self._scan_audiobooks()

    def _scan_audiobooks(self) -> dict:
        root = config.audiobooks_dir()
        known = {b["path"]: b for b in self.state.all_audiobooks()}
        seen, added, now = set(), 0, time.time()
        for p in root.rglob("*"):
            if p.suffix.lower() not in self.BOOK_EXTS or p.name.startswith(".") or ".part" in p.name:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if now - st.st_mtime < _SETTLE_SECONDS:
                continue
            sp = str(p)
            seen.add(sp)
            k = known.get(sp)
            if k and abs((k["mtime"] or 0) - st.st_mtime) < 0.001 and k["size"] == st.st_size:
                continue
            info = self.read_book(p)
            self.state.upsert_audiobook(sp, st.st_mtime, st.st_size, info, self.book_key(info))
            if not k:
                added += 1
                log.info("library: added audiobook %s", info["title"])
        gone = [p for p in known if p not in seen and not Path(p).exists()]
        if gone:
            self.state.remove_audiobooks(gone)
        return {"added": added, "removed": len(gone)}

    def audiobooks(self) -> list[dict]:
        with config.use_library(self.lib_id):
            return self.state.all_audiobooks()

    def save_audiobook(self, tmp: Path, filename: str, title: str = "", author: str = "") -> Path:
        """Move an uploaded file into <library>/Audiobooks/<author>/<title>.<ext>, writing the
        title/author given in the upload form into its tags."""
        with config.use_library(self.lib_id):
            return self._save_audiobook(tmp, filename, title, author)

    def _save_audiobook(self, tmp: Path, filename: str, title: str, author: str) -> Path:
        from .video import safe_name, unique_path

        ext = Path(filename).suffix.lower()
        if ext not in self.BOOK_EXTS:
            raise ValueError(f"{ext or 'this file type'} isn't supported; use "
                             + ", ".join(sorted(self.BOOK_EXTS)))
        staged = tmp.with_suffix(ext)
        tmp.replace(staged)
        try:
            cur = self.read_book(staged)
            tagged = cur["title"] if cur["title"] != staged.stem else Path(filename).stem
            title = title.strip() or tagged
            author = author.strip() or cur["author"]
            if ext in (".mp3", ".m4a", ".m4b", ".aac", ".flac", ".ogg", ".opus"):
                metadata.write_tags(staged, {"album": title, "albumartist": author, "artist": author,
                                             "genre": cur["genre"] or "Audiobook"}, only_missing=False)
                if not metadata.read_info(staged)["title"]:
                    metadata.write_tags(staged, {"title": title}, only_missing=False)
            d = config.audiobooks_dir() / safe_name(author, "Unknown Author")
            d.mkdir(parents=True, exist_ok=True)
            dest = unique_path(d / f"{safe_name(title, 'Audiobook')}{ext}")
            staged.replace(dest)
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
        t0 = time.time() - 60
        os.utime(dest, (t0, t0))
        st = dest.stat()
        info = self.read_book(dest)
        self.state.upsert_audiobook(str(dest), st.st_mtime, st.st_size, info, self.book_key(info))
        self.version += 1
        log.info("library: uploaded audiobook %s by %s", info["title"], info["author"] or "unknown author")
        return dest

    def tracks(self) -> list[dict]:
        with config.use_library(self.lib_id):
            return self.state.all_tracks()

    def videos(self) -> list[dict]:
        with config.use_library(self.lib_id):
            return self.state.all_videos()
