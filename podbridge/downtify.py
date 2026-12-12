"""Run and drive a local Downtify server (https://github.com/henriquesebastiao/downtify).

Downtify downloads from Spotify / YouTube / YouTube Music links (audio matched on
YouTube Music via yt-dlp) and tags each song with title, artists, album, year, track
numbers, cover art and lyrics. We run it bound to 127.0.0.1 with auth off and point its
DOWNLOAD_DIR at <library>/Downtify, so finished songs land straight in the library.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from pathlib import Path

import httpx

from . import config

log = logging.getLogger("podbridge.downtify")
_NO_WINDOW = 0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0

# Settings we enforce on Downtify: MP3 320 (best for iPods), full tags, art + lyrics.
DOWNTIFY_SETTINGS = {
    "format": "mp3",
    "bitrate": "320",
    "download_lyrics": True,
    "lyrics_synced_only": False,
    "download_cover_art": True,
    "organize_by_artist": True,
    "organize_by_album": True,
    "generate_m3u": False,
}


COOKIE_BROWSERS = ("firefox", "chrome", "edge", "brave", "chromium", "opera", "vivaldi")


class Downtify:
    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.status = "stopped"
        self.error: str | None = None
        self._lock = threading.Lock()
        self._configured = False

    # ------------------------------------------------------------------ process
    @property
    def home(self) -> Path:
        return Path(config.load()["downtify_dir"])

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{config.load()['downtify_port']}"

    def installed(self) -> bool:
        return (self.home / "main.py").exists() and self._python().exists()

    def _python(self) -> Path:
        if os.name == "nt":
            return self.home / ".venv" / "Scripts" / "python.exe"
        return self.home / ".venv" / "bin" / "python"

    def healthy(self) -> bool:
        try:
            return httpx.get(f"{self.base}/api/health", timeout=2).status_code == 200
        except httpx.HTTPError:
            return False

    def start(self) -> None:
        with self._lock:
            if self.healthy():
                self.status = "running"
                self._configure()
                return
            if not self.installed():
                self.status = "not installed"
                self.error = "Downtify isn't installed. Run setup.bat (setup.sh on macOS / Linux) in the PodBridge folder."
                return
            if self.proc and self.proc.poll() is None:
                # ours, but not answering (e.g. it lost the port): replace it
                self.proc.terminate()
                try:
                    self.proc.wait(10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            data = config.APP_DIR / "downtify-data"
            data.mkdir(parents=True, exist_ok=True)
            dist = self.home / "frontend" / "dist"
            if not dist.exists():
                dist.mkdir(parents=True, exist_ok=True)
                (dist / "index.html").write_text("<p>Downtify web UI not built. Use PodBridge.</p>")
            env = dict(os.environ)
            env.update({
                "HOST": "127.0.0.1",
                "DOWNTIFY_PORT": str(config.load()["downtify_port"]),
                "DOWNLOAD_DIR": str(config.downloads_dir()),
                "DATABASE_DIR": str(data),
                "WEB_GUI_LOCATION": str(dist),
                "DOWNTIFY_DISABLE_AUTH": "true",   # only reachable from this PC (127.0.0.1)
                "PYTHONIOENCODING": "utf-8",
            })
            browser = config.load().get("cookies_browser") or ""
            if browser in COOKIE_BROWSERS:
                env["DOWNTIFY_COOKIES_FROM_BROWSER"] = browser   # yt-dlp's cookiesfrombrowser
            else:
                env.pop("DOWNTIFY_COOKIES_FROM_BROWSER", None)
            logf = open(config.APP_DIR / "downtify.log", "ab")
            self.proc = subprocess.Popen([str(self._python()), "main.py"], cwd=self.home, env=env,
                                         stdout=logf, stderr=subprocess.STDOUT, creationflags=_NO_WINDOW)
            _kill_with_us(self.proc)
            self.status = "starting"
        for _ in range(90):
            if self.proc.poll() is not None:
                if self.healthy():
                    # another Downtify already holds the port (e.g. left over from a restart): use it
                    self.status = "running"
                    self.error = None
                    self._configure()
                    return
                self.status = "crashed"
                self.error = f"Downtify exited (code {self.proc.returncode}); see downtify.log"
                log.error(self.error)
                return
            if self.healthy():
                self.status = "running"
                self.error = None
                log.info("Downtify running at %s", self.base)
                self._configure()
                return
            time.sleep(1)
        self.status = "starting"

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.status = "stopped"

    def restart(self) -> None:
        """Start Downtify again (it reads the cookie browser only when it launches)."""
        self.stop()
        self._configured = False
        self.start()

    def _configure(self) -> None:
        if self._configured:
            return
        try:
            r = httpx.post(f"{self.base}/api/settings/update", json=DOWNTIFY_SETTINGS, timeout=15)
            r.raise_for_status()
            self._configured = True
        except httpx.HTTPError as e:
            log.warning("could not apply Downtify settings: %s", e)

    # ------------------------------------------------------------------ API
    def _ensure(self):
        if not self.healthy():
            self.start()
        if not self.healthy():
            raise RuntimeError(self.error or "Downtify is not running")

    def resolve(self, url: str) -> dict:
        self._ensure()
        r = httpx.get(f"{self.base}/api/url/resolve", params={"url": url}, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(_detail(r))
        return r.json()

    def download(self, url: str) -> dict:
        """Queue every track behind a Spotify/YouTube track, album or playlist link."""
        info = self.resolve(url)
        songs = info.get("tracks") or []
        if not songs:
            if info.get("kind") == "artist":
                raise RuntimeError("That's an artist link — paste an album, playlist or song link instead.")
            raise RuntimeError("No songs found at that link.")
        body = {"songs": songs, "generate_m3u": False, "skip_if_in_library": True}
        if info.get("kind") in ("playlist", "album"):
            body["playlist_url"] = url
        r = httpx.post(f"{self.base}/api/download/batch", json=body, timeout=120)
        if r.status_code >= 400:
            raise RuntimeError(_detail(r))
        res = r.json()
        return {"name": info.get("name") or "", "kind": info.get("kind"), "queued": res.get("count", 0),
                "already": len(res.get("already_in_library") or []), "songs": songs}

    def preview(self, url: str) -> dict:
        """What a link points to (song / album / playlist), without downloading anything."""
        info = self.resolve(url)
        out = {"kind": info.get("kind") or "", "name": info.get("name") or "",
               "count": len(info.get("tracks") or [])}
        if out["count"] == 1:
            s = info["tracks"][0]
            out["song"] = {"title": s.get("name") or "", "artists": ", ".join(s.get("artists") or []),
                           "album": s.get("album_name") or "", "cover": s.get("cover_url") or "",
                           "year": s.get("year") or "", "duration": int(s.get("duration") or 0),
                           "explicit": bool(s.get("explicit")), "url": s.get("url") or ""}
        return out

    # YouTube sometimes answers "Sign in to confirm you're not a bot" and refuses the audio download;
    # a cookies.txt from a signed-in browser makes Downtify's requests look like yours.
    def cookies_status(self) -> dict:
        self._ensure()
        r = httpx.get(f"{self.base}/api/cookies", timeout=15)
        if r.status_code >= 400:
            raise RuntimeError(_detail(r))
        d = r.json()
        return {"configured": bool(d.get("configured")), "message": (d.get("health") or {}).get("message") or ""}

    def set_cookies(self, data: bytes) -> dict:
        self._ensure()
        r = httpx.post(f"{self.base}/api/cookies", content=data, headers={"Content-Type": "text/plain"},
                       timeout=30)
        if r.status_code >= 400:
            raise RuntimeError(_detail(r))
        return self.cookies_status()

    def clear_cookies(self) -> dict:
        self._ensure()
        r = httpx.delete(f"{self.base}/api/cookies", timeout=15)
        if r.status_code >= 400:
            raise RuntimeError(_detail(r))
        return self.cookies_status()

    def search(self, query: str) -> list[dict]:
        """Songs matching a text search (YouTube Music catalogue via Downtify)."""
        self._ensure()
        r = httpx.get(f"{self.base}/api/songs/search", params={"query": query}, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(_detail(r))
        return [s for s in r.json() if isinstance(s, dict) and s.get("name")]

    def download_songs(self, songs: list[dict]) -> dict:
        """Queue songs picked from search() results."""
        self._ensure()
        r = httpx.post(f"{self.base}/api/download/batch",
                       json={"songs": songs, "generate_m3u": False, "skip_if_in_library": True}, timeout=120)
        if r.status_code >= 400:
            raise RuntimeError(_detail(r))
        res = r.json()
        return {"name": "", "kind": "search", "queued": res.get("count", 0),
                "already": len(res.get("already_in_library") or [])}

    def forget_deleted(self, files: list[str]) -> None:
        """Tell Downtify that songs were deleted behind its back.

        It remembers what it downloaded (and "skip if in library" trusts that), so a song deleted by
        PodBridge would otherwise count as already downloaded and refuse to download again. Best
        effort: Downtify may not be running, in which case it re-reads the folder when it starts.
        """
        if self.status != "running" or not files:
            return
        try:
            httpx.request("DELETE", f"{self.base}/delete/batch", json={"files": files}, timeout=30)
            httpx.post(f"{self.base}/api/library/reconcile", timeout=60)
        except httpx.HTTPError as e:
            log.warning("could not tell Downtify about deleted songs: %s", e)

    def queue(self) -> list[dict]:
        if self.status != "running":
            return []
        try:
            r = httpx.get(f"{self.base}/api/queue", timeout=10)
            if r.status_code != 200:
                return []
            out = []
            for j in r.json():
                s = j.get("song") or {}
                out.append({"title": s.get("name") or s.get("title") or "", "artist": ", ".join(
                    s.get("artists") or []) if isinstance(s.get("artists"), list) else (s.get("artist") or ""),
                    "status": j.get("status"), "progress": j.get("progress") or 0,
                    "message": j.get("message") or "", "cover": s.get("cover_url") or ""})
            return out
        except (httpx.HTTPError, ValueError):
            return []


_job = None


def _kill_with_us(proc: subprocess.Popen) -> None:
    """Put the Downtify process in a Windows job object that is closed (killing it)
    when PodBridge exits for any reason, so no orphan server is left running."""
    global _job
    if os.name != "nt":                       # no job objects: stop it when we exit normally
        import atexit
        atexit.register(lambda: proc.poll() is None and proc.terminate())
        return
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.OpenProcess.restype = wintypes.HANDLE
        if _job is None:
            _job = k32.CreateJobObjectW(None, None)

            class BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class IO(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

            class EXT(ctypes.Structure):
                _fields_ = [("Basic", BASIC), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                            ("PeakJobMemoryUsed", ctypes.c_size_t)]

            info = EXT()
            info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            k32.SetInformationJobObject(wintypes.HANDLE(_job), 9, ctypes.byref(info), ctypes.sizeof(info))
        h = k32.OpenProcess(0x0001 | 0x0100, False, proc.pid)  # PROCESS_TERMINATE | SET_QUOTA
        k32.AssignProcessToJobObject(wintypes.HANDLE(_job), wintypes.HANDLE(h))
        k32.CloseHandle(wintypes.HANDLE(h))
    except Exception as e:  # not fatal: we also stop it on normal exit
        log.debug("job object setup failed: %s", e)


def _detail(r: httpx.Response) -> str:
    try:
        d = r.json().get("detail")
        return d if isinstance(d, str) else str(d)
    except ValueError:
        return f"HTTP {r.status_code}"
