"""HTTP API + UI (served on 127.0.0.1 only)."""
from __future__ import annotations

import hashlib
import logging
import re
import threading
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from . import config, gdmusic, metadata, newgrounds, playable
from .core import App
from .downtify import COOKIE_BROWSERS
from .sync import SUPPORTED

log = logging.getLogger("podbridge.server")
UI_DIR = Path(__file__).parent / "ui"


class CopyIn(BaseModel):
    target: int
    paths: list[str] = []
    playlist: int | None = None


class LibraryIn(BaseModel):
    name: str = ""
    id: int | None = None


class UrlIn(BaseModel):
    url: str
    add_playlist: bool = False      # also make a PodBridge playlist from a playlist link


class YouTubeIn(BaseModel):
    url: str
    kind: int = 2          # 2 movie, 32 music video


class JellyfinIn(BaseModel):
    ids: list[str]


class DecisionIn(BaseModel):
    action: str
    fields: list[str] | None = None


class IpodAppIn(BaseModel):
    serial: str
    bundle: str


class PathsIn(BaseModel):
    paths: list[str]


class SongsIn(BaseModel):
    songs: list[dict]


class EditIn(BaseModel):
    paths: list[str]
    fields: dict = {}
    lyrics: str | None = None       # "" removes the lyrics
    cover: str | None = None        # base64 image; "" removes the cover


class PlaylistIn(BaseModel):
    name: str | None = None
    items: list[str] | None = None


def create(app_core: App) -> FastAPI:
    api = FastAPI(title="PodBridge", docs_url=None, redoc_url=None)
    core = app_core

    @api.middleware("http")
    async def same_origin_only(request, call_next):
        # Block other websites open in your browser from poking the local API.
        origin = request.headers.get("origin")
        if request.method != "GET" and origin and not origin.startswith(
                ("http://127.0.0.1", "http://localhost")):
            return Response("forbidden", status_code=403)
        return await call_next(request)

    @api.get("/")
    def index():
        return FileResponse(UI_DIR / "index.html", headers={"Cache-Control": "no-store"})

    @api.get("/player.js")
    def player_js():
        return FileResponse(UI_DIR / "player.js", media_type="text/javascript", headers={"Cache-Control": "no-store"})

    @api.get("/player.css")
    def player_css():
        return FileResponse(UI_DIR / "player.css", media_type="text/css", headers={"Cache-Control": "no-store"})

    @api.get("/favicon.ico")
    def favicon():
        return FileResponse(UI_DIR / "icon.ico", media_type="image/x-icon", headers={"Cache-Control": "max-age=3600"})

    @api.get("/icon.png")
    def icon_png():
        return FileResponse(UI_DIR / "icon-512.png", headers={"Cache-Control": "max-age=3600"})

    def _ipod_dict(i):
        d = i.as_dict()
        lib_id = core.state.device_library(i.serial)
        names = {l["id"]: l["name"] for l in core.state.libraries()}
        d.update(library_id=lib_id, library_name=names.get(lib_id, ""), needs_library=lib_id is None,
                 supported=i.kind in SUPPORTED)
        return d

    @api.get("/api/status")
    def status():
        return {
            "ipods": [_ipod_dict(i) for i in list(core.ipods.values())],
            "libraries": core.state.libraries(),
            "active_library": config.current_library_id(),
            "sync": core.sync.progress,
            "eject_after": {d: a["why"] for d, a in core.eject_armed.items()},
            "downtify": {"status": core.downtify.status, "error": core.downtify.error,
                         "url": core.downtify.base},
            "library": {"root": str(core.library.root), "count": len(core.library.tracks()),
                        "version": core.library.version},
            "events": list(core.events)[-80:],
        }

    @api.get("/api/library")
    def library():
        out = []
        for t in core.library.tracks():
            out.append({k: t[k] for k in ("path", "title", "artist", "album", "year", "genre", "track",
                                          "duration_ms", "has_cover", "has_lyrics", "ext")})
        # which library songs are on which known iPod
        on = {}
        for row in core.state.q("SELECT path, device FROM links"):
            on.setdefault(row["path"], []).append(row["device"])
        gone = _removed_paths()
        for t in out:
            t["on_ipods"] = on.get(t["path"], [])
            t["removed"] = t["path"].lower() in gone
        return out

    def _removed_paths() -> set[str]:
        return {e["path"].lower() for e in core.state.exclusions()}

    @api.post("/api/ipod/remove")
    def ipod_remove(body: PathsIn):
        """Take these library items off the iPod(s) at the next sync; the library keeps them."""
        links = {}
        for row in core.state.q("SELECT path, device FROM links"):
            links.setdefault(row["path"].lower(), set()).add(row["device"])
        connected = {i.serial for i in core.ipods.values()}
        known = {r["device"] for r in core.state.q("SELECT device FROM devices")}
        n = 0
        for p in body.paths:
            devs = links.get(p.lower()) or connected or known
            for d in devs:
                core.state.exclude(d, [p])
            n += bool(devs)
        _changed()
        log.info("Marked %d item(s) to be removed from the iPod at the next sync", n)
        return {"marked": n}

    @api.post("/api/ipod/restore")
    def ipod_restore(body: PathsIn):
        """Undo a removal: the items go back on the iPod at the next sync."""
        devs = {e["device"] for e in core.state.exclusions()}
        for d in devs:
            core.state.include(d, body.paths)
        _changed()
        return {"restored": len(body.paths)}

    @api.get("/api/cover")
    def cover(path: str):
        p = Path(path)
        if not _in_any_library(p):
            raise HTTPException(404)
        data = metadata.get_cover(p)
        if not data:
            raise HTTPException(404)
        etag = hashlib.md5(data[:4096]).hexdigest()
        return Response(data, media_type="image/png" if data[:4] == b"\x89PNG" else "image/jpeg",
                        headers={"Cache-Control": "max-age=86400", "ETag": etag})

    @api.get("/api/track")
    def track(path: str):
        p = Path(path)
        if not _in_library(p) or not p.exists():
            raise HTTPException(404)
        info = metadata.read_info(p)
        return info

    @api.post("/api/track/edit")
    def track_edit(body: EditIn):
        """Hand-edit tags (and lyrics / cover) of one or more library songs."""
        import base64
        paths = [Path(p) for p in body.paths]
        if not paths or any(not _in_library(p) for p in paths):
            raise HTTPException(404, "Song not found in the library")
        cover = None
        if body.cover is not None:
            try:
                cover = base64.b64decode(body.cover.split(",", 1)[-1]) if body.cover else b""
            except Exception:
                raise HTTPException(400, "That image couldn't be read")
            if cover and cover[:3] != b"\xff\xd8\xff" and cover[:8] != b"\x89PNG\r\n\x1a\n":
                raise HTTPException(400, "Cover art must be a JPEG or PNG image")
            if len(cover) > 12 * 2**20:
                raise HTTPException(400, "That image is too large (12 MB max)")
        try:
            infos = core.edit_tracks([str(p) for p in paths], body.fields, body.lyrics, cover)
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        return {"edited": len(infos), "tracks": infos}

    @api.get("/api/audio")
    def audio(path: str, transcode: bool = False):
        """A song for the player. Any library's: the queue outlives switching libraries."""
        p = Path(path)
        if not _in_any_library(p) or not p.exists() or p.suffix.lower() not in metadata.AUDIO_EXTS:
            raise HTTPException(404)
        if transcode:           # the browser couldn't decode it (ALAC, AIFF, ...)
            try:
                p = playable.as_mp3(p)
            except RuntimeError as e:
                raise HTTPException(415, str(e))
        return FileResponse(p)

    @api.get("/api/resolve")
    def resolve(url: str):
        """What a pasted link is (song / album / playlist) and how many songs it holds."""
        url = url.strip()
        if not url.startswith(("http://", "https://")):
            raise HTTPException(400, "Paste a Spotify, YouTube or Newgrounds link")
        try:
            if newgrounds.is_newgrounds(url):
                return newgrounds.preview(url)
            return core.downtify.preview(url)
        except RuntimeError as e:
            raise HTTPException(400, str(e))

    # ------------------------------------------------------------------ Geometry Dash's music library
    @api.get("/api/gd/songs")
    def gd_songs(q: str = "", tag: str = "", offset: int = 0):
        try:
            return gdmusic.search(q, tag, max(0, offset))
        except RuntimeError as e:
            raise HTTPException(502, str(e))

    @api.post("/api/gd/download/{song_id}")
    def gd_download(song_id: int):
        try:
            got = gdmusic.download(song_id)
        except RuntimeError as e:
            raise HTTPException(400, str(e))
        core.library.scan()
        return got

    @api.post("/api/download")
    def download(body: UrlIn):
        url = body.url.strip()
        if not url.startswith(("http://", "https://")):
            raise HTTPException(400, "Paste a Spotify, YouTube or Newgrounds link")
        if newgrounds.is_newgrounds(url):
            try:
                got = newgrounds.download(url)
            except RuntimeError as e:
                raise HTTPException(400, str(e))
            core.library.scan()
            return {"name": got["title"], "kind": "track", "queued": 1, "already": 0}
        try:
            res = core.downtify.download(url)
        except RuntimeError as e:
            raise HTTPException(400, str(e))
        songs = res.pop("songs", [])
        log.info("Queued %d song(s) from %s%s", res["queued"], res["name"] or url,
                 f" ({res['already']} already in library)" if res["already"] else "")
        if body.add_playlist and songs:
            res["playlist"] = core.follow_playlist(res["name"] or "Playlist", songs)
            log.info("Playlist '%s' will be filled as the songs arrive", res["name"])
        return res

    # ------------------------------------------------------------------ deleting songs
    @api.post("/api/songs/delete")
    def songs_delete(body: PathsIn):
        """Delete songs from the library (Recycle Bin) and from the iPod(s) at the next sync."""
        if not body.paths:
            raise HTTPException(400, "Pick at least one song")
        return core.delete_songs(body.paths)

    @api.get("/api/songs/removed")
    def songs_removed():
        paths = core.removed_songs()
        return {"count": len(paths)}

    @api.post("/api/songs/purge-removed")
    def songs_purge_removed():
        """Delete every library song that was taken off the iPod."""
        return core.delete_songs(core.removed_songs())

    @api.get("/api/search")
    def search(q: str):
        q = q.strip()
        if not q:
            return []
        try:
            songs = core.downtify.search(q)
        except RuntimeError as e:
            raise HTTPException(502, str(e))
        import re
        have = {t["key"] for t in core.state.all_tracks()}

        def base(s):
            return re.sub(r"\s*[\(\[].*?[\)\]]", "", s or "")

        out = []
        for s in songs:
            artists = s.get("artists") or []
            first = artists[0] if artists else ""
            keys = {metadata.match_key(first, s["name"]), metadata.match_key(first, base(s["name"])),
                    metadata.match_key(", ".join(artists), s["name"])}
            out.append({"title": s["name"], "artists": ", ".join(artists), "album": s.get("album_name") or "",
                        "cover": s.get("cover_url") or "", "duration_ms": int(s.get("duration") or 0) * 1000,
                        "explicit": bool(s.get("explicit")), "url": s.get("url") or "",
                        "in_library": bool(keys & have), "song": s})
        return out

    @api.post("/api/search/download")
    def search_download(body: SongsIn):
        if not body.songs:
            raise HTTPException(400, "Pick at least one song")
        try:
            res = core.downtify.download_songs(body.songs)
        except RuntimeError as e:
            raise HTTPException(400, str(e))
        names = ", ".join(s.get("name", "") for s in body.songs[:3]) + ("…" if len(body.songs) > 3 else "")
        log.info("Queued %d song(s) from search: %s", res["queued"], names)
        return res

    @api.get("/api/cookies")
    def cookies_get():
        try:
            return core.downtify.cookies_status()
        except RuntimeError as e:
            raise HTTPException(502, str(e))

    @api.post("/api/cookies")
    async def cookies_set(request: Request):
        """The raw body is a Netscape cookies.txt exported from a browser signed in to YouTube."""
        data = await request.body()
        if not data.strip():
            raise HTTPException(400, "That file is empty")
        import asyncio
        try:
            return await asyncio.to_thread(core.downtify.set_cookies, data)
        except RuntimeError as e:
            raise HTTPException(400, str(e))

    @api.delete("/api/cookies")
    def cookies_clear():
        try:
            return core.downtify.clear_cookies()
        except RuntimeError as e:
            raise HTTPException(400, str(e))

    @api.get("/api/queue")
    def queue():
        return core.downtify.queue()

    # ------------------------------------------------------------------ videos
    @api.get("/api/videos")
    def videos():
        on = {}
        for row in core.state.q("SELECT path, device FROM links WHERE key LIKE 'video|%'"):
            on.setdefault(row["path"], []).append(row["device"])
        gone = _removed_paths()
        out = []
        for v in core.library.videos():
            d = {k: v[k] for k in ("path", "title", "artist", "show", "season", "episode", "year", "kind",
                                   "duration_ms", "size", "has_cover", "source")}
            d["on_ipods"] = on.get(v["path"], [])
            d["removed"] = v["path"].lower() in gone
            out.append(d)
        return out

    # ------------------------------------------------------------------ audiobooks
    @api.get("/api/audiobooks")
    def audiobooks():
        on = {}
        for row in core.state.q("SELECT path, device FROM links WHERE key LIKE 'book|%'"):
            on.setdefault(row["path"], []).append(row["device"])
        gone = _removed_paths()
        return [{k: b[k] for k in ("path", "title", "author", "year", "duration_ms", "size", "has_cover")}
                | {"on_ipods": on.get(b["path"], []), "removed": b["path"].lower() in gone}
                for b in core.library.audiobooks()]

    @api.post("/api/audiobooks/upload")
    async def audiobook_upload(request: Request, filename: str, title: str = "", author: str = ""):
        """The file is the raw request body (no multipart), streamed to disk."""
        import secrets

        if Path(filename).suffix.lower() not in core.library.BOOK_EXTS:
            raise HTTPException(400, f"{Path(filename).suffix or 'This file type'} isn't supported. Use "
                                     + ", ".join(sorted(core.library.BOOK_EXTS)))
        tmp = config.audiobooks_dir() / f".upload-{secrets.token_hex(6)}.part"
        try:
            with tmp.open("wb") as f:
                async for chunk in request.stream():
                    f.write(chunk)
            if tmp.stat().st_size == 0:
                raise HTTPException(400, "The file is empty")
            import asyncio
            dest = await asyncio.to_thread(core.library.save_audiobook, tmp, filename, title, author)
        except ValueError as e:
            raise HTTPException(400, str(e))
        finally:
            tmp.unlink(missing_ok=True)
        core._wake.set()
        return {"path": str(dest)}

    @api.get("/api/audiobook/cover")
    def audiobook_cover(path: str):
        p = Path(path)
        if not _in_library(p):
            raise HTTPException(404)
        data = metadata.get_cover(p)
        if not data:
            raise HTTPException(404)
        return Response(data, media_type="image/png" if data[:4] == b"\x89PNG" else "image/jpeg",
                        headers={"Cache-Control": "max-age=86400"})

    # ------------------------------------------------------------------ NanoApps
    @api.get("/api/apps")
    def apps():
        from . import nanoapps
        from .devices import NANO7
        installs: dict[str, list] = {}
        for r in core.state.app_installs():
            installs.setdefault(r["app_id"], []).append(r)
        gone = _removed_paths()
        names = {r["device"]: r["name"] for r in core.state.q("SELECT device, name FROM devices")}
        out = []
        for a in nanoapps.library_apps():
            ins = installs.get(a["id"], [])
            out.append({k: a.get(k) for k in ("id", "name", "version", "category", "tagline", "description",
                                              "author", "source", "slug", "filename", "size", "plan", "skipped",
                                              "has_icon", "store_updated")}
                       | {"path": a["dir"], "removed": a["dir"].lower() in gone,
                          "on_ipods": [names.get(r["device"], r["device"]) for r in ins],
                          "outdated_on": [names.get(r["device"], r["device"]) for r in ins if r["added"] != a["added"]]})
        mine = {d.split("/", 1)[1].lower() for a in nanoapps.library_apps() for _, d in a["plan"]
                if d.lower().startswith("apps/")}
        ipods, ipod_apps = [], []
        for i in core.ipods.values():
            if i.kind != NANO7:
                continue
            ok = nanoapps.nanoapps_present(i.root)
            bundles = nanoapps.installed_bundles(i.root) if ok else []
            ipods.append({"name": i.name, "serial": i.serial, "nanoapps": ok, "bundles": bundles})
            # apps on the iPod that didn't come from PodBridge (built in, or copied by hand)
            for b in bundles:
                if b.lower() not in mine:
                    ipod_apps.append({"device": i.name, "serial": i.serial, "bundle": b,
                                      "name": re.sub(r"\.nanoapps?$", "", b, flags=re.I)})
        return {"apps": out, "ipods": ipods, "ipod_apps": ipod_apps, "guide": nanoapps.GUIDE,
                "categories": nanoapps.CATEGORIES}

    @api.get("/api/app-update")
    def app_update():
        """Is there a newer PodBridge on GitHub?"""
        from . import selfupdate
        info = selfupdate.check()
        if not info or info["sha"] == config.load().get("app_update_skipped"):
            return {"show": False}
        return {"show": True, **info}

    @api.get("/api/changelog")
    def changelog():
        """What changed since the last time the "What's new" popup was shown (once per update)."""
        from . import selfupdate
        info = selfupdate.whats_new(config.load().get("changelog_seen_rev") or "")
        if info is None:
            return {"show": False}
        if not info["entries"]:
            config.save({"changelog_seen_rev": info["to"]})   # nothing to tell (new install, branch switch)
            return {"show": False}
        return {"show": True, **info}

    @api.post("/api/changelog/seen")
    def changelog_seen(body: dict):
        rev = str(body.get("to") or "")
        if rev:
            config.save({"changelog_seen_rev": rev})
        return {"ok": True}

    @api.post("/api/updates/check")
    def updates_check():
        """The "Check for updates" button: look at GitHub right now (PodBridge and the Companion app)."""
        from . import nanoapps, selfupdate
        from .devices import NANO7
        info = selfupdate.check(force=True)
        out = {"app": info, **selfupdate.last_check(), "companion": ""}
        try:
            nanoapps.companion_latest(force=True)
            for i in core.ipods.values():
                if i.kind == NANO7 and nanoapps.companion_installed(i.root):
                    out["companion"] = nanoapps.companion_update_available(i.root) or ""
        except Exception as e:
            log.info("companion check failed: %s", e)
        return out

    @api.post("/api/app-update/skip")
    def app_update_skip(body: dict):
        config.save({"app_update_skipped": str(body.get("sha") or "")})
        return {"ok": True}

    @api.post("/api/app-update/apply")
    def app_update_apply():
        from . import selfupdate
        if core.sync.progress["running"]:
            raise HTTPException(409, "Wait for the sync to finish first.")
        try:
            rev = selfupdate.apply()
        except Exception as e:
            log.exception("update failed")
            raise HTTPException(500, str(e))
        log.info("PodBridge updated to %s; restarting", rev)
        selfupdate.restart(core)
        return {"ok": True, "rev": rev}

    @api.get("/api/companion-promo")
    def companion_promo():
        """Offer the PodBridge Companion app: NanoApps is on a connected nano 7G, the Companion isn't."""
        from . import nanoapps
        from .devices import NANO7
        cfg = config.load()
        for i in core.ipods.values():
            if i.kind != NANO7 or not nanoapps.nanoapps_present(i.root):
                continue
            base = {"show": True, "name": i.name, "serial": i.serial, "url": nanoapps.COMPANION_REPO}
            if not nanoapps.companion_installed(i.root):
                if not cfg.get("companion_promo_hidden"):
                    return base | {"kind": "install"}
            else:
                tag = nanoapps.companion_update_available(i.root, int(cfg.get("update_check_minutes", 60) or 0))
                if tag and tag != cfg.get("companion_update_skipped"):
                    return base | {"kind": "update", "tag": tag}
        return {"show": False}

    @api.post("/api/companion-promo/hide")
    def companion_promo_hide(body: dict | None = None):
        tag = (body or {}).get("skip_update")
        config.save({"companion_update_skipped": str(tag)} if tag else {"companion_promo_hidden": True})
        return {"ok": True}

    @api.post("/api/companion-promo/install")
    def companion_promo_install(body: dict):
        from . import nanoapps
        if core.sync.progress["running"]:
            raise HTTPException(409, "Wait for the sync to finish first.")
        info = next((i for i in core.ipods.values() if i.serial == body.get("serial")), None)
        if info is None:
            raise HTTPException(404, "That iPod isn't connected.")
        try:
            nanoapps.install_companion(info.root)
        except Exception as e:
            log.exception("companion install failed")
            raise HTTPException(502, f"Couldn't install the Companion app: {e}")
        log.info("PodBridge Companion installed on %s", info.name)
        return {"ok": True}

    @api.post("/api/ipod-apps/uninstall")
    def ipod_app_uninstall(body: IpodAppIn):
        """Delete an app from the iPod right now (apps that didn't come from PodBridge)."""
        from . import nanoapps
        if core.sync.progress["running"]:
            raise HTTPException(409, "Wait for the sync to finish first.")
        info = next((i for i in core.ipods.values() if i.serial == body.serial), None)
        if info is None:
            raise HTTPException(404, "That iPod isn't connected.")
        bundle = next((b for b in nanoapps.installed_bundles(info.root) if b == body.bundle), None)
        if bundle is None:
            raise HTTPException(404, "That app isn't on the iPod.")
        nanoapps.uninstall(info.root, [f"Apps/{bundle}"])
        log.info("app %s uninstalled from %s", bundle, info.name)
        return {"ok": True}

    @api.get("/api/ios")
    async def ios_list(refresh: bool = False):
        import asyncio
        from . import iosnano, nanoapps
        from .devices import NANO7
        err = ""
        try:
            rel = await asyncio.to_thread(iosnano.releases, refresh)
        except Exception as e:
            rel, err = None, f"Couldn't reach GitHub: {e}"
        ipods = [{"serial": i.serial, "name": i.name, "nanoapps": nanoapps.nanoapps_present(i.root),
                  **iosnano.installed(i.root)}
                 for i in core.ipods.values() if i.kind == NANO7]
        return {"release": rel, "error": err, "ipods": ipods, "repo": iosnano.REPO,
                "guide": nanoapps.GUIDE}

    @api.post("/api/ios/install")
    async def ios_install(body: dict):
        import asyncio
        from . import iosnano
        if core.sync.progress["running"]:
            raise HTTPException(409, "Wait for the sync to finish first.")
        info = next((i for i in core.ipods.values() if i.serial == body.get("serial")), None)
        if info is None:
            raise HTTPException(404, "That iPod isn't connected.")
        try:
            files = await asyncio.to_thread(iosnano.install, info.root, str(body.get("asset", "")))
        except RuntimeError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            log.exception("iOS install failed")
            raise HTTPException(502, f"Couldn't install iOS: {e}")
        return {"files": files}

    @api.post("/api/ios/remove")
    def ios_remove(body: dict):
        from . import iosnano
        info = next((i for i in core.ipods.values() if i.serial == body.get("serial")), None)
        if info is None:
            raise HTTPException(404, "That iPod isn't connected.")
        try:
            iosnano.remove(info.root, str(body.get("name", "")))
        except RuntimeError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}

    @api.get("/api/napps/store")
    def napps_store(tab: str = "recent", q: str = "", category: str = ""):
        from . import nanoapps
        try:
            items = nanoapps.store_list(tab, q, category)
        except Exception as e:
            raise HTTPException(502, f"Couldn't reach napps.store: {e}")
        have = {a.get("slug"): a for a in nanoapps.library_apps() if a.get("slug")}
        for it in items:
            mine = have.get(it["slug"])
            it["in_library"] = bool(mine)
            it["update"] = bool(mine) and (mine.get("version") != it.get("version")
                                           or (mine.get("store_updated") or "") < (it.get("updatedAt") or ""))
        return items

    @api.get("/api/napps/icon")
    def napps_icon(u: str):
        from . import nanoapps
        try:
            data = nanoapps.store_icon(u)
        except ValueError:
            raise HTTPException(404)
        except Exception as e:
            raise HTTPException(502, str(e))
        return Response(data, media_type="image/png", headers={"Cache-Control": "max-age=86400"})

    @api.post("/api/napps/install/{slug}")
    async def napps_install(slug: str):
        import asyncio
        from . import nanoapps
        try:
            a = await asyncio.to_thread(nanoapps.add_from_store, slug)
        except RuntimeError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(502, f"Couldn't get the app from napps.store: {e}")
        core.state.include_all([a["dir"]])
        _changed()
        return {"id": a["id"], "name": a["name"], "plan": a["plan"]}

    @api.post("/api/apps/upload")
    async def apps_upload(request: Request, filename: str):
        import asyncio
        import secrets
        from . import nanoapps
        tmp = nanoapps.apps_dir() / f".upload-{secrets.token_hex(6)}.part"
        try:
            size = 0
            with tmp.open("wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > nanoapps.MAX_PACKAGE:
                        raise HTTPException(400, "That file is too large for an app package")
                    f.write(chunk)
            if size == 0:
                raise HTTPException(400, "The file is empty")
            a = await asyncio.to_thread(nanoapps.add_from_file, tmp, filename)
        except RuntimeError as e:
            raise HTTPException(400, str(e))
        finally:
            tmp.unlink(missing_ok=True)
        core.state.include_all([a["dir"]])
        _changed()
        return {"id": a["id"], "name": a["name"], "plan": a["plan"]}

    @api.get("/api/apps/{app_id}/icon")
    def app_icon(app_id: str):
        from . import nanoapps
        a = nanoapps.get_app(app_id)
        f = a and Path(a["dir"]) / "icon.png"
        if not f or not f.exists():
            raise HTTPException(404)
        return FileResponse(f, media_type="image/png")

    @api.delete("/api/apps/{app_id}")
    def app_delete(app_id: str):
        """Delete from the library; the next sync removes it from every iPod it's on."""
        from . import nanoapps
        if not nanoapps.get_app(app_id):
            raise HTTPException(404)
        nanoapps.delete_app(app_id)
        _changed()
        return {"ok": True}

    @api.get("/api/video/cover")
    def video_cover(path: str):
        from . import video as vmod
        p = Path(path)
        if not _in_library(p):
            raise HTTPException(404)
        data = vmod.get_cover(p)
        if not data:
            raise HTTPException(404)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})

    @api.get("/api/video/file")
    def video_file(path: str):
        p = Path(path)
        if not _in_library(p) or not p.exists():
            raise HTTPException(404)
        return FileResponse(p, media_type="video/mp4")

    @api.get("/api/video/jobs")
    def video_jobs():
        return core.videos.list()

    @api.post("/api/video/jobs/{job_id}/cancel")
    def video_cancel(job_id: int):
        return {"ok": core.videos.cancel(job_id)}

    @api.post("/api/video/jobs/clear")
    def video_clear():
        core.videos.clear_finished()
        return {"ok": True}

    @api.post("/api/video/youtube")
    def video_youtube(body: YouTubeIn):
        url = body.url.strip()
        if not url.startswith(("http://", "https://")):
            raise HTTPException(400, "Paste a YouTube link (video or playlist)")
        if body.kind not in (2, 32):
            raise HTTPException(400, "kind must be 2 (movie) or 32 (music video)")
        try:
            return core.videos.add_youtube(url, body.kind)
        except ValueError as e:
            raise HTTPException(400, str(e))

    def _jf():
        from .jellyfin import Jellyfin, JellyfinError
        c = config.load()
        try:
            return Jellyfin(c["jellyfin_url"], c["jellyfin_api_key"], c["jellyfin_user"])
        except JellyfinError as e:
            raise HTTPException(400, str(e))

    def _jf_call(fn):
        from .jellyfin import JellyfinError
        jf = _jf()
        try:
            return fn(jf)
        except JellyfinError as e:
            raise HTTPException(502, str(e))
        finally:
            jf.close()

    @api.get("/api/jellyfin/test")
    def jf_test():
        return _jf_call(lambda jf: {"users": jf.users(), "user_id": jf.uid})

    @api.get("/api/jellyfin/music")
    def jf_music():
        """Music libraries on the server and the folders they read from, for picking the mirror folder."""
        return _jf_call(lambda jf: jf.music_libraries())

    @api.get("/api/jellyfin/mirror")
    def jf_mirror_status():
        return core.jfm

    @api.post("/api/jellyfin/mirror")
    def jf_mirror_start():
        try:
            return core.mirror_jellyfin()
        except ValueError as e:
            raise HTTPException(400, str(e))

    @api.post("/api/jellyfin/mirror/stop")
    def jf_mirror_stop():
        core.jfm["stop"] = True
        return core.jfm

    @api.get("/api/jellyfin/search")
    def jf_search(q: str = "", types: str = "Movie,Series", start: int = 0):
        allowed = {"Movie", "Series", "Episode", "MusicVideo", "Video"}
        types = ",".join(t for t in types.split(",") if t in allowed) or "Movie,Series"
        res = _jf_call(lambda jf: jf.search(q, types=types, start=max(start, 0)))
        have = core.state.video_sources()
        for it in res["items"]:
            it["in_library"] = f"jellyfin:{it['id']}" in have
        return res

    @api.get("/api/jellyfin/episodes/{series_id}")
    def jf_episodes(series_id: str):
        eps = _jf_call(lambda jf: jf.episodes(series_id))
        have = core.state.video_sources()
        for it in eps:
            it["in_library"] = f"jellyfin:{it['id']}" in have
        return eps

    @api.get("/api/jellyfin/image/{item_id}")
    def jf_image(item_id: str):
        data = _jf_call(lambda jf: jf.image(item_id, 300))
        if not data:
            raise HTTPException(404)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})

    @api.post("/api/video/jellyfin")
    def video_jellyfin(body: JellyfinIn):
        if not body.ids:
            raise HTTPException(400, "Pick at least one movie or episode")
        from .jellyfin import JellyfinError
        try:
            return core.videos.add_jellyfin(body.ids)
        except JellyfinError as e:
            raise HTTPException(502, str(e))

    # ------------------------------------------------------------------ playlists
    def _pl_out(p: dict) -> dict:
        songs = {t["path"]: t for t in core.library.tracks()}
        vids = {v["path"]: v for v in core.library.videos()}
        items = []
        for path in p["items"]:
            t, v = songs.get(path), vids.get(path)
            if t:
                items.append({"path": path, "title": t["title"], "artist": t["artist"], "album": t["album"],
                              "duration_ms": t["duration_ms"], "has_cover": t["has_cover"], "video": False})
            elif v:
                items.append({"path": path, "title": v["title"], "artist": v["show"] or v["artist"] or "",
                              "album": "", "duration_ms": v["duration_ms"], "has_cover": v["has_cover"],
                              "video": True})
            else:
                items.append({"path": path, "title": Path(path).stem, "artist": "", "album": "",
                              "duration_ms": 0, "has_cover": 0, "video": False, "missing": True})
        return {"id": p["id"], "name": p["name"], "items": items,
                "duration_ms": sum(i["duration_ms"] or 0 for i in items)}

    def _pl_get(pid: int) -> dict:
        p = core.state.playlist(pid)
        if not p:
            raise HTTPException(404, "No such playlist")
        return p

    def _changed():
        core.library.version += 1      # lets a plugged-in iPod pick the change up

    @api.get("/api/playlists")
    def playlists():
        return [{"id": p["id"], "name": p["name"], "count": len(p["items"])} for p in core.state.playlists()]

    @api.get("/api/playlists/{pid}")
    def playlist(pid: int):
        return _pl_out(_pl_get(pid))

    @api.post("/api/playlists")
    def playlist_create(body: PlaylistIn):
        name = (body.name or "").strip()
        if not name:
            raise HTTPException(400, "Give the playlist a name")
        pid = core.state.create_playlist(name, [p for p in (body.items or []) if _in_library(Path(p))])
        _changed()
        log.info("Created playlist '%s'", name)
        return _pl_out(_pl_get(pid))

    @api.put("/api/playlists/{pid}")
    def playlist_update(pid: int, body: PlaylistIn):
        _pl_get(pid)
        name = body.name.strip() if body.name is not None else None
        if name == "":
            raise HTTPException(400, "Give the playlist a name")
        items = [p for p in body.items if _in_library(Path(p))] if body.items is not None else None
        core.state.update_playlist(pid, name=name, items=items)
        _changed()
        return _pl_out(_pl_get(pid))

    @api.post("/api/playlists/{pid}/add")
    def playlist_add(pid: int, body: PlaylistIn):
        p = _pl_get(pid)
        new = [x for x in (body.items or []) if _in_library(Path(x)) and x not in p["items"]]
        core.state.update_playlist(pid, items=p["items"] + new)
        _changed()
        return {"added": len(new), "skipped": len(body.items or []) - len(new), "name": p["name"]}

    @api.delete("/api/playlists/{pid}")
    def playlist_delete(pid: int):
        p = _pl_get(pid)
        core.state.delete_playlist(pid)
        _changed()
        log.info("Deleted playlist '%s' (it will be removed from iPods at the next sync)", p["name"])
        return {"ok": True}

    # ------------------------------------------------------------------ metadata check + review
    @api.get("/api/review")
    def review_status():
        return core.review_status() | {"unchecked": len(core.state.unreviewed_tracks()),
                                       "total_songs": len(core.state.all_tracks())}

    @api.post("/api/review/check")
    def review_check(body: PlaylistIn | None = None, recheck: bool = False):
        try:
            return core.check_metadata((body.items or None) if body else None, recheck)
        except RuntimeError as e:
            raise HTTPException(409, str(e))

    @api.post("/api/videos/reconvert")
    def videos_reconvert(body: PathsIn):
        try:
            return core.reconvert_videos(body.paths)
        except RuntimeError as e:
            raise HTTPException(409, str(e))

    @api.post("/api/videos/reconvert-all")
    def videos_reconvert_all(body: dict | None = None):
        """Every library video (or only the loud ones) is re-encoded; the iPod copies are replaced."""
        only_loud = bool((body or {}).get("only_loud"))
        paths = [v["path"] for v in (core.loud_videos() if only_loud else core.library.videos())
                 if Path(v["path"]).exists() and v["path"].lower().endswith((".m4v", ".mp4"))]
        if not paths:
            raise HTTPException(404, "No videos to re-encode")
        try:
            return core.reconvert_videos(paths)
        except RuntimeError as e:
            raise HTTPException(409, str(e))

    @api.get("/api/videos/hiss")
    def videos_hiss():
        loud = core.loud_videos()
        return {"seen": bool(config.load().get("hiss_notice_seen")), "audit": core.audit, "loud": loud}

    @api.post("/api/videos/hiss/seen")
    def videos_hiss_seen():
        config.save({"hiss_notice_seen": True})
        return {"ok": True}

    @api.get("/api/videos/reconvert")
    def videos_reconvert_status():
        return core.reconv

    @api.post("/api/review/cleanup")
    def review_cleanup(body: PlaylistIn | None = None):
        try:
            return core.cleanup_titles((body.items or None) if body else None)
        except RuntimeError as e:
            raise HTTPException(409, str(e))

    @api.get("/api/cleanup/info")
    def cleanup_info():
        from . import cleanup
        cfg = config.load()
        av = cleanup.models()
        return {"ollama": bool(av), "models": av, "model": cleanup.pick_model(av) if cfg.get("cleanup_use_llm", True) else "",
                "unchecked": len(core.state.untitled_checked_tracks())}

    @api.post("/api/review/stop")
    def review_stop():
        core.review["stop"] = True
        return {"ok": True}

    @api.get("/api/review/items")
    def review_items():
        return core.review_items()

    @api.get("/api/review/{item_id}/cover")
    def review_cover(item_id: int):
        data = core.review_cover(item_id)
        if not data:
            raise HTTPException(404)
        return Response(data, media_type="image/png" if data[:4] == b"\x89PNG" else "image/jpeg")

    @api.post("/api/review/{item_id}")
    def review_decide(item_id: int, body: DecisionIn):
        if body.action not in ("change", "keep"):
            raise HTTPException(400, "action must be 'change' or 'keep'")
        try:
            return core.review_decide(item_id, body.action, body.fields)
        except KeyError:
            raise HTTPException(404, "Already decided")
        except RuntimeError as e:
            raise HTTPException(409, str(e))

    @api.post("/api/sync/{drive}")
    def sync(drive: str):
        d = _drive(drive)
        if core.sync.progress["running"]:
            raise HTTPException(409, "A sync is already running")
        core.run_sync(d)
        return {"ok": True}

    @api.post("/api/eject/{drive}")
    def eject(drive: str):
        try:
            return {"ok": core.eject(_drive(drive))}
        except RuntimeError as e:
            raise HTTPException(409, str(e))

    @api.post("/api/eject-after/{drive}")
    def eject_after(drive: str, on: bool = True):
        """Arm (or disarm) "Eject after sync finishes": it waits for downloads to end, syncs, then ejects."""
        try:
            core.set_eject_after(_drive(drive), on)
        except KeyError:
            raise HTTPException(404, "That iPod isn't connected")
        return {"ok": True}

    # ------------------------------------------------------------------ libraries
    @api.get("/api/libraries")
    def libraries():
        return {"libraries": core.state.libraries(), "active": config.current_library_id()}

    @api.post("/api/libraries")
    def library_create(body: LibraryIn):
        try:
            return {"id": core.create_library(body.name)}
        except ValueError as e:
            raise HTTPException(400, str(e))

    @api.post("/api/libraries/copy")
    def library_copy(body: CopyIn):
        try:
            return core.copy_to_library(body.target, body.paths, body.playlist)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @api.delete("/api/libraries/{lib_id}")
    def library_delete(lib_id: int):
        try:
            core.delete_library(lib_id)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}

    @api.post("/api/libraries/active")
    def library_activate(body: LibraryIn):
        try:
            core.set_active_library(int(body.id or 0))
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}

    @api.post("/api/ipod-library/{drive}")
    def ipod_library(drive: str, body: LibraryIn):
        """Choose the library an iPod uses: an existing one (id) or a new one (name)."""
        try:
            return {"id": core.assign_library(_drive(drive), body.id, body.name)}
        except ValueError as e:
            raise HTTPException(400, str(e))

    @api.post("/api/rescan")
    def rescan():
        return core.library.scan()

    @api.get("/api/settings")
    def get_settings():
        return config.load()

    @api.post("/api/settings")
    def set_settings(body: dict):
        before = config.load().get("cookies_browser", "")
        if body.get("cookies_browser", before) not in ("", *COOKIE_BROWSERS):
            raise HTTPException(400, "Unknown browser")
        res = config.save(body)
        if res.get("cookies_browser", "") != before:
            threading.Thread(target=core.downtify.restart, name="downtify-restart", daemon=True).start()
        return res

    @api.post("/api/report-issue")
    def report_issue():
        import webbrowser
        webbrowser.open("https://github.com/crazychicken0/PodBridge/issues/new")
        return {"ok": True}

    @api.post("/api/discord")
    def discord():
        import webbrowser
        webbrowser.open("https://discord.gg/HYeJXzBJUK")
        return {"ok": True}

    @api.post("/api/open-library")
    def open_library():
        import os
        import subprocess
        import sys
        if os.name == "nt":
            os.startfile(core.library.root)  # noqa: S606 - opens Explorer
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(core.library.root)])
        return {"ok": True}

    def _drive(drive: str) -> str:
        """The connected iPod an id from the page (drive letter / volume name) stands for."""
        from .devices import drive_id
        for d in list(core.ipods):
            if drive_id(d).lower() == drive.lower() or d == drive:
                return d
        raise HTTPException(404, "iPod not connected")

    def _in_any_library(p: Path) -> bool:
        real = p.resolve()
        roots = [config.library_dir_of(lib["id"]) for lib in core.state.libraries()] or [core.library.root]
        return any(real.is_relative_to(r.resolve()) for r in roots)

    def _in_library(p: Path) -> bool:
        try:
            p.resolve().relative_to(core.library.root.resolve())
            return True
        except ValueError:
            return False

    return api
