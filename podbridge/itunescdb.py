"""iTunesCDB editor for the iPod nano 6G/7G.

The nano 7G builds its menus from iPod_Control/iTunes/iTunesCDB — a classic iTunesDB
(mhbd) whose body is zlib-compressed and which is signed with hashAB at 0xAB. Writing
only the SQLite library (iTunes Library.itlp) is not enough: tracks don't show up.

Layout (verified against a database written by iTunes for this iPod):
  mhbd header (0xF4 bytes, uncompressed) | zlib( mhsd* )
  mhsd type 4 -> mhla (albums, mhia)    mhsd type 8 -> mhli (artists, mhii)
  mhsd type 1 -> mhlt (tracks, mhit)    mhsd type 3 -> mhlp (playlists, master first)
  mhsd type 5 -> smart/category lists   mhsd type 9 -> genius cuid (opaque)
  Signature: hashAB(SHA1(file with mhbd[0x18:0x20] and mhbd[0xAB:0xE4] zeroed), FireWireGUID).

Cross references to the SQLite library:
  mhit 0x70/0xA8 = item.pid; mhit 0x120 = mhia id; mhit 0x1E0 = mhii id;
  mhit 0x160 = item.artwork_cache_id; mhia 0x14 = album.pid; mhii 0x14 = artist.pid;
  mhip 0x2C = item.pid.

We never rewrite existing records: new records are cloned from the iPod's own ones and
appended, so everything iTunes wrote stays byte-for-byte as it was.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import struct
import time
import zlib
from dataclasses import dataclass
from pathlib import Path

from . import hashab_tools

MASK64 = 0xFFFFFFFFFFFFFFFF
AUDIOBOOK = 8                       # item.media_kind / mhit 0xD0
MAC_EPOCH_OFFSET = 2082844800      # 1904-01-01 -> 1970-01-01
SIG_OFF, SIG_LEN = 0xAB, 57
DBID_OFF, DBID_LEN = 0x18, 8


def _u32(b, o):
    return struct.unpack_from("<I", b, o)[0]


def _u64(b, o):
    return struct.unpack_from("<Q", b, o)[0]


def _p32(b: bytearray, o, v):
    struct.pack_into("<I", b, o, v & 0xFFFFFFFF)


def _p64(b: bytearray, o, v):
    struct.pack_into("<Q", b, o, v & MASK64)


def mac_now() -> int:
    """Seconds since 1904 in local time (what iTunes writes)."""
    t = time.time()
    return int(t + MAC_EPOCH_OFFSET + time.localtime(t).tm_gmtoff)


def string_mhod(typ: int, text: str) -> bytes:
    data = text.encode("utf-16-le")
    hdr = bytearray(0x28)
    hdr[0:4] = b"mhod"
    _p32(hdr, 4, 0x18)
    _p32(hdr, 8, 0x28 + len(data))
    _p32(hdr, 0x0C, typ)
    _p32(hdr, 0x18, 1)          # UTF-16
    _p32(hdr, 0x1C, len(data))
    _p32(hdr, 0x20, 1)
    return bytes(hdr) + data


def _mhods(rec: bytes):
    q = _u32(rec, 4)
    for _ in range(_u32(rec, 0x0C)):
        ln = _u32(rec, q + 8)
        yield rec[q:q + ln]
        q += ln


def _mhod_text(m: bytes) -> str | None:
    if _u32(m, 0x18) != 1:
        return None
    return m[0x28:0x28 + _u32(m, 0x1C)].decode("utf-16-le", "replace")


@dataclass
class Section:
    typ: int
    sd_header: bytes            # mhsd header
    list_header: bytes | None   # mhla/mhli/mhlt/mhlp header (None for opaque sections)
    items: list                 # list[bytes|bytearray]
    raw_body: bytes = b""       # for opaque sections


@dataclass
class NewTrack:
    pid: int                    # SQLite item.pid
    album_pid: int
    artist_pid: int
    location: str               # "F14/ABCD.mp3"
    title: str
    artist: str
    album: str
    album_artist: str
    genre: str
    year: int
    track_number: int
    track_count: int
    disc_number: int
    disc_count: int
    duration_ms: int
    file_size: int
    bitrate: int
    sample_rate: int
    artwork_id: int             # item.artwork_cache_id (0 = none)
    artwork_size: int
    has_lyrics: bool
    media_kind: int = 1         # 1 song, 2 movie, 8 audiobook, 32 music video, 64 TV show
    show: str = ""
    season: int = 0
    episode: int = 0
    episode_id: str = ""
    network: str = ""


class ITunesCDB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        raw = self.path.read_bytes()
        if raw[:4] != b"mhbd":
            raise ValueError("not an iTunesCDB (no mhbd header)")
        hl = _u32(raw, 4)
        self.header = bytearray(raw[:hl])
        self.compressed = bool(raw[0xA8]) if hl > 0xA8 else False
        body = zlib.decompress(raw[hl:]) if self.compressed else raw[hl:]
        self.sections: list[Section] = []
        o = 0
        while o < len(body):
            if body[o:o + 4] != b"mhsd":
                raise ValueError(f"unexpected record {body[o:o+4]!r} at {o:#x}")
            sh, st, typ = _u32(body, o + 4), _u32(body, o + 8), _u32(body, o + 0x0C)
            lo = o + sh
            magic = body[lo:lo + 4]
            if magic in (b"mhla", b"mhli", b"mhlt", b"mhlp"):
                lh, cnt = _u32(body, lo + 4), _u32(body, lo + 8)
                p = lo + lh
                items = []
                for _ in range(cnt):
                    ln = _u32(body, p + 8)
                    items.append(bytearray(body[p:p + ln]))
                    p += ln
                if p != o + st:
                    raise ValueError(f"mhsd {typ}: list length mismatch")
                self.sections.append(Section(typ, body[o:lo], body[lo:lo + lh], items))
            else:
                self.sections.append(Section(typ, body[o:lo], None, [], body[lo:o + st]))
            o += st
        self.changed = False

    # ---------------------------------------------------------------- access
    def section(self, typ: int) -> Section:
        for s in self.sections:
            if s.typ == typ:
                return s
        raise KeyError(f"no mhsd type {typ}")

    @property
    def tracks(self):
        return self.section(1).items

    def track_dbids(self) -> set[int]:
        return {_u64(t, 0x70) for t in self.tracks}

    def _max_id(self) -> int:
        m = 0
        for t in self.tracks:
            m = max(m, _u32(t, 0x10), _u32(t, 0x1F4) if len(t) > 0x1F8 else 0)
        for typ in (4, 8):
            for r in self.section(typ).items:
                m = max(m, _u32(r, 0x10))
        for pl in self.section(3).items:
            for mhip in self._mhips(pl):
                m = max(m, _u32(mhip, 0x14))
        return m

    def _new_id(self) -> int:
        self._next = max(getattr(self, "_next", 0), self._max_id()) + 1
        return self._next

    @staticmethod
    def _mhips(pl: bytes):
        q = _u32(pl, 4)
        for _ in range(_u32(pl, 0x0C)):
            q += _u32(pl, q + 8)
        for _ in range(_u32(pl, 0x10)):
            ln = _u32(pl, q + 8)
            yield pl[q:q + ln]
            q += ln

    # ---------------------------------------------------------------- albums / artists
    def _find_or_add_album(self, nt: NewTrack) -> int:
        sec = self.section(4)
        for r in sec.items:
            if _u64(r, 0x14) == nt.album_pid & MASK64:
                return _u32(r, 0x10)
        tmpl = next((r for r in sec.items if _u32(r, 0x0C) == 3), sec.items[0] if sec.items else None)
        hl = _u32(tmpl, 4) if tmpl is not None else 88
        hdr = bytearray(tmpl[:hl]) if tmpl is not None else bytearray(hl)
        hdr[hl:] = b""
        hdr[0:4] = b"mhia"
        _p32(hdr, 4, hl)
        aid = self._new_id()
        mh = []
        if nt.album:
            mh.append(string_mhod(200, nt.album))
        aa = nt.album_artist or nt.artist
        if aa:
            mh += [string_mhod(201, aa), string_mhod(202, aa)]
        _p32(hdr, 0x0C, len(mh))
        _p32(hdr, 0x10, aid)
        _p64(hdr, 0x14, nt.album_pid)
        _p32(hdr, 0x1C, 2)
        _p64(hdr, 0x20, nt.pid)            # representative track (artwork source)
        rec = bytearray(hdr + b"".join(mh))
        _p32(rec, 8, len(rec))
        sec.items.append(rec)
        return aid

    def _find_or_add_artist(self, nt: NewTrack) -> int:
        sec = self.section(8)
        for r in sec.items:
            if _u64(r, 0x14) == nt.artist_pid & MASK64:
                return _u32(r, 0x10)
        tmpl = sec.items[0] if sec.items else None
        hl = _u32(tmpl, 4) if tmpl is not None else 80
        hdr = bytearray(tmpl[:hl]) if tmpl is not None else bytearray(hl)
        hdr[0:4] = b"mhii"
        _p32(hdr, 4, hl)
        rid = self._new_id()
        mh = [string_mhod(300, nt.artist)] if nt.artist else []
        _p32(hdr, 0x0C, len(mh))
        _p32(hdr, 0x10, rid)
        _p64(hdr, 0x14, nt.artist_pid)
        _p32(hdr, 0x1C, 2)
        rec = bytearray(hdr + b"".join(mh))
        _p32(rec, 8, len(rec))
        sec.items.append(rec)
        return rid

    # ---------------------------------------------------------------- tracks
    def _template_video(self, media_kind: int) -> bytes | None:
        vids = [t for t in self.tracks if bytes(t[0x18:0x1C]) == b" V4M"]
        return next((t for t in vids if _u32(t, 0xD0) == media_kind), vids[0] if vids else None)

    def _template_track(self) -> bytes:
        best = None
        for t in self.tracks:
            if bytes(t[0x18:0x1C]) == b" 3PM" and _u32(t, 0xD0) == 1:
                if t[0xA4] == 1:
                    return t
                best = best or t
        if best is None:
            best = self.tracks[0] if self.tracks else None
        if best is None:
            raise RuntimeError("iTunesCDB has no track to use as a template")
        return best

    def add_track(self, nt: NewTrack) -> None:
        if nt.pid & MASK64 in self.track_dbids():
            return
        is_video = nt.media_kind not in (1, AUDIOBOOK)
        tmpl = (self._template_video(nt.media_kind) if is_video else None) or self._template_track()
        hl = _u32(tmpl, 4)
        h = bytearray(tmpl[:hl])
        now = mac_now()
        tid = self._new_id()
        album_id = self._find_or_add_album(nt)
        artist_id = self._find_or_add_artist(nt)

        def z(off, n):
            if off + n <= hl:
                h[off:off + n] = bytes(n)

        _p32(h, 0x10, tid)
        _p32(h, 0x14, 1)                       # visible
        h[0x18:0x1C] = b" 3PM"
        h[0x1C], h[0x1D], h[0x1E], h[0x1F] = 0, 1, 0, 0   # type1, type2, compilation, rating
        _p32(h, 0x20, now)                     # time_modified
        _p32(h, 0x24, nt.file_size)
        _p32(h, 0x28, nt.duration_ms)
        _p32(h, 0x2C, nt.track_number)
        _p32(h, 0x30, nt.track_count)
        _p32(h, 0x34, nt.year)
        _p32(h, 0x38, nt.bitrate)
        _p32(h, 0x3C, (nt.sample_rate or 44100) << 16)
        z(0x40, 0x18)                          # volume, start/stop, soundcheck, play counts
        _p32(h, 0x5C, nt.disc_number)
        _p32(h, 0x60, nt.disc_count)
        _p32(h, 0x64, 0)
        _p32(h, 0x68, now)                     # time_added
        _p32(h, 0x6C, 0)
        _p64(h, 0x70, nt.pid)
        h[0x78], h[0x79] = 0, 0
        struct.pack_into("<H", h, 0x7A, 0)
        struct.pack_into("<H", h, 0x7C, 1 if nt.artwork_id else 0)
        _p32(h, 0x80, nt.artwork_size if nt.artwork_id else 0)
        struct.pack_into("<f", h, 0x88, float(nt.sample_rate or 44100))
        _p32(h, 0x8C, 0)                       # time_released
        _p32(h, 0x9C, 0)                       # skip_count
        _p32(h, 0xA0, 0)
        h[0xA4] = 1 if nt.artwork_id else 2    # has_artwork (1 yes / 2 no)
        h[0xA5] = h[0xA6] = 0
        _p64(h, 0xA8, nt.pid)                  # dbid2
        h[0xB0] = 1 if nt.has_lyrics else 0
        h[0xB1] = 0
        z(0xB8, 0x10)                          # pregap, sample_count
        _p32(h, 0xC8, 0)                       # postgap
        _p32(h, 0xD0, 1)                       # media_type: audio
        z(0xD4, 8)
        if hl >= 0x104:
            _p32(h, 0xF8, 0)                   # gapless data
            struct.pack_into("<HH", h, 0x100, 0, 0)
        if hl >= 0x130:
            _p32(h, 0x120, album_id)
            _p32(h, 0x12C, nt.file_size)
        if hl >= 0x164:
            _p32(h, 0x160, nt.artwork_id)
        if hl >= 0x1F8:
            _p32(h, 0x1E0, artist_id)
            z(0x1E4, 0x10)                     # store ids
            _p32(h, 0x1F4, self._new_id())
            z(0x1F8, 0x0C)
        if hl >= 0x24C:
            z(0x244, 8)

        loc = ":iPod_Control:Music:" + nt.location.replace("/", ":").replace("\\", ":")
        if is_video:
            # what iTunes writes for .m4v (see the iPod's own video records)
            h[0x18:0x1C] = b" V4M"
            h[0x1C] = h[0x1D] = 0
            _p32(h, 0x3C, 0)
            _p32(h, 0xD0, nt.media_kind)
            _p32(h, 0xD4, nt.season)
            _p32(h, 0xD8, nt.episode)
            struct.pack_into("<H", h, 0x7C, 1 if nt.artwork_id else 0)
            mh = [string_mhod(1, nt.title)]
            if nt.artist:
                mh.append(string_mhod(4, nt.artist))
            if nt.album:
                mh.append(string_mhod(3, nt.album))
            if nt.genre:
                mh.append(string_mhod(5, nt.genre))
            mh += [string_mhod(6, "MPEG-4 video file"), string_mhod(2, loc)]
            if nt.show:
                mh.append(string_mhod(19, nt.show))
            if nt.episode_id:
                mh.append(string_mhod(20, nt.episode_id))
            if nt.network:
                mh.append(string_mhod(21, nt.network))
            if bytes(tmpl[0x18:0x1C]) == b" V4M":   # keep the template's binary video mhod (type 32)
                mh += [bytes(m) for m in _mhods(tmpl) if _u32(m, 0x0C) == 32]
        else:
            mh = [string_mhod(1, nt.title), string_mhod(4, nt.artist)]
            if nt.album_artist:
                mh.append(string_mhod(22, nt.album_artist))
            if nt.album:
                mh.append(string_mhod(3, nt.album))
            if nt.genre:
                mh.append(string_mhod(5, nt.genre))
            mh += [string_mhod(6, "MPEG audio file"), string_mhod(2, loc)]
            if nt.media_kind == AUDIOBOOK:
                _p32(h, 0xD0, AUDIOBOOK)
                h[0xB2] = 1                    # skip when shuffling (0xB3 stays 0, as iTunes writes it)
        _p32(h, 0x0C, len(mh))
        rec = bytearray(h + b"".join(mh))
        _p32(rec, 8, len(rec))
        self.tracks.append(rec)
        self._add_to_master(tid, nt.pid, now)
        self.changed = True

    def _add_to_master(self, track_id: int, pid: int, now: int) -> None:
        sec = self.section(3)
        idx = next((i for i, pl in enumerate(sec.items) if pl[0x14] == 1), 0)
        pl = sec.items[idx]
        mhips = list(self._mhips(pl))
        if mhips:
            tmpl = mhips[-1]
            last_pos = _u32(tmpl, _u32(tmpl, 4) + 0x18) if _u32(tmpl, 0x0C) else 0
        else:
            tmpl, last_pos = None, 0
        if tmpl is not None:
            ip = bytearray(tmpl)
        else:  # build a minimal mhip + mhod100 like iTunes'
            ip = bytearray(76 + 44)
            ip[0:4] = b"mhip"
            _p32(ip, 4, 76)
            _p32(ip, 0x0C, 1)
            ip[76:80] = b"mhod"
            _p32(ip, 80, 0x18)
            _p32(ip, 84, 44)
            _p32(ip, 88, 100)
        ihl = _u32(ip, 4)
        _p32(ip, 8, len(ip))
        _p32(ip, 0x14, self._new_id())
        _p32(ip, 0x18, track_id)
        _p32(ip, 0x1C, now)
        _p64(ip, 0x2C, pid)
        if _u32(ip, 0x0C) and len(ip) >= ihl + 0x1C:
            _p32(ip, ihl + 0x18, last_pos + 7)
        new = bytearray(pl + ip)
        _p32(new, 8, len(new))
        _p32(new, 0x10, _u32(pl, 0x10) + 1)
        sec.items[idx] = new

    # ---------------------------------------------------------------- remove
    def remove_tracks(self, pids: set[int]) -> list[str]:
        """Drop the mhit records of these item pids, their entries in every playlist /
        category list, and albums / artists nothing points to any more. Returns titles."""
        want = {p & MASK64 for p in pids}
        gone_ids, titles, albums, artists = set(), [], set(), set()
        keep = []
        for t in self.tracks:
            if _u64(t, 0x70) in want:
                gone_ids.add(_u32(t, 0x10))
                hl = _u32(t, 4)
                if hl >= 0x130:
                    albums.add(_u32(t, 0x120))
                if hl >= 0x1E4:
                    artists.add(_u32(t, 0x1E0))
                titles.append(next((_mhod_text(m) for m in _mhods(t) if _u32(m, 0x0C) == 1), "") or "")
            else:
                keep.append(t)
        if not gone_ids:
            return []
        self.section(1).items[:] = keep
        for s in self.sections:
            if s.list_header is None:
                continue
            for i, pl in enumerate(s.items):
                if bytes(pl[0:4]) != b"mhyp":
                    continue
                q = _u32(pl, 4)
                for _ in range(_u32(pl, 0x0C)):
                    q += _u32(pl, q + 8)
                mhips = list(self._mhips(pl))
                left = [ip for ip in mhips if _u32(ip, 0x18) not in gone_ids
                        and (len(ip) < 0x34 or struct.unpack_from("<Q", ip, 0x2C)[0] not in want)]
                if len(left) != len(mhips):
                    new = bytearray(bytes(pl[:q]) + b"".join(bytes(ip) for ip in left))
                    _p32(new, 8, len(new))
                    _p32(new, 0x10, len(left))
                    s.items[i] = new
        used_alb = {_u32(t, 0x120) for t in keep if _u32(t, 4) >= 0x130}
        used_art = {_u32(t, 0x1E0) for t in keep if _u32(t, 4) >= 0x1E4}
        sec = self.section(4)
        sec.items[:] = [r for r in sec.items if _u32(r, 0x10) not in albums - used_alb]
        sec = self.section(8)
        sec.items[:] = [r for r in sec.items if _u32(r, 0x10) not in artists - used_art]
        self.changed = True
        return titles

    # ---------------------------------------------------------------- write
    def to_bytes(self, guid: bytes, nonce: bytes | None = None) -> bytes:
        body = bytearray()
        for s in self.sections:
            if s.list_header is None:
                content = s.raw_body
            else:
                lh = bytearray(s.list_header)
                _p32(lh, 8, len(s.items))
                content = bytes(lh) + b"".join(bytes(i) for i in s.items)
            sh = bytearray(s.sd_header)
            _p32(sh, 8, len(sh) + len(content))
            body += sh + content
        payload = zlib.compress(bytes(body), 9) if self.compressed else bytes(body)
        hdr = bytearray(self.header)
        _p32(hdr, 8, len(hdr) + len(payload))
        hdr[SIG_OFF:SIG_OFF + SIG_LEN] = bytes(SIG_LEN)
        data = bytearray(hdr) + payload
        to_hash = bytearray(data)
        to_hash[DBID_OFF:DBID_OFF + DBID_LEN] = bytes(DBID_LEN)
        sig = hashab_tools.sign(hashlib.sha1(to_hash).digest(), guid, nonce or os.urandom(23))
        data[SIG_OFF:SIG_OFF + SIG_LEN] = sig
        return bytes(data)

    def save(self, guid: bytes) -> None:
        data = self.to_bytes(guid)
        if not verify_file(data, guid):
            raise RuntimeError("internal error: new iTunesCDB signature does not verify")
        ITunesCDB.from_bytes_check(data)
        tmp = self.path.with_name(self.path.name + ".podbridge-new")
        tmp.write_bytes(data)
        os.replace(tmp, self.path)
        self.changed = False

    @staticmethod
    def from_bytes_check(data: bytes) -> None:
        """Re-parse our own output (structure sanity check)."""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "iTunesCDB"
            p.write_bytes(data)
            ITunesCDB(p)


def remove_tracks(itlp_dir: Path, cdb_path: Path, guid: bytes, pids: set[int]) -> list[str]:
    """Remove these items from iTunesCDB, but only those the SQLite library no longer has
    (so a CDB is never emptied of something the iPod still lists)."""
    lib = sqlite3.connect(f"file:{(Path(itlp_dir) / 'Library.itdb').as_posix()}?mode=ro", uri=True)
    try:
        still = {r[0] & MASK64 for r in lib.execute("SELECT pid FROM item")}
    finally:
        lib.close()
    pids = {p for p in pids if p & MASK64 not in still}
    if not pids:
        return []
    cdb = ITunesCDB(cdb_path)
    titles = cdb.remove_tracks(pids)
    if cdb.changed:
        cdb.save(guid)
    return titles


def reconcile(itlp_dir: Path, cdb_path: Path, music_dir: Path, guid: bytes, *, dry_run: bool = False) -> list[str]:
    """Add every music track in the SQLite library that's missing from iTunesCDB.

    Returns the titles added (or that would be, with dry_run). No-op when in sync."""
    import sqlite3

    from . import metadata

    cdb = ITunesCDB(cdb_path)
    have = cdb.track_dbids()

    def ro(name):
        c = sqlite3.connect(f"file:{(Path(itlp_dir) / name).as_posix()}?mode=ro", uri=True)
        c.row_factory = sqlite3.Row
        return c

    lib, loc = ro("Library.itdb"), ro("Locations.itdb")
    try:
        locs = {r["item_pid"]: dict(r) for r in loc.execute("SELECT item_pid, location, file_size FROM location")}
        av = {r["item_pid"]: dict(r) for r in lib.execute("SELECT item_pid, bit_rate, sample_rate FROM avformat_info")}
        genres = {r["id"]: r["genre"] for r in lib.execute("SELECT id, genre FROM genre_map WHERE is_unknown=0")}
        try:
            vinfo = {r["item_pid"]: dict(r) for r in lib.execute(
                "SELECT item_pid, series_name, season_number, episode_id, episode_sort_id, network_name FROM video_info")}
        except sqlite3.Error:
            vinfo = {}
        added = []
        for it in lib.execute("SELECT * FROM item WHERE media_kind IN (1, 2, 8, 32, 64)"):
            pid = it["pid"]
            if pid & MASK64 in have or pid not in locs:
                continue
            l = locs[pid]
            path = Path(music_dir) / l["location"]
            if not path.exists():
                continue
            keys = it.keys()
            g = lambda k, d=0: (it[k] if k in keys and it[k] is not None else d)  # noqa: E731
            kind = int(g("media_kind", 1))
            if kind not in (1, AUDIOBOOK):
                from . import video
                cover = video.get_cover(path) if g("artwork_cache_id") else None
            else:
                cover = metadata.get_cover(path) if g("artwork_cache_id") else None
            v = vinfo.get(pid, {})
            a = av.get(pid, {})
            cdb.add_track(NewTrack(
                pid=pid, album_pid=g("album_pid"), artist_pid=g("artist_pid"), location=l["location"],
                title=g("title", ""), artist=g("artist", ""), album=g("album", ""),
                album_artist=g("album_artist", ""), genre=genres.get(g("genre_id"), "") or "",
                year=int(g("year")), track_number=int(g("track_number")), track_count=int(g("track_count")),
                disc_number=int(g("disc_number")), disc_count=int(g("disc_count")),
                duration_ms=int(g("total_time_ms")), file_size=int(l["file_size"] or path.stat().st_size),
                bitrate=int(a.get("bit_rate") or 0), sample_rate=int(a.get("sample_rate") or 44100),
                artwork_id=int(g("artwork_cache_id")), artwork_size=len(cover) if cover else 0,
                has_lyrics=bool(g("has_lyrics")), media_kind=kind,
                show=(v.get("series_name") or "") if kind == 64 else "",
                season=int(v.get("season_number") or 0), episode=int(v.get("episode_sort_id") or 0),
                episode_id=v.get("episode_id") or "", network=v.get("network_name") or ""))
            added.append(g("title", ""))
    finally:
        lib.close()
        loc.close()
    if cdb.changed and not dry_run:
        cdb.save(guid)
    return added


def _pl_name(pl: bytes) -> str:
    for m in _mhods(pl):
        if _u32(m, 0x0C) == 1:
            return _mhod_text(m) or ""
    return ""


def _pl_items(pl: bytes) -> list[int]:
    return [struct.unpack_from("<q", ip, 0x2C)[0] for ip in ITunesCDB._mhips(pl)]


def _build_playlist(cdb: ITunesCDB, tmpl: bytes | None, pid: int, name: str, items: list[int],
                    track_ids: dict[int, int], created: int | None) -> bytearray:
    """An mhyp for a plain user playlist, cloned from one of the iPod's own."""
    now = mac_now()
    if tmpl is not None:
        hl = _u32(tmpl, 4)
        hdr = bytearray(tmpl[:hl])
        others = [bytes(m) for m in _mhods(tmpl) if _u32(m, 0x0C) != 1]
        ip_tmpl = next(iter(ITunesCDB._mhips(tmpl)), None)
    else:
        hl = 0xB8
        hdr = bytearray(hl)
        hdr[0:4] = b"mhyp"
        _p32(hdr, 4, hl)
        _p32(hdr, 0x28, 1)
        others, ip_tmpl = [], None
    if ip_tmpl is None:   # any mhip will do as a template (master has plenty)
        ip_tmpl = next((ip for pl in cdb.section(3).items for ip in ITunesCDB._mhips(pl)), None)
    hdr[0x14] = 0                                  # not master
    if created is None:
        _p32(hdr, 0x18, now)
    _p64(hdr, 0x1C, pid)
    if hl >= 0x5C and _u32(hdr, 0x58) > 0x80000000:
        _p32(hdr, 0x58, now)                       # date modified
    mh = [string_mhod(1, name)] + others
    mhips = []
    for n, item in enumerate(items):
        tid = track_ids.get(item & MASK64)
        if tid is None:
            continue
        if ip_tmpl is not None:
            ip = bytearray(ip_tmpl)
        else:
            ip = bytearray(76 + 44)
            ip[0:4] = b"mhip"
            _p32(ip, 4, 76)
            _p32(ip, 0x0C, 1)
            ip[76:80] = b"mhod"
            _p32(ip, 80, 0x18)
            _p32(ip, 84, 44)
            _p32(ip, 88, 100)
        ihl = _u32(ip, 4)
        _p32(ip, 8, len(ip))
        _p32(ip, 0x14, cdb._new_id())
        _p32(ip, 0x18, tid)
        _p32(ip, 0x1C, now)
        _p64(ip, 0x2C, item)
        if ihl >= 0x44:
            ip[0x3C:0x44] = os.urandom(8)
        if _u32(ip, 0x0C) and len(ip) >= ihl + 0x1C:
            _p32(ip, ihl + 0x18, n + 1)
        mhips.append(bytes(ip))
    _p32(hdr, 0x0C, len(mh))
    _p32(hdr, 0x10, len(mhips))
    rec = bytearray(hdr + b"".join(mh) + b"".join(mhips))
    _p32(rec, 8, len(rec))
    return rec


def sync_playlists(itlp_dir: Path, cdb_path: Path, guid: bytes, *, dry_run: bool = False) -> list[str]:
    """Make iTunesCDB's user playlists match the SQLite library's (create, rename, re-fill,
    delete). Built-in, smart and Genius lists are left alone. Returns names changed."""
    import sqlite3

    cdb = ITunesCDB(cdb_path)
    c = sqlite3.connect(f"file:{(Path(itlp_dir) / 'Library.itdb').as_posix()}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in c.execute("PRAGMA table_info(container)")}
        master = c.execute("SELECT primary_container_pid FROM db_info").fetchone()[0]
        all_pids = {r[0] for r in c.execute("SELECT pid FROM container")}
        where = ["distinguished_kind=0", "pid<>?"]
        for col in ("smart_is_folder", "smart_is_dynamic", "smart_is_genius"):
            if col in cols:
                where.append(f"COALESCE({col},0)=0")
        if "smart_criteria" in cols:
            where.append("smart_criteria IS NULL")
        want = {}
        for r in c.execute(f"SELECT pid, name FROM container WHERE {' AND '.join(where)}", (master,)).fetchall():
            want[r["pid"]] = (r["name"] or "", [x[0] for x in c.execute(
                "SELECT item_pid FROM item_to_container WHERE container_pid=? ORDER BY physical_order",
                (r["pid"],))])
    finally:
        c.close()

    sec = cdb.section(3)
    track_ids = {_u64(t, 0x70): _u32(t, 0x10) for t in cdb.tracks}
    tmpl = next((pl for pl in sec.items if pl[0x14] == 0 and _u32(pl, 0x10)), None) \
        or next((pl for pl in sec.items if pl[0x14] == 0), None)
    changed, out = [], []
    seen = set()
    for pl in sec.items:
        pid = struct.unpack_from("<q", pl, 0x1C)[0]
        if pl[0x14] == 1:
            out.append(pl)
            continue
        if pid not in all_pids:              # deleted from the SQLite library
            changed.append(f"-{_pl_name(pl)}")
            continue
        if pid in want:
            seen.add(pid)
            name, items = want[pid]
            cur_items = _pl_items(pl)
            exp_items = [i for i in items if i & MASK64 in track_ids]
            if _pl_name(pl) != name or cur_items != exp_items:
                out.append(_build_playlist(cdb, pl, pid, name, items, track_ids, _u32(pl, 0x18)))
                changed.append(name)
                continue
        out.append(pl)
    for pid, (name, items) in want.items():
        if pid not in seen:
            out.append(_build_playlist(cdb, tmpl, pid, name, items, track_ids, None))
            changed.append(f"+{name}")
    if changed and not dry_run:
        sec.items[:] = out
        cdb.save(guid)
    return changed


def verify_file(data: bytes, guid: bytes) -> bool:
    sig = bytes(data[SIG_OFF:SIG_OFF + SIG_LEN])
    b = bytearray(data)
    b[SIG_OFF:SIG_OFF + SIG_LEN] = bytes(SIG_LEN)
    b[DBID_OFF:DBID_OFF + DBID_LEN] = bytes(DBID_LEN)
    return hashab_tools.verify(sig, hashlib.sha1(b).digest(), guid)
