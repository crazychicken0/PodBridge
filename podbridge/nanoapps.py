"""NanoApps (homebrew apps for the iPod nano 7G): browse napps.store, keep app packages in
the library, and copy them onto the iPod's disk at sync.

NanoApps itself is a custom firmware (flashed with iTunes / Finder / Apple Devices) plus
four folders on the iPod's disk (Apps, Data, iOS, Library). PodBridge doesn't flash
firmware; it only installs apps once NanoApps is there.

An app package is a ZIP (some store uploads are really RAR) holding a `<Name>.nanoapp`
folder (manifest.napp, app.hbapp, icon.bin) that goes to /Apps, sometimes with extra data
folders that go to /Data, or a tree that already starts with Apps/ Data/ Library/.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from . import config

log = logging.getLogger("podbridge.nanoapps")

STORE = "https://napps.store"
GUIDE = "https://github.com/nfzerox/NanoApps#download-and-install-nanoapps"
CATEGORIES = ["Games", "Productivity", "Music", "Creative", "Utilities", "Lifestyle"]
TOP_DIRS = {"apps": "Apps", "data": "Data", "library": "Library", "ios": "iOS"}
MAX_PACKAGE = 300 * 2**20
_JUNK = {"__macosx", ".ds_store", "thumbs.db", "desktop.ini"}
_UA = "PodBridge/1.0 (personal iPod sync tool)"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ---------------------------------------------------------------------- napps.store
def _get(path: str, *, raw: bool = False, limit: int = 20 * 2**20):
    url = path if path.startswith("http") else STORE + path
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read(limit + 1)
        if len(data) > limit:
            raise RuntimeError("download is too large")
        return (data, r.headers) if raw else json.loads(data)


_STORE_KEYS = ("id", "slug", "name", "version", "category", "tagline", "description", "downloads",
               "updatedAt", "iconUrl", "youtubeUrl")


def _clean(a: dict) -> dict:
    out = {k: a.get(k) for k in _STORE_KEYS}
    out["author"] = (a.get("owner") or {}).get("username", "")
    return out


def store_list(tab: str = "recent", q: str = "", category: str = "") -> list[dict]:
    params = {"tab": tab}
    if q:
        params["q"] = q
    if category:
        params["category"] = category
    return [_clean(a) for a in _get("/api/apps?" + urllib.parse.urlencode(params)).get("apps", [])]


def store_app(slug: str) -> dict:
    return _clean(_get(f"/api/apps/{urllib.parse.quote(slug)}")["app"])


def store_icon(icon_url: str) -> bytes:
    """Store icons, cached on disk (the URL carries a version stamp)."""
    if not icon_url.startswith("/api/media/"):
        raise ValueError("not a store icon")
    cache = config.CACHE_DIR / "napps"
    cache.mkdir(parents=True, exist_ok=True)
    f = cache / (hashlib.sha1(icon_url.encode()).hexdigest() + ".img")
    if f.exists():
        return f.read_bytes()
    data, _ = _get(icon_url, raw=True, limit=4 * 2**20)
    f.write_bytes(data)
    return data


# ---------------------------------------------------------------------- packages
def _safe(s: str, fallback: str = "app") -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (s or "").strip()).rstrip(". ")
    return (s or fallback)[:80]


def _inside(base: Path, p: Path) -> bool:
    try:
        p.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def extract(archive: Path, dest: Path) -> None:
    """Unpack a ZIP (Python) or RAR / 7z / tar (Windows' built-in bsdtar), refusing any
    entry that would land outside `dest`."""
    dest.mkdir(parents=True, exist_ok=True)
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            total = 0
            for info in z.infolist():
                name = info.filename.replace("\\", "/")
                target = dest / name
                if name.startswith("/") or ".." in Path(name).parts or not _inside(dest, target):
                    raise RuntimeError(f"unsafe path in package: {name}")
                total += info.file_size
                if total > 4 * MAX_PACKAGE:
                    raise RuntimeError("package unpacks to more than 1.2 GB")
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(info) as src, open(target, "wb") as out:
                        shutil.copyfileobj(src, out)
        return
    tar = Path(r"C:\Windows\System32\tar.exe")
    exe = str(tar) if tar.exists() else "tar"
    r = subprocess.run([exe, "-xf", str(archive), "-C", str(dest)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError("couldn't unpack this file (ZIP, RAR, 7z and tar are supported): "
                           + (r.stderr.strip()[-300:] or f"exit {r.returncode}"))
    for p in dest.rglob("*"):
        if p.is_symlink() or not _inside(dest, p):
            raise RuntimeError(f"unsafe entry in package: {p.name}")


def _entries(d: Path) -> list[Path]:
    return sorted((p for p in d.iterdir() if p.name.lower() not in _JUNK and not p.name.startswith("._")),
                  key=lambda p: p.name.lower())


def _is_bundle(p: Path) -> bool:
    return p.is_dir() and p.suffix.lower() in (".nanoapp", ".nanoapps")


def plan(pkg: Path) -> tuple[list[list[str]], list[str]]:
    """Where each part of an unpacked package goes on the iPod:
    ([[source path relative to pkg, destination relative to the iPod root]], skipped)."""
    root = pkg
    while True:
        ents = _entries(root)
        if len(ents) == 1 and ents[0].is_dir() and not _is_bundle(ents[0]) and ents[0].name.lower() not in TOP_DIRS:
            root = ents[0]          # a wrapper folder around everything
            continue
        break
    out, skipped = [], []
    for e in _entries(root):
        rel = e.relative_to(pkg).as_posix()
        top = TOP_DIRS.get(e.name.lower())
        if e.is_dir() and top:
            for c in _entries(e):
                out.append([c.relative_to(pkg).as_posix(), f"{top}/{c.name}"])
        elif _is_bundle(e):
            out.append([rel, f"Apps/{e.name}"])
        elif e.is_dir():
            out.append([rel, f"Data/{e.name}"])   # app data (what store instructions put in /Data)
        else:
            skipped.append(e.name)
    if not any(d.lower().startswith("apps/") for _, d in out):
        raise RuntimeError("This doesn't look like a NanoApps app: there's no .nanoapp folder in it.")
    return out, skipped


def bundle_name(pl: list[list[str]]) -> str:
    for _, d in pl:
        if d.lower().startswith("apps/"):
            n = d.split("/", 1)[1]
            return re.sub(r"\.nanoapps?$", "", n, flags=re.I)
    return ""


# ---------------------------------------------------------------------- the library's apps
def apps_dir() -> Path:
    p = config.library_dir() / "Apps"
    p.mkdir(parents=True, exist_ok=True)
    return p


def library_apps() -> list[dict]:
    out = []
    for d in apps_dir().iterdir():
        f = d / "podbridge.json"
        if d.is_dir() and f.exists():
            try:
                m = json.loads(f.read_text(encoding="utf-8"))
                m["dir"] = str(d)
                out.append(m)
            except Exception as e:
                log.warning("bad app record %s: %s", f, e)
    return sorted(out, key=lambda m: m.get("name", "").lower())


def get_app(app_id: str) -> dict | None:
    return next((a for a in library_apps() if a["id"] == app_id), None)


def add_package(archive: Path, meta: dict) -> dict:
    """Unpack an archive into <library>/Apps/<id>/pkg and record it. Replaces an older
    copy of the same app (an update)."""
    app_id = meta["id"]
    final = apps_dir() / _safe(app_id)
    work = Path(tempfile.mkdtemp(prefix=".new-", dir=apps_dir()))
    try:
        extract(archive, work / "pkg")
        pl, skipped = plan(work / "pkg")
        size = sum(f.stat().st_size for f in (work / "pkg").rglob("*") if f.is_file())
        meta = dict(meta, plan=pl, skipped=skipped, size=size, added=time.time(),
                    name=meta.get("name") or bundle_name(pl) or app_id)
        if meta.get("icon_bytes"):
            (work / "icon.png").write_bytes(meta.pop("icon_bytes"))
            meta["has_icon"] = True
        meta.pop("icon_bytes", None)
        (work / "podbridge.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
        if final.exists():
            shutil.rmtree(final)
        work.replace(final)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    log.info("app %s %s added (%s)", meta["name"], meta.get("version") or "",
             ", ".join(d for _, d in meta["plan"]))
    return get_app(app_id)


def add_from_store(slug: str) -> dict:
    info = store_app(slug)
    data, headers = _get(f"/api/download/{urllib.parse.quote(slug)}", raw=True, limit=MAX_PACKAGE)
    icon = None
    if info.get("iconUrl"):
        try:
            icon = store_icon(info["iconUrl"])
        except Exception:
            pass
    with tempfile.TemporaryDirectory() as t:
        f = Path(t) / "package.bin"
        f.write_bytes(data)
        return add_package(f, {"id": f"store-{slug}", "slug": slug, "source": "napps.store",
                               "name": info["name"], "version": info.get("version") or "",
                               "category": info.get("category") or "", "tagline": info.get("tagline") or "",
                               "description": info.get("description") or "", "author": info.get("author") or "",
                               "store_updated": info.get("updatedAt") or "", "icon_bytes": icon})


def add_from_file(archive: Path, filename: str) -> dict:
    digest = hashlib.sha1(archive.read_bytes()).hexdigest()[:8]
    stem = _safe(Path(filename).stem, "app")
    return add_package(archive, {"id": f"file-{stem}-{digest}", "source": "file", "filename": filename,
                                 "name": "", "version": ""})


def delete_app(app_id: str) -> None:
    a = get_app(app_id)
    if a:
        shutil.rmtree(a["dir"])
        log.info("app %s deleted from the library", a["name"])


# ---------------------------------------------------------------------- on the iPod
def nanoapps_present(root: Path) -> bool:
    """NanoApps' disk folders are there (its firmware puts nothing else we can see)."""
    return (root / "Apps").is_dir() and (root / "Library").is_dir()


COMPANION_REPO = "https://github.com/crazychicken0/PodBridge-Companion"
COMPANION_ZIP = COMPANION_REPO + "/releases/latest/download/PodBridge-Companion.zip"
COMPANION_BUNDLE = "PodBridge.nanoapp"


def companion_installed(root: Path) -> bool:
    return any(b.lower() in (COMPANION_BUNDLE.lower(), "podbridge companion.nanoapp")
               for b in installed_bundles(root))


def install_companion(root: Path) -> list[str]:
    """Download the latest PodBridge Companion release and copy it onto the iPod."""
    data, _ = _get(COMPANION_ZIP, raw=True, limit=MAX_PACKAGE)
    with tempfile.TemporaryDirectory() as t:
        z = Path(t) / "companion.zip"
        z.write_bytes(data)
        pkg = Path(t) / "pkg"
        extract(z, pkg)
        pl, _skipped = plan(pkg)
        return install(root, {"dir": t, "plan": pl})


_latest: dict = {"at": 0.0, "tag": "", "hash": ""}


def _bundle_digest(bundle: Path) -> str:
    """One hash over what makes up an app: its code, icon and manifest (an icon-only change counts)."""
    h = hashlib.sha1()
    for name in ("app.hbapp", "icon.bin", "manifest.napp"):
        h.update((bundle / name).read_bytes() if (bundle / name).exists() else b"-")
    return h.hexdigest()


def companion_latest(minutes: int = 60, force: bool = False) -> tuple[str, str]:
    """(release tag, digest of its files) of the newest GitHub release, re-checked every `minutes`
    (0 = only when forced). ("", "") if GitHub can't be reached."""
    if not force and (minutes == 0 or (_latest["at"] and time.time() - _latest["at"] < minutes * 60)):
        return _latest["tag"], _latest["hash"]
    _latest["at"] = time.time()          # also throttles retries after a failure
    try:
        rel = _get("https://api.github.com/repos/crazychicken0/PodBridge-Companion/releases/latest")
        data, _ = _get(COMPANION_ZIP, raw=True, limit=MAX_PACKAGE)
        with tempfile.TemporaryDirectory() as t:
            z = Path(t) / "c.zip"
            z.write_bytes(data)
            extract(z, Path(t) / "pkg")
            app = next((Path(t) / "pkg").rglob("app.hbapp")).parent
            _latest.update(tag=rel.get("tag_name") or "", hash=_bundle_digest(app))
    except Exception as e:
        log.info("couldn't check for a Companion update: %s", e)
    return _latest["tag"], _latest["hash"]


def companion_update_available(root: Path, minutes: int = 60, force: bool = False) -> str:
    """The newest release's tag if the Companion on the iPod differs from it, else ''."""
    tag, h = companion_latest(minutes, force)
    if not h:
        return ""
    for b in installed_bundles(root):
        if b.lower() in (COMPANION_BUNDLE.lower(), "podbridge companion.nanoapp"):
            try:
                if _bundle_digest(root / "Apps" / b) != h:
                    return tag or "new"
            except OSError:
                return ""
    return ""


def installed_bundles(root: Path) -> list[str]:
    d = root / "Apps"
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if _is_bundle(p))


def _dest(root: Path, rel: str) -> Path:
    top = rel.split("/", 1)[0]
    if top not in TOP_DIRS.values() or "/" not in rel or ".." in Path(rel).parts:
        raise RuntimeError(f"refusing to write outside Apps/Data/Library/iOS: {rel}")
    p = root / rel
    if not _inside(root / top, p):
        raise RuntimeError(f"refusing unsafe path {rel}")
    return p


def install(root: Path, app: dict) -> list[str]:
    """Copy an app's parts to the iPod (replacing an older copy). Returns the destinations."""
    pkg = Path(app["dir"]) / "pkg"
    done = []
    for src_rel, dest_rel in app["plan"]:
        src, dst = pkg / src_rel, _dest(root, dest_rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        keep = dest_rel.startswith(("Data/", "Library/"))   # saves, settings, game files: never overwritten
        if src.is_dir():
            if dst.exists() and dest_rel.startswith("Apps/"):
                shutil.rmtree(dst)            # app code: replace
            if keep:
                shutil.copytree(src, dst, dirs_exist_ok=True,
                                ignore=lambda d, names: [n for n in names if (Path(d) / n).is_file()
                                                         and (dst / Path(d).relative_to(src) / n).exists()])
            else:
                shutil.copytree(src, dst, dirs_exist_ok=True)
        elif not (keep and dst.exists()):
            shutil.copy2(src, dst)
        done.append(dest_rel)
    return done


def uninstall(root: Path, dests: list[str]) -> None:
    for rel in dests:
        p = _dest(root, rel)
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():
            p.unlink()
