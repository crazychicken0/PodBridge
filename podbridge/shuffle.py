"""iPod shuffle (1st generation, iTunesSD) sync.

The 1st-gen shuffle has no real database: iTunesSD is a flat list of file paths, played in order
(or shuffled). So a sync here is a one-way mirror: the library's songs that fit are copied to
iPod_Control/Music/Fxx and iTunesSD is rewritten to list them. It only touches files PodBridge put
there itself (tracked in the links table), and backs up iTunes/ first.

iTunesSD layout (all numbers big-endian, 3 bytes wide):
  header, 18 bytes:  song count | 01 06 00 | header size (18) | 9 zero bytes
  entry, 558 bytes:  size (558) | 5A A5 01 | start | 0 | 0 | stop | 0 | 0 | volume (0x64) |
                     file type (1 mp3, 2 aac, 4 wav) | 00 02 00 | path (261 UTF-16LE chars) |
                     in-shuffle flag | bookmark flag | 0
"""
from __future__ import annotations

import logging
import os
import shutil
import tempfile
from pathlib import Path

from . import config
from .devices import IPodInfo
from .ipod import backup_device_db, transcode_to_mp3

log = logging.getLogger("podbridge.shuffle")

NATIVE = {".mp3": 1, ".m4a": 2, ".aac": 2, ".m4b": 2, ".wav": 4}
ENTRY_SIZE = 558
FOLDERS = 20          # F00 .. F19
MARGIN = 8 * 1024 * 1024


def _u24(n: int) -> bytes:
    return int(n).to_bytes(3, "big")


def build_itunessd(entries: list[tuple[str, int]]) -> bytes:
    """entries: (path on the iPod such as '/iPod_Control/Music/F00/PB00001.mp3', file type)."""
    out = bytearray(_u24(len(entries)) + bytes([0x01, 0x06, 0x00]) + _u24(18) + bytes(9))
    for path, ftype in entries:
        e = bytearray()
        e += _u24(ENTRY_SIZE) + bytes([0x5A, 0xA5, 0x01])
        e += _u24(0) * 2 + _u24(0) + _u24(0) + _u24(0) + _u24(0)      # start, unk, unk, stop, unk, unk
        e += _u24(0x64) + _u24(ftype) + bytes([0x00, 0x02, 0x00])
        name = path.encode("utf-16-le")[:522]
        e += name + bytes(522 - len(name))
        e += bytes([1, 0, 0])
        assert len(e) == ENTRY_SIZE, len(e)
        out += e
    return bytes(out)


def read_itunessd(p: Path) -> list[str]:
    try:
        b = p.read_bytes()
    except OSError:
        return []
    n = int.from_bytes(b[0:3], "big")
    out = []
    for i in range(n):
        o = 18 + i * ENTRY_SIZE
        if o + ENTRY_SIZE > len(b):
            break
        out.append(b[o + 33:o + 33 + 522].decode("utf-16-le", "ignore").rstrip("\x00"))
    return out


def sync(engine, dev: IPodInfo) -> dict:
    """Mirror the library onto the shuffle. `engine` is the SyncEngine (for state, library, progress)."""
    st, lib, p = engine.state, engine.library, engine._p
    result = {"device": dev.name, "pushed": 0, "pulled": 0, "linked": 0, "removed": 0, "skipped": 0,
              "errors": []}
    root = Path(dev.drive)
    music = dev.control / "Music"
    sd = dev.control / "iTunes" / "iTunesSD"
    cfg = config.load()

    p(phase="Scanning library")
    lib.scan()
    tracks = lib.tracks()
    excluded = {os.path.normcase(os.path.normpath(e["path"])) for e in st.exclusions(dev.serial)}
    links = {l["path"]: l for l in st.links(dev.serial)}            # library path -> link (ipod_id = path on iPod)
    p(phase="Planning")

    budget = shutil.disk_usage(root).free - MARGIN
    for l in links.values():                                       # files we already put there count as free
        f = root / l["ipod_id"].lstrip("/\\")
        if f.exists():
            budget += f.stat().st_size
    wanted: list[dict] = []
    skipped = 0
    for t in tracks:
        if os.path.normcase(os.path.normpath(t["path"])) in excluded:
            continue
        src = Path(t["path"])
        try:
            size = src.stat().st_size
        except OSError:
            continue
        if src.suffix.lower() not in NATIVE:
            size = int(size * 0.5)                                 # rough: lossless/ogg become mp3
        if size > budget:
            skipped += 1
            continue
        budget -= size
        wanted.append(t)
    result["skipped"] = skipped
    wanted_paths = {t["path"] for t in wanted}

    backup_device_db(dev)
    # ---- remove what is no longer wanted
    for path, l in list(links.items()):
        if path not in wanted_paths:
            f = root / l["ipod_id"].lstrip("/\\")
            try:
                f.unlink(missing_ok=True)
                result["removed"] += 1
            except OSError as e:
                result["errors"].append(f"remove {f.name}: {e}")
            st.unlink_ipod_ids(dev.serial, [l["ipod_id"]])
            del links[path]

    # ---- copy new / changed songs
    used = {Path(l["ipod_id"]).name.upper() for l in links.values()}
    counter = 0

    def new_name(ext: str) -> str:
        nonlocal counter
        while True:
            counter += 1
            n = f"PB{counter:05d}{ext}"
            if n.upper() not in used:
                used.add(n.upper())
                return n

    todo = [t for t in wanted if t["path"] not in links
            or links[t["path"]].get("sig") != engine._sig(t["path"])]
    p(phase="Copying songs", done=0, total=len(todo))
    for i, t in enumerate(todo):
        p(done=i, current=f"{t.get('artist', '')} - {t.get('title', '')}")
        src = Path(t["path"])
        old = links.get(t["path"])
        tmp = None
        try:
            if src.suffix.lower() in NATIVE:
                ext, data = src.suffix.lower(), src
            else:
                tmp = Path(tempfile.mkdtemp(prefix="pbshuf")) / "t.mp3"
                transcode_to_mp3(src, tmp, cfg.get("shuffle_bitrate", "192k"))
                ext, data = ".mp3", tmp
            if old:
                (root / old["ipod_id"].lstrip("/\\")).unlink(missing_ok=True)
                st.unlink_ipod_ids(dev.serial, [old["ipod_id"]])
            name = new_name(ext)
            folder = f"F{(len(links) + i) % FOLDERS:02d}"
            (music / folder).mkdir(parents=True, exist_ok=True)
            shutil.copyfile(data, music / folder / name)
            ipod_path = f"/iPod_Control/Music/{folder}/{name}"
            st.link(dev.serial, ipod_path, t["path"], t["key"], engine._sig(t["path"]))
            result["pushed"] += 1
        except Exception as e:
            log.exception("copy failed: %s", src)
            result["errors"].append(f"{src.name}: {e}")
        finally:
            if tmp:
                shutil.rmtree(tmp.parent, ignore_errors=True)

    # ---- rewrite iTunesSD in library order
    p(phase="Writing iPod database")
    links = {l["path"]: l for l in st.links(dev.serial)}
    entries = []
    for t in wanted:
        l = links.get(t["path"])
        if not l:
            continue
        ext = Path(l["ipod_id"]).suffix.lower()
        entries.append((l["ipod_id"], NATIVE.get(ext, 1)))
    sd.parent.mkdir(parents=True, exist_ok=True)
    sd.write_bytes(build_itunessd(entries))
    for stale in ("iTunesPState", "iTunesStats"):                  # play position / counts refer to the old list
        try:
            (dev.control / "iTunes" / stale).unlink(missing_ok=True)
        except OSError:
            pass
    result["linked"] = len(entries)
    log.info("%s: %d songs on the shuffle (%d added, %d removed, %d didn't fit)", dev.name, len(entries),
             result["pushed"], result["removed"], skipped)
    return result
