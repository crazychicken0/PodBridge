"""Video files for the iPod nano 7G: probing, converting and tagging.

The target format copies what iTunes itself put on this nano 7G:
  .m4v, H.264 Baseline profile level 3.0, <= 640x480 (normally 640x360), <= 30 fps,
  ~1.2 Mbit/s, yuv420p; AAC-LC stereo ~128 kbit/s; audio = track 1, video = track 2;
  moov atom at the front (no fragmented MP4).
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("podbridge.video")

VIDEO_EXT = ".m4v"
MAX_W, MAX_H, MAX_FPS = 640, 480, 30.0
VIDEO_KBPS, AUDIO_KBPS = 1200, 128

# iPod media kinds (item.media_kind) and the matching MP4 'stik' atom values
MOVIE, MUSIC_VIDEO, TV_SHOW = 2, 32, 64
KIND_NAMES = {MOVIE: "Movie", MUSIC_VIDEO: "Music video", TV_SHOW: "TV show"}
_STIK = {MOVIE: 9, MUSIC_VIDEO: 6, TV_SHOW: 10}
_STIK_KIND = {v: k for k, v in _STIK.items()}
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ConvertError(RuntimeError):
    pass


def probe(path: str | Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
    if out.returncode != 0:
        raise ConvertError(f"ffprobe could not read {Path(path).name}: {out.stderr.strip()[:300]}")
    return json.loads(out.stdout)


def _fps(s: dict) -> float:
    for k in ("avg_frame_rate", "r_frame_rate"):
        v = s.get(k) or "0/0"
        n, _, d = v.partition("/")
        try:
            f = float(n) / float(d or 1)
        except (ValueError, ZeroDivisionError):
            continue
        if f > 0:
            return f
    return 0.0


def streams(info: dict) -> tuple[dict | None, dict | None]:
    vs = [s for s in info.get("streams", []) if s.get("codec_type") == "video"
          and not (s.get("disposition") or {}).get("attached_pic")]
    aus = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    default_a = next((s for s in aus if (s.get("disposition") or {}).get("default")), aus[0] if aus else None)
    return (vs[0] if vs else None), default_a


@dataclass
class VideoInfo:
    width: int
    height: int
    fps: float
    duration_ms: int
    video_kbps: int
    audio_kbps: int
    sample_rate: int


def describe(path: str | Path) -> VideoInfo:
    info = probe(path)
    v, a = streams(info)
    if v is None:
        raise ConvertError(f"{Path(path).name} has no video stream")
    dur = float(info.get("format", {}).get("duration") or v.get("duration") or 0)
    vbr = int(v.get("bit_rate") or 0) // 1000
    abr = int((a or {}).get("bit_rate") or 0) // 1000
    if not vbr:
        total = int(info.get("format", {}).get("bit_rate") or 0) // 1000
        vbr = max(total - abr, 0)
    return VideoInfo(int(v["width"]), int(v["height"]), round(_fps(v), 6), int(dur * 1000), vbr, abr,
                     int((a or {}).get("sample_rate") or 0))


def nano_ready(path: str | Path) -> bool:
    """True if the file already plays on the nano as-is (so no re-encode is needed)."""
    try:
        info = probe(path)
    except ConvertError:
        return False
    v, a = streams(info)
    if v is None or a is None:
        return False
    return (v.get("codec_name") == "h264" and (v.get("profile") or "").lower() in ("baseline", "constrained baseline")
            and int(v.get("level") or 99) <= 30 and v.get("pix_fmt") == "yuv420p"
            and int(v["width"]) <= MAX_W and int(v["height"]) <= MAX_H and _fps(v) <= MAX_FPS + 0.01
            and a.get("codec_name") == "aac" and int(a.get("channels") or 2) <= 2)


# Audio for the iPod. Two things cause a short, sharp hiss in one ear on loud music:
#  - peaks above full scale after AAC: a computer plays them as float, the iPod hard-clips them,
#    so the limiter holds peaks at -6 dBFS (the encoder adds up to ~2 dB). Measured on a Bluetooth
#    recording of an iPod: noise bursts appeared on every sudden loud hit whose peak in the file was
#    above about -1.3 dBFS and on none below -2.4 dBFS, so file peaks must stay well under that;
#  - the encoder's noise substitution (PNS), intensity stereo, M/S and TNS tools, which the iPod's
#    decoder seems to mishandle on noisy passages (cymbals, distorted synths); they're switched
#    off, which costs only a little efficiency.
AUDIO_ARGS = ["-af", "aformat=channel_layouts=stereo,alimiter=limit=0.5:attack=3:release=40:level=disabled",
              "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-aac_pns", "0", "-aac_is", "0", "-aac_tns", "0",
              "-aac_ms", "0", "-ac", "2", "-ar", "48000"]


def convert(src: str | Path, dst: str | Path, *, progress=None, cancel=None) -> Path:
    """Convert any video ffmpeg can read into a nano 7G compatible .m4v.

    progress(fraction 0..1) is called as encoding goes; cancel() -> True aborts."""
    src, dst = Path(src), Path(dst)
    info = probe(src)
    v, a = streams(info)
    if v is None:
        raise ConvertError(f"{src.name} has no video stream")
    dur = float(info.get("format", {}).get("duration") or 0) or None
    tmp = dst.with_name(dst.stem + ".part" + VIDEO_EXT)
    dst.parent.mkdir(parents=True, exist_ok=True)

    vf = ["scale=w='trunc(iw*sar/2)*2':h=ih,setsar=1",   # anamorphic (DVD) -> square pixels
          f"scale=w={MAX_W}:h={MAX_H}:force_original_aspect_ratio=decrease:force_divisible_by=2",
          "setsar=1"]
    if _fps(v) > MAX_FPS + 0.01:
        vf.append(f"fps={MAX_FPS:g}")
    vf.append("format=yuv420p")
    cmd = ["ffmpeg", "-y", "-hide_banner", "-nostdin", "-v", "error", "-i", str(src)]
    if a is None:   # the nano wants a sound track; add silence
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    # iTunes' layout: audio is track 1, video track 2
    cmd += ["-map", f"0:{a['index']}" if a is not None else "1:a", "-map", f"0:{v['index']}"]
    if a is None:
        cmd += ["-shortest"]
    cmd += ["-vf", ",".join(vf),
            "-c:v", "libx264", "-profile:v", "baseline", "-level:v", "3.0", "-preset", "medium",
            "-b:v", f"{VIDEO_KBPS}k", "-maxrate", f"{int(VIDEO_KBPS * 1.5)}k", "-bufsize", f"{VIDEO_KBPS * 2}k",
            "-x264-params", "ref=1:bframes=0:cabac=0",
            # Loud music often decodes above full scale after AAC (+1..3 dB). A computer plays that as
            # float, but the iPod's decoder hard-clips it: a sharp hiss for a split second. Downmix to
            # stereo first, then hold peaks at -3 dBFS with a limiter before encoding (the AAC encoder adds up to ~2 dB).
            *AUDIO_ARGS,
            "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1",
            "-movflags", "+faststart", "-f", "mp4", "-progress", "pipe:1", "-nostats", str(tmp)]
    log.info("converting %s for the iPod", src.name)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
    try:
        for line in p.stdout:
            if cancel and cancel():
                p.kill()
                raise ConvertError("cancelled")
            m = re.match(r"out_time_us=(\d+)", line)
            if m and dur and progress:
                progress(min(int(m.group(1)) / 1e6 / dur, 1.0))
        err = p.stderr.read()
        if p.wait() != 0:
            raise ConvertError(f"ffmpeg failed on {src.name}: {err.strip()[-400:]}")
    except BaseException:
        p.kill()
        tmp.unlink(missing_ok=True)
        raise
    tmp.replace(dst)
    if progress:
        progress(1.0)
    return dst


def audio_peak(path: str | Path) -> float | None:
    """Loudest sample of the first audio track in dB (0 = full scale; above 0 the iPod clips it)."""
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-i", str(path), "-map", "0:a:0", "-vn",
                        "-af", "astats=measure_perchannel=Peak_level:measure_overall=none", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
    peaks = [float(x) for x in re.findall(r"Peak level dB:\s*(-?\d+\.?\d*|-?inf)", r.stderr) if "inf" not in x]
    return max(peaks) if peaks else None


def reconvert_in_place(path: str | Path, *, progress=None, cancel=None) -> Path:
    """Re-encode a library .m4v with the current settings (audio limiter ...), keeping its tags
    and cover, and replace the file."""
    import os

    path = Path(path)
    tags = read_tags(path)
    cover = get_cover(path)
    tmp = path.with_name(path.stem + ".reconv" + VIDEO_EXT)
    try:
        convert(path, tmp, progress=progress, cancel=cancel)
        keep = {k: tags[k] for k in ("title", "kind", "artist", "year", "description", "show", "season", "episode",
                                     "episode_id", "network", "genre", "source")}
        write_tags(tmp, cover=cover, **keep)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def remux(src: str | Path, dst: str | Path) -> Path:
    """Already nano-compatible video (e.g. a server-side transcode): keep the video stream as is,
    re-encode only the audio (limiter + safe AAC settings, see AUDIO_ARGS) and rewrite the
    container the way the iPod wants it (audio track 1, video track 2, moov first)."""
    src, dst = Path(src), Path(dst)
    v, a = streams(probe(src))
    tmp = dst.with_name(dst.stem + ".part" + VIDEO_EXT)
    dst.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["ffmpeg", "-y", "-hide_banner", "-nostdin", "-v", "error", "-i", str(src),
                        "-map", f"0:{a['index']}", "-map", f"0:{v['index']}", "-c:v", "copy", *AUDIO_ARGS,
                        "-map_metadata", "-1", "-map_chapters", "-1", "-movflags", "+faststart",
                        "-f", "mp4", str(tmp)], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", creationflags=_NO_WINDOW)
    if r.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise ConvertError(f"remux failed: {r.stderr.strip()[-300:]}")
    tmp.replace(dst)
    return dst


def make_ipod_ready(src: str | Path, dst: str | Path, *, progress=None, cancel=None) -> Path:
    if nano_ready(src):
        try:
            out = remux(src, dst)
            if progress:
                progress(1.0)
            return out
        except ConvertError as e:
            log.info("remux failed, re-encoding instead: %s", e)
    return convert(src, dst, progress=progress, cancel=cancel)


def unique_path(p: Path) -> Path:
    n, out = 2, p
    while out.exists():
        out = p.with_name(f"{p.stem} ({n}){p.suffix}")
        n += 1
    return out


# ---------------------------------------------------------------------- tags
def write_tags(path: str | Path, *, title: str, kind: int = MOVIE, artist: str = "", year: int = 0,
               description: str = "", show: str = "", season: int = 0, episode: int = 0,
               episode_id: str = "", network: str = "", genre: str = "", cover: bytes | None = None,
               source: str = "") -> None:
    from mutagen.mp4 import MP4, MP4Cover

    f = MP4(str(path))
    t = f.tags if f.tags is not None else (f.add_tags() or f.tags)
    t["\xa9nam"] = [title]
    t["stik"] = [_STIK.get(kind, 9)]
    for key, val in (("\xa9ART", artist), ("\xa9day", str(year) if year else ""), ("desc", description[:250]),
                     ("ldes", description), ("tvsh", show), ("tven", episode_id), ("tvnn", network),
                     ("\xa9gen", genre), ("\xa9cmt", source)):
        if val:
            t[key] = [val]
        elif key in t:
            del t[key]
    if kind == TV_SHOW:
        t["tvsn"] = [int(season or 0)]
        t["tves"] = [int(episode or 0)]
        if show:
            t["\xa9alb"] = [f"{show}, Season {season}" if season else show]
    if cover:
        fmt = MP4Cover.FORMAT_PNG if cover[:4] == b"\x89PNG" else MP4Cover.FORMAT_JPEG
        t["covr"] = [MP4Cover(_jpeg(cover) if fmt == MP4Cover.FORMAT_PNG else cover, MP4Cover.FORMAT_JPEG)]
    f.save()


def _jpeg(data: bytes) -> bytes:
    """Normalise any image (webp thumbnails, png posters) to a reasonably sized JPEG."""
    import io

    from PIL import Image

    im = Image.open(io.BytesIO(data)).convert("RGB")
    im.thumbnail((600, 600))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=90)
    return out.getvalue()


def to_jpeg(data: bytes | None) -> bytes | None:
    if not data:
        return None
    try:
        return _jpeg(data)
    except Exception:
        return None


def read_tags(path: str | Path) -> dict:
    from mutagen.mp4 import MP4

    f = MP4(str(path))
    t = f.tags or {}
    g = lambda k, d="": (t.get(k) or [d])[0]  # noqa: E731
    kind = _STIK_KIND.get(int(g("stik", 9) or 9), MOVIE)
    year = re.match(r"\d{4}", str(g("\xa9day")))
    return {
        "title": str(g("\xa9nam")) or Path(path).stem, "kind": kind, "artist": str(g("\xa9ART")),
        "year": int(year.group(0)) if year else 0, "description": str(g("ldes") or g("desc")),
        "show": str(g("tvsh")), "season": int(g("tvsn", 0) or 0), "episode": int(g("tves", 0) or 0),
        "episode_id": str(g("tven")), "network": str(g("tvnn")), "genre": str(g("\xa9gen")),
        "source": str(g("\xa9cmt")), "has_cover": bool(t.get("covr")),
        "duration_ms": int((f.info.length or 0) * 1000),
    }


def get_cover(path: str | Path) -> bytes | None:
    from mutagen.mp4 import MP4

    try:
        t = MP4(str(path)).tags or {}
    except Exception:
        return None
    c = t.get("covr")
    return bytes(c[0]) if c else None


def safe_name(s: str, fallback: str = "Video") -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (s or "").strip()).rstrip(". ")
    return (s or fallback)[:100]
