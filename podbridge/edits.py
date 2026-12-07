"""Hand-made metadata edits to library songs, shared by the web editor and the iPod's
PodBridge Companion app (see companion.py)."""
from __future__ import annotations

import logging
from pathlib import Path

from . import metadata

log = logging.getLogger("podbridge.edits")

NUMERIC = ("year", "track", "track_total", "disc", "disc_total")


def clean_fields(fields: dict) -> dict:
    """Keep known fields; numbers as ints (0 = none), text stripped. Raises RuntimeError on bad input."""
    clean = {}
    for k, v in fields.items():
        if k not in metadata.FIELDS:
            continue
        if k in NUMERIC:
            try:
                v = int(str(v).strip() or 0)
            except ValueError:
                raise RuntimeError(f"“{v}” isn't a number ({k.replace('_', ' ')})")
            if v < 0 or v > 9999:
                raise RuntimeError(f"{k.replace('_', ' ')} is out of range")
        else:
            v = str(v).strip()
        clean[k] = v
    return clean


def edit_tracks(state, library, paths: list[str], fields: dict, lyrics: str | None = None,
                cover: bytes | None = None) -> list[dict]:
    """Write hand-made metadata into library songs. Empty text/0 removes a tag; cover=b""
    removes the cover. The songs count as reviewed (the metadata check leaves them alone), and
    the next sync re-creates the copies already on an iPod."""
    clean = clean_fields(fields)
    out = []
    for p in map(Path, paths):
        if not p.exists():
            raise RuntimeError(f"{p.name} no longer exists")
        if not metadata.write_tags(p, clean, cover=cover, lyrics=lyrics, only_missing=False, allow_empty=True):
            if clean or cover is not None or lyrics is not None:
                raise RuntimeError(f"Couldn't write the tags of {p.name} (is it open in another program?)")
        info = metadata.read_info(p)
        st = p.stat()
        state.upsert_track(str(p), st.st_mtime, st.st_size, info,
                           metadata.match_key(info["artist"], info["title"]), True)
        state.mark_reviewed(str(p), "manual")
        out.append(info)
        log.info("Edited %s - %s: %s", info["artist"], info["title"],
                 ", ".join(list(clean) + (["cover"] if cover is not None else [])
                           + (["lyrics"] if lyrics is not None else [])))
    library.version += 1
    return out
