"""Minimal Jellyfin client: browse/search movies and shows, fetch posters, download video.

Auth is an API key (Jellyfin Dashboard -> API Keys) plus the user whose library to show.
Downloads ask the server to transcode to roughly the nano's format first, which keeps
multi-GB movies down to a few hundred MB on the wire; PodBridge then makes the final
iPod-exact .m4v locally.
"""
from __future__ import annotations

import logging
from pathlib import Path

import httpx

log = logging.getLogger("podbridge.jellyfin")

CLIENT = 'MediaBrowser Client="PodBridge", Device="PodBridge", DeviceId="podbridge", Version="1.0"'
FIELDS = "Overview,ProductionYear,RunTimeTicks,SeriesName,ParentIndexNumber,IndexNumber,PremiereDate,Genres,Studios"


_NO_SERVER_TRANSCODE: set[str] = set()   # servers whose transcode stream came back empty


class JellyfinError(RuntimeError):
    pass


class Jellyfin:
    def __init__(self, url: str, api_key: str, user: str = ""):
        if not url or not api_key:
            raise JellyfinError("Set your Jellyfin server address and API key in Settings first.")
        self.url = url.rstrip("/")
        if not self.url.startswith(("http://", "https://")):
            self.url = "http://" + self.url
        self.key = api_key.strip()
        self.user_name = user.strip()
        self._uid: str | None = None
        self.http = httpx.Client(base_url=self.url, timeout=30, follow_redirects=True,
                                 headers={"Authorization": f'{CLIENT}, Token="{self.key}"'})

    def close(self):
        self.http.close()

    def _get(self, path: str, **params):
        try:
            r = self.http.get(path, params={k: v for k, v in params.items() if v not in (None, "")})
        except httpx.HTTPError as e:
            raise JellyfinError(f"Can't reach Jellyfin at {self.url}: {e}") from e
        if r.status_code == 401:
            raise JellyfinError("Jellyfin rejected the API key (401). Check it in Settings.")
        if r.status_code >= 400:
            raise JellyfinError(f"Jellyfin error {r.status_code} on {path}")
        return r.json()

    # ------------------------------------------------------------------ users
    def users(self) -> list[dict]:
        return [{"id": u["Id"], "name": u["Name"]} for u in self._get("/Users")]

    @property
    def uid(self) -> str:
        if self._uid is None:
            users = self.users()
            if not users:
                raise JellyfinError("This Jellyfin server has no users")
            pick = next((u for u in users if u["name"].lower() == self.user_name.lower()), None) \
                if self.user_name else None
            if self.user_name and pick is None:
                raise JellyfinError(f"No Jellyfin user named {self.user_name!r}")
            self._uid = (pick or users[0])["id"]
        return self._uid

    def music_libraries(self) -> list[dict]:
        """Jellyfin's music libraries and the folders they read from (as the server sees them)."""
        out = []
        for f in self._get("/Library/VirtualFolders"):
            if (f.get("CollectionType") or "").lower() == "music":
                out.append({"name": f.get("Name", ""), "paths": f.get("Locations") or []})
        return out

    def refresh_library(self) -> None:
        """Ask the server to rescan its libraries (needs an administrator's API key)."""
        try:
            r = self.http.post("/Library/Refresh")
        except httpx.HTTPError as e:
            raise JellyfinError(f"Can't reach Jellyfin at {self.url}: {e}") from e
        if r.status_code in (401, 403):
            raise JellyfinError("Jellyfin wouldn't start a library scan: the API key needs to belong to an administrator.")
        if r.status_code >= 400:
            raise JellyfinError(f"Jellyfin error {r.status_code} on /Library/Refresh")

    # ------------------------------------------------------------------ browse
    @staticmethod
    def _item(i: dict) -> dict:
        t = i.get("Type")
        return {
            "id": i["Id"], "type": t, "name": i.get("Name", ""), "year": i.get("ProductionYear") or 0,
            "overview": i.get("Overview") or "", "series": i.get("SeriesName") or "",
            "season": i.get("ParentIndexNumber") or 0, "episode": i.get("IndexNumber") or 0,
            "runtime_s": int((i.get("RunTimeTicks") or 0) / 1e7),
            "genre": (i.get("Genres") or [""])[0],
            "network": ((i.get("Studios") or [{}])[0] or {}).get("Name", ""),
            "series_id": i.get("SeriesId") if i.get("SeriesPrimaryImageTag") else "",
            "has_image": bool((i.get("ImageTags") or {}).get("Primary") or i.get("SeriesPrimaryImageTag")),
            "count": i.get("ChildCount") or i.get("RecursiveItemCount") or 0,
        }

    def search(self, term: str = "", types: str = "Movie,Series", limit: int = 60, start: int = 0) -> dict:
        res = self._get(f"/Users/{self.uid}/Items", searchTerm=term or None, IncludeItemTypes=types,
                        Recursive="true", Fields=FIELDS, SortBy="SortName", SortOrder="Ascending",
                        Limit=limit, StartIndex=start, ImageTypeLimit=1, EnableTotalRecordCount="true")
        return {"total": res.get("TotalRecordCount", 0), "items": [self._item(i) for i in res.get("Items", [])]}

    def episodes(self, series_id: str) -> list[dict]:
        res = self._get(f"/Shows/{series_id}/Episodes", userId=self.uid, Fields=FIELDS)
        return [self._item(i) for i in res.get("Items", [])]

    def item(self, item_id: str) -> dict:
        return self._item(self._get(f"/Users/{self.uid}/Items/{item_id}", Fields=FIELDS))

    def image(self, item_id: str, max_width: int = 600) -> bytes | None:
        try:
            r = self.http.get(f"/Items/{item_id}/Images/Primary", params={"maxWidth": max_width, "quality": 90})
        except httpx.HTTPError:
            return None
        return r.content if r.status_code == 200 and r.content else None

    # ------------------------------------------------------------------ download
    def download(self, item_id: str, dest: Path, *, transcode: bool = True, progress=None, cancel=None) -> Path:
        """Download a video to dest (any container; caller converts). Tries a server-side
        transcode first (small), falls back to the original file."""
        attempts = []
        if transcode and self.url not in _NO_SERVER_TRANSCODE:
            attempts.append(("transcoded", f"/Videos/{item_id}/stream.mp4", {
                "static": "false", "container": "mp4", "videoCodec": "h264", "audioCodec": "aac",
                "maxWidth": 640, "maxHeight": 480, "videoBitRate": 1_400_000, "audioBitRate": 128_000,
                "audioChannels": 2, "maxFramerate": 30, "profile": "baseline", "level": "30",
                "deviceId": "podbridge", "mediaSourceId": item_id}))
        attempts.append(("original", f"/Items/{item_id}/Download", {}))
        last = None
        for label, path, params in attempts:
            try:
                return self._stream_to(path, params, dest, progress, cancel)
            except JellyfinError as e:
                if str(e) == "cancelled":
                    raise
                last = e
                if label == "transcoded":
                    # some servers answer progressive transcodes with an empty 200; don't retry it
                    # for every video this session, just fetch originals and convert locally
                    _NO_SERVER_TRANSCODE.add(self.url)
                    log.info("Jellyfin couldn't shrink the video on the server (%s); "
                             "downloading the original and converting it here instead", e)
                else:
                    log.warning("Jellyfin download failed: %s", e)
        raise last or JellyfinError("download failed")

    def _stream_to(self, path, params, dest: Path, progress, cancel) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        try:
            with self.http.stream("GET", path, params=params, timeout=httpx.Timeout(30, read=600)) as r:
                if r.status_code >= 400:
                    raise JellyfinError(f"HTTP {r.status_code}")
                total = int(r.headers.get("content-length") or 0)
                got = 0
                with open(tmp, "wb") as f:
                    for chunk in r.iter_bytes(1 << 20):
                        if cancel and cancel():
                            raise JellyfinError("cancelled")
                        f.write(chunk)
                        got += len(chunk)
                        if progress:
                            progress(got, total)
            if got < 1024:
                raise JellyfinError("server sent an empty file")
        except httpx.HTTPError as e:
            tmp.unlink(missing_ok=True)
            raise JellyfinError(str(e)) from e
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        tmp.replace(dest)
        return dest
