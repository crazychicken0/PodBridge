"""Background queue: download videos (YouTube via yt-dlp, Jellyfin), convert them for the
nano 7G and drop the finished .m4v into <library>/Videos, where the sync picks them up."""
from __future__ import annotations

import itertools
import logging
import shutil
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import config, video
from .jellyfin import Jellyfin, JellyfinError

log = logging.getLogger("podbridge.videos")


@dataclass
class Job:
    id: int
    source: str                 # "youtube" | "jellyfin"
    ref: str                    # URL / Jellyfin item id
    label: str
    kind: int = video.MOVIE
    status: str = "queued"      # queued, downloading, converting, done, error, cancelled, skipped
    progress: float = 0.0
    error: str = ""
    path: str = ""
    added: float = field(default_factory=time.time)
    meta: dict = field(default_factory=dict)

    def public(self) -> dict:
        d = asdict(self)
        d.pop("meta")
        d["kind_name"] = video.KIND_NAMES.get(self.kind, "Video")
        return d


class _Cancelled(Exception):
    pass


class VideoJobs:
    def __init__(self, known_sources=lambda: set(), on_done=lambda: None):
        self._jobs: list[Job] = []
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._known_sources = known_sources      # -> set of "youtube:<id>" / "jellyfin:<id>" already in library
        self._on_done = on_done
        self._cancel: set[int] = set()
        threading.Thread(target=self._worker, name="videojobs", daemon=True).start()

    # ------------------------------------------------------------------ queue
    def list(self) -> list[dict]:
        with self._lock:
            return [j.public() for j in reversed(self._jobs[-100:])]

    def _add(self, **kw) -> Job:
        with self._lock:
            j = Job(id=next(self._ids), **kw)
            self._jobs.append(j)
        self._wake.set()
        return j

    def cancel(self, job_id: int) -> bool:
        with self._lock:
            j = next((j for j in self._jobs if j.id == job_id), None)
            if not j or j.status in ("done", "error", "cancelled", "skipped"):
                return False
            if j.status == "queued":
                j.status = "cancelled"
            else:
                self._cancel.add(job_id)
        return True

    def clear_finished(self):
        with self._lock:
            self._jobs = [j for j in self._jobs if j.status in ("queued", "downloading", "converting")]

    # ------------------------------------------------------------------ YouTube
    def add_youtube(self, url: str, kind: int = video.MOVIE) -> list[dict]:
        import yt_dlp

        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": "in_playlist",
                               "skip_download": True}) as ydl:
            try:
                info = ydl.extract_info(url, download=False)
            except yt_dlp.utils.DownloadError as e:
                raise ValueError(_clean_ytdlp_error(e)) from e
        entries = info.get("entries")
        items = list(entries) if entries is not None else [info]
        known = self._known_sources()
        jobs = []
        for e in items:
            if not e:
                continue
            vid = e.get("id")
            link = e.get("webpage_url") or e.get("url") or url
            if entries is not None and vid and not str(link).startswith("http"):
                link = f"https://www.youtube.com/watch?v={vid}"
            label = e.get("title") or vid or link
            if f"youtube:{vid}" in known:
                jobs.append(self._add(source="youtube", ref=link, label=label, kind=kind, status="skipped",
                                      error="already in your library").public())
                continue
            jobs.append(self._add(source="youtube", ref=link, label=label, kind=kind).public())
        log.info("Queued %d video(s) from %s", len(jobs), info.get("title") or url)
        return jobs

    def _run_youtube(self, j: Job, work: Path) -> Path:
        import yt_dlp

        def hook(d):
            if j.id in self._cancel:
                raise _Cancelled()
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                if total:
                    j.progress = min(d.get("downloaded_bytes", 0) / total, 1.0)

        opts = {
            "quiet": True, "no_warnings": True, "noplaylist": True, "noprogress": True,
            # small source is plenty for a 640x360 screen and saves bandwidth
            "format": "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b",
            "outtmpl": str(work / "%(id)s.%(ext)s"), "writethumbnail": True,
            "progress_hooks": [hook], "concurrent_fragment_downloads": 4,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            try:
                info = ydl.extract_info(j.ref, download=True)
            except yt_dlp.utils.DownloadError as e:
                if isinstance(e.exc_info[1] if e.exc_info else None, _Cancelled) or j.id in self._cancel:
                    raise _Cancelled() from e
                raise RuntimeError(_clean_ytdlp_error(e)) from e
        vid = info["id"]
        src = next((p for p in work.iterdir() if p.stem == vid and p.suffix.lower() not in
                    (".webp", ".jpg", ".jpeg", ".png", ".part")), None)
        if src is None:
            raise RuntimeError("yt-dlp finished but no video file was found")
        thumb = next((p for p in work.iterdir() if p.suffix.lower() in (".webp", ".jpg", ".jpeg", ".png")), None)
        title = info.get("title") or vid
        j.label = title
        up = info.get("upload_date") or ""
        j.meta.update(title=title, artist=info.get("uploader") or info.get("channel") or "",
                      year=int(up[:4]) if up[:4].isdigit() else 0, description=info.get("description") or "",
                      cover=video.to_jpeg(thumb.read_bytes()) if thumb else None, source=f"youtube:{vid}",
                      genre="YouTube")
        sub = "YouTube" if j.kind != video.MUSIC_VIDEO else "Music Videos"
        return src, config.videos_dir() / sub / f"{video.safe_name(title)}{video.VIDEO_EXT}"

    # ------------------------------------------------------------------ Jellyfin
    def _jf(self) -> Jellyfin:
        c = config.load()
        return Jellyfin(c.get("jellyfin_url", ""), c.get("jellyfin_api_key", ""), c.get("jellyfin_user", ""))

    def add_jellyfin(self, ids: list[str]) -> list[dict]:
        jf = self._jf()
        known = self._known_sources()
        jobs = []
        try:
            for iid in ids:
                it = jf.item(iid)
                todo = jf.episodes(iid) if it["type"] == "Series" else [it]
                for e in todo:
                    if e["type"] not in ("Movie", "Episode", "Video", "MusicVideo"):
                        continue
                    label = (f"{e['series']} S{e['season']:02d}E{e['episode']:02d} - {e['name']}"
                             if e["type"] == "Episode" else f"{e['name']}" + (f" ({e['year']})" if e["year"] else ""))
                    kind = {"Episode": video.TV_SHOW, "MusicVideo": video.MUSIC_VIDEO}.get(e["type"], video.MOVIE)
                    if f"jellyfin:{e['id']}" in known:
                        jobs.append(self._add(source="jellyfin", ref=e["id"], label=label, kind=kind,
                                              status="skipped", error="already in your library").public())
                        continue
                    jobs.append(self._add(source="jellyfin", ref=e["id"], label=label, kind=kind, meta={"item": e}).public())
        finally:
            jf.close()
        log.info("Queued %d video(s) from Jellyfin", len(jobs))
        return jobs

    def _run_jellyfin(self, j: Job, work: Path):
        jf = self._jf()
        try:
            e = j.meta.get("item") or jf.item(j.ref)
            cover = video.to_jpeg(jf.image(e["series_id"] if e.get("series_id") else j.ref)) if e.get("has_image") \
                else None
            src = jf.download(j.ref, work / "source.bin", transcode=config.load().get("jellyfin_server_transcode", True),
                              progress=lambda got, total: setattr(j, "progress", got / total if total else 0.0),
                              cancel=lambda: j.id in self._cancel)
        except JellyfinError as ex:
            if str(ex) == "cancelled":
                raise _Cancelled() from ex
            raise RuntimeError(str(ex)) from ex
        finally:
            jf.close()
        j.meta.update(title=e["name"], year=e["year"], description=e["overview"], genre=e["genre"],
                      cover=cover, source=f"jellyfin:{j.ref}", show=e["series"], season=e["season"],
                      episode=e["episode"], network=e["network"],
                      episode_id=f"S{e['season']:02d}E{e['episode']:02d}" if j.kind == video.TV_SHOW else "")
        root = config.videos_dir()
        if j.kind == video.TV_SHOW:
            dst = root / "TV Shows" / video.safe_name(e["series"], "Show") / \
                f"S{e['season']:02d}E{e['episode']:02d} - {video.safe_name(e['name'])}{video.VIDEO_EXT}"
        else:
            name = e["name"] + (f" ({e['year']})" if e["year"] else "")
            dst = root / "Movies" / f"{video.safe_name(name)}{video.VIDEO_EXT}"
        return src, dst

    # ------------------------------------------------------------------ worker
    def _next(self) -> Job | None:
        with self._lock:
            return next((j for j in self._jobs if j.status == "queued"), None)

    def _worker(self):
        while True:
            j = self._next()
            if j is None:
                self._wake.wait(5)
                self._wake.clear()
                continue
            work = Path(tempfile.mkdtemp(prefix="podbridge-video-"))
            try:
                j.status, j.progress = "downloading", 0.0
                src, dst = (self._run_youtube if j.source == "youtube" else self._run_jellyfin)(j, work)
                j.status, j.progress = "converting", 0.0
                staged = work / ("out" + video.VIDEO_EXT)
                video.make_ipod_ready(src, staged, progress=lambda f: setattr(j, "progress", f),
                                      cancel=lambda: j.id in self._cancel)
                m = j.meta
                video.write_tags(staged, title=m["title"], kind=j.kind, artist=m.get("artist", ""),
                                 year=m.get("year", 0), description=m.get("description", ""),
                                 show=m.get("show", ""), season=m.get("season", 0), episode=m.get("episode", 0),
                                 episode_id=m.get("episode_id", ""), network=m.get("network", ""),
                                 genre=m.get("genre", ""), cover=m.get("cover"), source=m["source"])
                dst = video.unique_path(dst)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(staged), dst)
                t0 = time.time() - 60          # past the library's "still being written" window
                import os
                os.utime(dst, (t0, t0))
                j.status, j.progress, j.path = "done", 1.0, str(dst)
                log.info("Video ready: %s (%.0f MB)", dst.name, dst.stat().st_size / 2**20)
                self._on_done()
            except (_Cancelled, video.ConvertError) as e:
                if isinstance(e, _Cancelled) or str(e) == "cancelled":
                    j.status, j.error = "cancelled", ""
                else:
                    j.status, j.error = "error", str(e)
                    log.error("Video %s failed: %s", j.label, e)
            except Exception as e:
                j.status, j.error = "error", str(e) or e.__class__.__name__
                log.exception("Video %s failed", j.label)
            finally:
                self._cancel.discard(j.id)
                j.meta.pop("cover", None)
                shutil.rmtree(work, ignore_errors=True)


def _clean_ytdlp_error(e: Exception) -> str:
    s = str(e)
    s = s.replace("\x1b[0;31mERROR:\x1b[0m ", "").replace("ERROR: ", "")
    return s.strip()[:300]
