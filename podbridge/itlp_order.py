"""Recompute the sort-order columns of a nano 6G/7G Library.itdb the way iTunes does.

The iPod firmware builds its Songs / Artists / Albums / Genres menus from these
columns; it does not recompute them. A track whose orders are missing, duplicated
or out of 32-bit range is loaded (it counts in Play Counts) but never listed.

Scheme (reverse-engineered from an iTunes-written library):
  * names are ranked alphabetically, positions 100, 200, 300, ...
  * the "Unknown Artist/Album/Composer" row keeps the sentinel 0xFFFFFFFF, and items
    that point at it (or at nothing) get the slot right after the last real name
  * artist        = album artists; item.album_artist_order = artist.name_order
  * track_artist  = song artists;  item.artist_order       = track_artist.name_order
  * album.sort_order = album.name_order (end slot for the unknown album);
    item.album_order = album.sort_order; album.artist_order = its artist's name_order
  * genre_map.genre_order is 1..N; item.genre_order = genre_order * 100
"""
from __future__ import annotations

import re
import sqlite3
import unicodedata

UNKNOWN = 0xFFFFFFFF
STEP = 100

_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
_ARTICLE = re.compile(r"^(the|a|an)\s+", re.IGNORECASE)


def sort_key(s: str | None) -> tuple:
    """Approximation of iTunes' collation: case/accent-insensitive, punctuation sorts
    like a space (so "J.Schlatt" < "Jack", "Light (Piano)" < "Light Orchestral"),
    leading "The"/"A"/"An" ignored, letters before digits before symbol-only names."""
    s = (s or "").strip()
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = _PUNCT.sub(" ", s).casefold().strip()
    s = _ARTICLE.sub("", s)
    group = 0 if s[:1].isalpha() else 1 if s[:1].isdigit() else 2
    return (group, s)


def _rank(rows: list[tuple], name_of) -> tuple[dict, int]:
    """rows: [(pid, row)] -> ({pid: position}, end_slot). Positions are 100, 200, ...;
    equal names share a position (dense ranking), empty names get the end slot."""
    named = [(pid, sort_key(name_of(r))) for pid, r in rows if (name_of(r) or "").strip()]
    keys = sorted({k for _, k in named})
    rank = {k: (i + 1) * STEP for i, k in enumerate(keys)}
    end = (len(keys) + 1) * STEP
    pos = {pid: rank[k] for pid, k in named}
    for pid, r in rows:
        pos.setdefault(pid, end)
    return pos, end


def renumber(db: sqlite3.Connection) -> dict:
    """Rewrite every *_order column in Library.itdb. Returns a small summary."""
    db.row_factory = sqlite3.Row
    cur = db.cursor()

    def lookup(table: str, key: str = "pid", name: str = "name", order: str = "name_order"):
        rows = [dict(r) for r in cur.execute(f'SELECT * FROM "{table}"')]
        known = [(r[key], r) for r in rows if not r.get("is_unknown")]
        pos, end = _rank(known, lambda r: r.get("sort_name") or r.get(name))
        for r in rows:
            v = UNKNOWN if r.get("is_unknown") else pos[r[key]]
            if r[order] != v:
                cur.execute(f'UPDATE "{table}" SET "{order}"=? WHERE "{key}"=?', (v, r[key]))
        return pos, end, rows

    artist_pos, artist_end, _ = lookup("artist")
    ta_pos, ta_end, _ = lookup("track_artist")
    comp_pos, comp_end, _ = lookup("composer")
    album_pos, album_end, albums = lookup("album")

    # albums: sort_order mirrors name_order (unknown album -> end slot), artist_order = its artist
    used_albums = {p for (p,) in cur.execute("SELECT DISTINCT album_pid FROM item WHERE album_pid IS NOT NULL")}
    for a in albums:
        sort_order = album_end if a.get("is_unknown") else album_pos[a["pid"]]
        if a["sort_order"] is None and a["pid"] not in used_albums:
            sort_order = None  # iTunes leaves empty albums unsorted
        artist_order = artist_pos.get(a["artist_pid"], artist_end) if a["artist_pid"] else artist_end
        cur.execute('UPDATE album SET sort_order=?, artist_order=? WHERE pid=?', (sort_order, artist_order, a["pid"]))
    album_sort = {a["pid"]: (album_end if a.get("is_unknown") else album_pos[a["pid"]]) for a in albums}

    # genres: 1..N, unknown keeps the sentinel
    genres = [dict(r) for r in cur.execute("SELECT * FROM genre_map")]
    known_g = sorted((g for g in genres if not g.get("is_unknown")), key=lambda g: (sort_key(g["genre"]), g["id"]))
    genre_rank = {g["id"]: i + 1 for i, g in enumerate(known_g)}
    for g in genres:
        v = UNKNOWN if g.get("is_unknown") else genre_rank[g["id"]]
        cur.execute("UPDATE genre_map SET genre_order=? WHERE id=?", (v, g["id"]))
    genre_end = (len(known_g) + 1) * STEP

    items = [dict(r) for r in cur.execute(
        "SELECT pid, title, sort_title, artist_pid, track_artist_pid, album_pid, genre_id, composer_pid FROM item")]
    title_pos, _ = _rank([(i["pid"], i) for i in items], lambda r: r["sort_title"] or r["title"])
    for i in items:
        cur.execute(
            "UPDATE item SET title_order=?, artist_order=?, album_artist_order=?, album_order=?, "
            "genre_order=?, composer_order=?, album_by_artist_order=NULL WHERE pid=?",
            (title_pos[i["pid"]],
             ta_pos.get(i["track_artist_pid"], ta_end),
             artist_pos.get(i["artist_pid"], artist_end),
             album_sort.get(i["album_pid"], album_end),
             genre_rank[i["genre_id"]] * STEP if i["genre_id"] in genre_rank else genre_end,
             comp_pos.get(i["composer_pid"], comp_end),
             i["pid"]))
    # playlists (containers): alphabetical, 100, 200, ... like iTunes
    crows = [(r["pid"], r) for r in cur.execute("SELECT pid, name FROM container").fetchall()]
    cpos, cend = _rank(crows, lambda r: r["name"])
    for pid, _ in crows:
        cur.execute("UPDATE container SET name_order=? WHERE pid=?", (cpos.get(pid, cend), pid))
    db.commit()
    return {"items": len(items), "artists": len(artist_pos), "albums": len(album_pos),
            "track_artists": len(ta_pos), "genres": len(genre_rank)}
