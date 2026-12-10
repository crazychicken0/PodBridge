"""Mirror the PodBridge music library into a folder that a Jellyfin music library watches.

Jellyfin's API can't upload music files, so the mirror works in two halves: files are
copied into the folder (a local folder, or a network share / mapped drive that the
Jellyfin server reads), then the API is told to rescan so the songs show up at once.
Only files PodBridge itself put there are ever removed (tracked in the jf_mirror table).
"""
from __future__ import annotations

import logging
import os
import re
import shutil
from pathlib import Path

log = logging.getLogger("podbridge.jfmirror")

_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _clean(s: str, fallback: str) -> str:
    s = _BAD.sub("_", (s or "").strip()).strip(" .")
    return (s or fallback)[:120]


def dest_for(root: Path, t: dict) -> Path:
    """Artist/Album/<disc->NN Title.ext, the layout Jellyfin matches best."""
    artist = _clean(t.get("albumartist") or t.get("artist"), "Unknown Artist")
    album = _clean(t.get("album"), "Unknown Album")
    title = _clean(t.get("title") or Path(t["path"]).stem, "Untitled")
    n = int(t.get("track") or 0)
    d = int(t.get("disc") or 0)
    prefix = (f"{d}-" if d > 1 else "") + (f"{n:02d} " if n else "")
    ext = "." + (t.get("ext") or Path(t["path"]).suffix.lstrip(".") or "mp3").lstrip(".").lower()
    return root / artist / album / f"{prefix}{title}{ext}"


def check_folder(folder: str, library: Path) -> Path:
    """Validate the mirror folder; returns it as a Path or raises ValueError."""
    if not folder.strip():
        raise ValueError("Choose the folder your Jellyfin music library reads from.")
    root = Path(folder.strip())
    try:
        root_r, lib_r = root.resolve(), library.resolve()
    except OSError as e:
        raise ValueError(f"Can't use that folder: {e}")
    if root_r == lib_r or lib_r in root_r.parents or root_r in lib_r.parents:
        raise ValueError("The Jellyfin folder can't be the PodBridge library or inside it (or contain it).")
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / ".podbridge-write-test"
        probe.write_text("ok")
        probe.unlink()
    except OSError as e:
        raise ValueError(f"Can't write to {root}: {e}")
    return root


def _prune(d: Path, stop: Path) -> None:
    while d != stop and stop in d.parents:
        try:
            os.rmdir(d)
        except OSError:
            return
        d = d.parent


def mirror(state, tracks: list[dict], root: Path, progress=None, cancel=None) -> dict:
    """Make `root` match `tracks`. Returns {copied, removed, kept, errors:[...]}."""
    rows = {r["src"]: r for r in state.q("SELECT * FROM jf_mirror")}
    wanted: dict[str, Path] = {}
    used: set[str] = set()
    for t in tracks:
        d = dest_for(root, t)
        base, i = d, 2
        while str(d).lower() in used:               # two songs with the same name: keep both
            d = base.with_name(f"{base.stem} ({i}){base.suffix}")
            i += 1
        used.add(str(d).lower())
        wanted[t["path"]] = d

    res = {"copied": 0, "removed": 0, "kept": 0, "errors": []}
    total = len(wanted)
    for n, t in enumerate(tracks, 1):
        if cancel and cancel():
            break
        if progress:
            progress(n, total, t.get("title") or "")
        src, dst = Path(t["path"]), wanted[t["path"]]
        row = rows.get(t["path"])
        try:
            st = src.stat()
            if row and Path(row["dest"]) != dst and Path(row["dest"]).exists():
                Path(row["dest"]).unlink()           # tags changed, so it moves to a new name
                _prune(Path(row["dest"]).parent, root)
                row = None
            if row and row["size"] == st.st_size and abs(row["mtime"] - st.st_mtime) < 1 and dst.exists():
                res["kept"] += 1
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".part")
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)
            state.x("INSERT OR REPLACE INTO jf_mirror (src,dest,size,mtime) VALUES (?,?,?,?)",
                    (t["path"], str(dst), st.st_size, st.st_mtime))
            res["copied"] += 1
        except OSError as e:
            log.warning("mirror: %s: %s", src, e)
            res["errors"].append(f"{src.name}: {e}")

    if not (cancel and cancel()):
        for src, row in rows.items():                # songs gone from the library
            if src in wanted:
                continue
            p = Path(row["dest"])
            try:
                if root in p.parents and p.exists():
                    p.unlink()
                    _prune(p.parent, root)
                state.x("DELETE FROM jf_mirror WHERE src=?", (src,))
                res["removed"] += 1
            except OSError as e:
                res["errors"].append(f"{p.name}: {e}")
    return res
