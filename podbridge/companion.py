"""The iPod side of PodBridge: the PodBridge Companion app (a NanoApp, nano 7G).

The app can't change the iPod's library itself (two signed databases), so it writes what
you asked for into a change list on the iPod, and the next sync applies it here, the same
way as changes made in PodBridge:

  remove           the song comes off the iPod (as "remove from this iPod": the library
                   copy stays, and it isn't added back)
  edit             the new details go into the library file, then the usual update step
                   re-creates the iPod copy
  playlist-rename  linked playlists change in the library (the playlist sync carries it to
  playlist-delete  the iPod); others change on the iPod directly

Every sync then writes what the app lists: the iPod's songs and playlists, and a status
file with what happened to the changes.

Files, in <iPod>/Data/PodBridge/, UTF-8, tab-separated, header line first. The app's
side is common/pbc_data.h in the PodBridge-Companion repository; keep the two in step.

  changes.tsv    #PodBridge changes 1                        (written by the app)
                 remove \t path \t title \t artist
                 edit \t path \t title \t artist \t album \t album artist \t genre \t year \t track \t track count
                 playlist-rename \t id \t new name \t old name
                 playlist-delete \t id \t name
  songs.tsv      #PodBridge songs 1 \t <synced>              (written here)
                 path \t title \t artist \t album \t album artist \t genre \t year \t track \t track count
  playlists.tsv  #PodBridge playlists 1
                 id \t name \t song count
  status.txt     #PodBridge status 1
                 synced \t <time>, applied \t n, failed \t n, error \t <text> (one line each)

Paths are from the iPod's root with forward slashes (/iPod_Control/Music/F09/QAAN.mp3);
playlist ids are the iPod's. A change that can't be applied yet (an edit to a song that
is still being copied into the library) stays in changes.tsv for the next sync.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import edits

log = logging.getLogger("podbridge.companion")

DIR = "Data/PodBridge"
EDIT_FIELDS = ("title", "artist", "album", "albumartist", "genre", "year", "track", "track_total")
TEXT = ("title", "artist", "album", "albumartist", "genre")


def _pkey(p) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def enabled(dev) -> bool:
    """NanoApps installed (the Companion is a NanoApp)."""
    return (dev.root / "Apps").is_dir() and (dev.root / "Library").is_dir()


def _clean(s) -> str:
    return " ".join(str(s or "").replace("\t", " ").replace("\r", " ").replace("\n", " ").split())


def _num(v):
    try:
        return int(str(v or 0).strip() or 0)
    except ValueError:
        return str(v).strip()


def _ipod_rel(dev, path) -> str:
    try:
        rel = Path(path).relative_to(dev.root)
    except ValueError:
        return ""
    return "/" + rel.as_posix()


def _write(path: Path, text: str):
    """Write via a temporary file so an unplug mid-write leaves the old file whole."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(text.encode("utf-8"))
    os.replace(tmp, path)


def read_changes(dev) -> list[list[str]]:
    p = dev.root / DIR / "changes.tsv"
    try:
        text = p.read_bytes().decode("utf-8-sig", errors="replace")
    except OSError:
        return []
    lines = text.splitlines()
    if lines and lines[0].startswith("#"):
        if not lines[0].startswith("#PodBridge changes 1"):
            log.warning("%s: unknown format %r, left alone", p, lines[0][:40])
            return []
        lines = lines[1:]
    out, seen = [], {}
    for ln in lines:
        if not ln.strip() or ln.startswith("#"):
            continue
        f = ln.split("\t")
        if len(f) < 2:
            continue
        key = ("p" if f[0].startswith("playlist-") else "s", f[1])
        if key in seen:                 # a later line for the same song / playlist wins
            out[seen[key]] = None
        seen[key] = len(out)
        out.append(f)
    return [f for f in out if f is not None]


@dataclass
class Applied:
    applied: int = 0
    errors: list[str] = field(default_factory=list)
    keep: list[list[str]] = field(default_factory=list)   # try again next sync
    backed_up: bool = False
    ipod_changed: bool = False                            # backend written: commit before going on
    removed_ids: set = field(default_factory=set)
    library_changed: bool = False                         # library files edited: rescan


def apply_changes(engine, dev, backend, ipod_tracks: list[dict], cfg: dict) -> Applied | None:
    """Apply changes.tsv. Call after the iPod is read and before removals are planned
    (exclusions added here are removed by the same sync). None if there is nothing to do."""
    from .ipod import backup_device_db

    rows = read_changes(dev)
    if not rows:
        return None
    res = Applied()
    state = engine.state
    links = {l["ipod_id"]: l for l in state.links(dev.serial)}
    by_path = {_pkey(t["path"]): t for t in ipod_tracks if t.get("path")}

    def track_for(rel: str):
        return by_path.get(_pkey(dev.root / rel.lstrip("/"))) if rel else None

    def backup():
        if not res.backed_up:
            engine._p(phase="Backing up iPod database")
            backup_device_db(dev)
            res.backed_up = True

    def fail(f, why):
        name = f[2] if len(f) > 2 and f[2] else Path(f[1]).name
        what = {"remove": "Remove", "edit": "Edit", "playlist-rename": "Rename playlist",
                "playlist-delete": "Delete playlist"}.get(f[0], f[0])
        res.errors.append(f"{what} “{name}”: {why}")
        log.warning("companion %s %s: %s", f[0], f[1], why)

    engine._p(phase="Applying changes made on the iPod", current="")
    to_exclude = []
    plinks = {str(l["ipod_pl"]): l for l in state.playlist_links(dev.serial)} \
        if hasattr(backend, "list_playlists") else {}
    ipls = {p["id"]: p for p in backend.list_playlists()} if hasattr(backend, "list_playlists") else {}

    for f in rows:
        kind = f[0]
        try:
            if kind == "remove":
                t = track_for(f[1])
                if t is None:
                    res.applied += 1            # already gone: nothing left to do
                    continue
                link = links.get(t["id"])
                if link:
                    to_exclude.append(link["path"])
                    log.info("companion: remove %s - %s (library copy kept)", t["artist"], t["title"])
                elif hasattr(backend, "remove_item"):
                    backup()
                    backend.remove_item(t["id"])
                    res.removed_ids.add(t["id"])
                    res.ipod_changed = True
                    log.info("companion: removed %s - %s (not in the library)", t["artist"], t["title"])
                else:
                    fail(f, "this iPod can't remove songs here")
                    continue
                res.applied += 1

            elif kind == "edit":
                t = track_for(f[1])
                if t is None:
                    fail(f, "the song is no longer on the iPod")
                    continue
                link = links.get(t["id"])
                if not link or not Path(link["path"]).exists():
                    if cfg.get("pull_from_ipod", True):
                        res.keep.append(f)      # copied into the library this sync; edit it next time
                        log.info("companion: edit of %s waits until it is in the library", t["title"])
                    else:
                        fail(f, "the song isn't in your PodBridge library (copying from the iPod is off)")
                    continue
                new = dict(zip(EDIT_FIELDS, (f + [""] * 10)[2:2 + len(EDIT_FIELDS)]))
                if not _clean(new["title"]):
                    fail(f, "a song needs a title")
                    continue
                changed = {}
                for k, v in new.items():        # only what differs from what the app showed
                    if k in TEXT:
                        if _clean(v) != _clean(t.get(k)):
                            changed[k] = _clean(v)
                    elif k == "track_total":    # the iPod doesn't keep it: blank means "leave it"
                        if v.strip():
                            changed[k] = v.strip()
                    elif _num(v) != _num(t.get(k)):
                        changed[k] = v.strip() or 0     # edits.clean_fields rejects non-numbers
                if changed:
                    edits.edit_tracks(state, engine.library, [link["path"]], changed)
                    res.library_changed = True
                    log.info("companion: edited %s (%s)", link["path"], ", ".join(changed))
                res.applied += 1

            elif kind in ("playlist-rename", "playlist-delete"):
                pl_id, ip = f[1], ipls.get(f[1])
                if ip is None:
                    if kind == "playlist-delete":
                        res.applied += 1        # already gone
                    else:
                        fail(f, "the playlist is no longer on the iPod")
                    continue
                pl = plinks.get(pl_id)
                lp = state.playlist(pl["playlist_id"]) if pl else None
                if kind == "playlist-rename":
                    name = _clean(f[2] if len(f) > 2 else "")
                    if not name:
                        fail(f, "no name given")
                        continue
                    if lp:
                        state.update_playlist(lp["id"], name=name)       # the playlist sync pushes it
                        engine.library.version += 1
                    else:
                        backup()
                        backend.rename_playlist(pl_id, name)
                        res.ipod_changed = True
                    log.info("companion: playlist '%s' renamed to '%s'", ip["name"], name)
                else:
                    if lp:
                        state.delete_playlist(lp["id"])                  # the playlist sync deletes it
                        engine.library.version += 1
                    else:
                        backup()
                        backend.delete_playlist(pl_id)
                        res.ipod_changed = True
                    log.info("companion: playlist '%s' deleted", ip["name"])
                res.applied += 1
            else:
                fail(f, "this PodBridge doesn't know that kind of change (update PodBridge)")
                res.keep.append(f)
        except Exception as e:
            log.exception("companion change failed: %s", f[:2])
            fail(f, str(e))

    if to_exclude:
        state.exclude(dev.serial, to_exclude)
    if res.ipod_changed:
        engine._p(phase="Writing iPod database")
        backend.commit()

    # what's left for next time (or nothing)
    p = dev.root / DIR / "changes.tsv"
    try:
        if res.keep:
            _write(p, "#PodBridge changes 1\n" + "".join("\t".join(f) + "\n" for f in res.keep))
        else:
            p.unlink(missing_ok=True)
    except OSError as e:
        res.errors.append(f"Couldn't update the change list on the iPod: {e}")
    return res


def export(dev, backend, result: Applied | None):
    """Write songs.tsv, playlists.tsv and status.txt for the app."""
    when = time.strftime("%Y-%m-%d %H:%M")
    d = dev.root / DIR
    rows = []
    for t in backend.list_tracks():
        rel = _ipod_rel(dev, t.get("path") or "")
        if not rel:
            continue
        num = (lambda v: str(int(v)) if v else "")
        rows.append("\t".join([rel, _clean(t["title"]), _clean(t["artist"]), _clean(t["album"]),
                               _clean(t.get("albumartist")), _clean(t.get("genre")), num(t.get("year")),
                               num(t.get("track")), ""]))
    _write(d / "songs.tsv", f"#PodBridge songs 1\t{when}\n" + "".join(r + "\n" for r in rows))
    pls = backend.list_playlists() if hasattr(backend, "list_playlists") else []
    _write(d / "playlists.tsv", "#PodBridge playlists 1\n" + "".join(
        f"{p['id']}\t{_clean(p['name'])}\t{len(p['items'])}\n" for p in pls))
    st = [f"synced\t{when}"]
    if result is not None:
        st += [f"applied\t{result.applied}", f"failed\t{len(result.errors)}"]
        st += [f"error\t{_clean(e)}" for e in result.errors]
    _write(d / "status.txt", "#PodBridge status 1\n" + "".join(s + "\n" for s in st))
