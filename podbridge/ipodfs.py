"""Run the sync engine against an iPod that is reached through a remote file API (Android USB).

* RemoteFS      what the platform has to provide (list, read, write, delete ... by iPod-relative path).
* LocalRemoteFS the same on a normal folder (used by the desktop tests).
* Stage         a local working copy of the iPod's database area. The engine runs on it exactly as
                it does on a drive letter; afterwards push() writes only what changed back to the
                iPod, music/video files first, database files last, so an interrupted sync can
                never leave the iPod's database pointing at files that are not there.

What lives in the stage:
  iPod_Control/iTunes   copied in full (database, iTunesCDB, plists)
  iPod_Control/Artwork  copied in full (ArtworkDB, .ithmb thumbnails)
  iPod_Control/Device   copied in full (SysInfo)
  iPod_Control/Music    empty placeholder files with the same names, so the engine sees which
                        files exist; a placeholder is filled in only when the engine reads it
                        (copying a song off the iPod).
Paths are always posix and relative to the iPod root, e.g. "iPod_Control/Music/F00/ABCD.mp3".
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import time
from pathlib import Path

from . import fsx

log = logging.getLogger("podbridge.ipodfs")

COPY_DOWN = ("iPod_Control/iTunes", "iPod_Control/Artwork", "iPod_Control/Device")
PLACEHOLDER_TREES = ("iPod_Control/Music",)
SKIP_DOWNLOAD = {"iTunesControl"}            # 20 MB Apple blob the engine never touches
# push order: media first, then thumbnails, then the databases (what makes the new media visible)
_LAST = ("iTunesCDB", "Locations.itdb.cbk")


class RemoteFS:
    """Interface. All paths are iPod-relative posix strings."""

    def listdir(self, path: str) -> list[tuple[str, bool, int]]:           # (name, is_dir, size)
        raise NotImplementedError

    def read_to(self, path: str, local: Path) -> None:
        raise NotImplementedError

    def write_from(self, local: Path, path: str) -> None:                  # create or replace
        raise NotImplementedError

    def delete(self, path: str) -> None:
        raise NotImplementedError

    def mkdirs(self, path: str) -> None:
        raise NotImplementedError

    def usage(self) -> tuple[int, int]:                                    # (total, free) bytes
        raise NotImplementedError

    def flush(self) -> None:
        pass


class LocalRemoteFS(RemoteFS):
    """A folder pretending to be the iPod (tests, or an iPod copied to disk)."""

    def __init__(self, root):
        self.root = Path(root)

    def _p(self, path: str) -> Path:
        return self.root / path

    def listdir(self, path):
        p = self._p(path)
        if not p.is_dir():
            return []
        return [(c.name, c.is_dir(), 0 if c.is_dir() else c.stat().st_size) for c in sorted(p.iterdir())]

    def read_to(self, path, local):
        local.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self._p(path), local)

    def write_from(self, local, path):
        dst = self._p(path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, dst)

    def delete(self, path):
        p = self._p(path)
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink(missing_ok=True)

    def mkdirs(self, path):
        self._p(path).mkdir(parents=True, exist_ok=True)

    def usage(self):
        u = shutil.disk_usage(self.root)
        return u.total, u.free


def _sha1(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Stage:
    def __init__(self, remote: RemoteFS, root, progress=None):
        self.remote = remote
        self.root = Path(root)
        self.progress = progress or (lambda *a, **k: None)
        self.manifest: dict[str, tuple] = {}     # rel -> ("file", size, sha1) | ("placeholder", size)
        self._usage: tuple[int, int] | None = None
        self.stats = {"downloaded": 0, "uploaded": 0, "deleted": 0, "bytes_up": 0}

    # ------------------------------------------------------------------ helpers
    def local(self, rel: str) -> Path:
        return self.root / rel

    def _walk_remote(self, rel: str):
        """Yield (rel, size) for every file below rel."""
        for name, is_dir, size in self.remote.listdir(rel):
            child = f"{rel}/{name}"
            if is_dir:
                yield from self._walk_remote(child)
            else:
                yield child, size

    # ------------------------------------------------------------------ pull
    def pull(self) -> None:
        if self.root.exists():
            shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir(parents=True)
        self.manifest.clear()
        self._usage = self.remote.usage()
        self.progress("Reading the iPod's database", 0, 0, "")
        files: list[tuple[str, int]] = []
        for tree in COPY_DOWN:
            files += [f for f in self._walk_remote(tree) if Path(f[0]).name not in SKIP_DOWNLOAD]
        total = sum(s for _, s in files) or 1
        done = 0
        for rel, size in files:
            self.progress("Reading the iPod's database", done, total, Path(rel).name)
            dst = self.local(rel)
            self.remote.read_to(rel, dst)
            self.manifest[rel] = ("file", dst.stat().st_size, _sha1(dst))
            done += size
            self.stats["downloaded"] += 1
        for tree in PLACEHOLDER_TREES:
            (self.root / tree).mkdir(parents=True, exist_ok=True)
            for rel, size in self._walk_remote(tree):
                p = self.local(rel)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
                self.manifest[rel] = ("placeholder", size)
        # the engine's "is there free space" question gets the iPod's answer
        fsx.set_hooks(materialize=self.materialize, disk_usage=self._disk_usage)
        log.info("stage ready: %d database files, %d music files on the iPod",
                 sum(1 for v in self.manifest.values() if v[0] == "file"),
                 sum(1 for v in self.manifest.values() if v[0] == "placeholder"))

    def _disk_usage(self, _path):
        from collections import namedtuple
        total, free = self._usage or self.remote.usage()
        return namedtuple("usage", "total used free")(total, total - free, free)

    def materialize(self, path: Path) -> None:
        """Fill in a placeholder with the real file from the iPod."""
        try:
            rel = Path(path).relative_to(self.root).as_posix()
        except ValueError:
            return
        m = self.manifest.get(rel)
        if m and m[0] == "placeholder" and self.local(rel).stat().st_size == 0 and m[1] > 0:
            # keep only one song's worth of the iPod's music in the stage at a time
            last = getattr(self, "_last", None)
            if last is not None and last != rel and self.local(last).exists():
                open(self.local(last), "wb").close()
            self.remote.read_to(rel, self.local(rel))
            self._last = rel

    # ------------------------------------------------------------------ push
    def plan(self) -> dict:
        """What push() would do: new/changed files and deletions."""
        up, gone = [], []
        seen = set()
        for p in sorted(self.root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(self.root).as_posix()
            seen.add(rel)
            m = self.manifest.get(rel)
            if m is None:
                up.append(rel)
            elif m[0] == "file":
                st = p.stat()
                if st.st_size != m[1] or _sha1(p) != m[2]:
                    up.append(rel)
            # placeholders (filled or not) are the iPod's own files: never re-uploaded
        for rel, m in self.manifest.items():
            if rel not in seen:
                gone.append(rel)

        def order(rel: str):
            name = Path(rel).name
            if rel.startswith("iPod_Control/Music/"):
                return (0, rel)
            if rel.startswith("iPod_Control/Artwork/"):
                return (1, rel)
            if name in _LAST:
                return (3, rel)
            return (2, rel)
        up.sort(key=order)
        return {"upload": up, "delete": gone,
                "bytes": sum(self.local(r).stat().st_size for r in up)}

    def push(self) -> dict:
        plan = self.plan()
        if not plan["upload"] and not plan["delete"]:
            return {"uploaded": 0, "deleted": 0, "bytes": 0}
        total_free = (self._usage or self.remote.usage())[1]
        if plan["bytes"] > total_free - (2 << 20):
            raise RuntimeError(f"the iPod doesn't have room: needs {plan['bytes'] >> 20} MB, "
                               f"{total_free >> 20} MB free")
        done_b, total_b = 0, max(plan["bytes"], 1)
        made: set[str] = set()
        for rel in plan["upload"]:
            parent = rel.rsplit("/", 1)[0]
            if parent not in made:
                self.remote.mkdirs(parent)
                made.add(parent)
            p = self.local(rel)
            self.progress("Writing to the iPod", done_b, total_b, p.name)
            self.remote.write_from(p, rel)
            done_b += p.stat().st_size
            self.stats["uploaded"] += 1
        self.remote.flush()
        # only after the new database is in place do the old files go
        for rel in plan["delete"]:
            self.progress("Removing old files from the iPod", done_b, total_b, Path(rel).name)
            self.remote.delete(rel)
            self.stats["deleted"] += 1
        self.remote.flush()
        return {"uploaded": len(plan["upload"]), "deleted": len(plan["delete"]), "bytes": plan["bytes"]}

    def close(self) -> None:
        fsx.set_hooks()
        shutil.rmtree(self.root, ignore_errors=True)
