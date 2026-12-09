"""iOS on iPod nano (https://github.com/nfzerox/iOSOniPodNano): list its releases and copy the
kernel (xnu_ios.bin) and iOS images onto the iPod's "iOS" folder. NanoApps has to be on the iPod
already; booting is done from the iOS app on the iPod itself."""
from __future__ import annotations

import logging
import re
import shutil
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

from . import nanoapps

log = logging.getLogger("podbridge.iosnano")

REPO = "https://github.com/nfzerox/iOSOniPodNano"
API = "https://api.github.com/repos/nfzerox/iOSOniPodNano/releases/latest"
KERNEL = "xnu_ios.bin"
MAX_DOWNLOAD = 1024 * 2**20

# What the project's README says about each image (asset name -> label, note).
VERSIONS = {
    "iOS_2.zip": ("iPhone OS 2", "Fast; the most responsive."),
    "iOS_3.zip": ("iPhone OS 3", "Recommended: the best balance of speed and features."),
    "iOS_4.zip": ("iOS 4.2.1", "Runs apps, slower than iPhone OS 2 and 3."),
    "iOS_4_3_5.zip": ("iOS 4.3.5", "Runs apps, slower than iPhone OS 2 and 3."),
    "iOS_5.zip": ("iOS 5", "Runs apps, slower than iPhone OS 2 and 3."),
    "iOS_6.zip": ("iOS 6", "Runs apps, slower than iPhone OS 2 and 3."),
}

_cache: dict = {"at": 0.0, "data": None}


def releases(force: bool = False) -> dict:
    """The newest release: {tag, name, url, kernel, images:[{asset, label, note, size}]}."""
    if not force and _cache["data"] and time.time() - _cache["at"] < 600:
        return _cache["data"]
    rel = nanoapps._get(API)
    assets = {a["name"]: a for a in rel.get("assets", [])}

    def size(n):
        return (assets.get(n) or {}).get("size", 0)

    images = [{"asset": n, "label": lab, "note": note, "size": size(n)}
              for n, (lab, note) in VERSIONS.items() if n in assets]
    data = {"tag": rel.get("tag_name") or "", "name": rel.get("name") or "",
            "url": rel.get("html_url") or REPO + "/releases", "kernel": KERNEL,
            "kernel_size": size(KERNEL), "images": images}
    _cache.update(at=time.time(), data=data)
    return data


def _download(asset: str, dest: Path) -> None:
    url = f"{REPO}/releases/latest/download/{asset}"
    req = urllib.request.Request(url, headers={"User-Agent": nanoapps._UA})
    n = 0
    with urllib.request.urlopen(req, timeout=60) as r, dest.open("wb") as f:
        while chunk := r.read(1 << 20):
            n += len(chunk)
            if n > MAX_DOWNLOAD:
                raise RuntimeError("download is too large")
            f.write(chunk)


def _ios_dir(root: Path) -> Path:
    d = root / "iOS"
    if not d.is_dir():
        raise RuntimeError("NanoApps isn't set up on this iPod (there's no iOS folder on it).")
    return d


def installed(root: Path) -> dict:
    """What is in the iPod's iOS folder: {kernel: bool, images: [names]}."""
    d = root / "iOS"
    if not d.is_dir():
        return {"kernel": False, "images": []}
    return {"kernel": (d / KERNEL).is_file(),
            "images": sorted(p.name for p in d.iterdir() if p.is_file() and p.suffix.lower() == ".img")}


def install(root: Path, asset: str) -> list[str]:
    """Copy xnu_ios.bin and the images in `asset` onto the iPod. Returns the file names written."""
    if asset not in VERSIONS:
        raise RuntimeError("Unknown iOS version.")
    dest = _ios_dir(root)
    written = []
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        _download(KERNEL, tmp / KERNEL)
        _download(asset, tmp / "img.zip")
        with zipfile.ZipFile(tmp / "img.zip") as z:
            imgs = [i for i in z.infolist() if not i.is_dir() and i.filename.lower().endswith(".img")]
            if not imgs:
                raise RuntimeError("That download has no iOS image in it.")
            for i in imgs:
                name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(i.filename).name)
                with z.open(i) as src, (tmp / name).open("wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
                written.append(name)
        # kernel last-but-one, images after, so an interrupted copy never leaves a half image
        for name in [KERNEL] + written:
            part = dest / (name + ".part")
            shutil.copyfile(tmp / name, part)
            part.replace(dest / name)
    log.info("iOS images %s installed to %s", written, root)
    return [KERNEL] + written


def remove(root: Path, name: str) -> None:
    d = _ios_dir(root)
    p = d / Path(name).name
    if p.suffix.lower() != ".img" or not p.is_file():
        raise RuntimeError("That image isn't on the iPod.")
    p.unlink()
    log.info("iOS image %s removed from %s", p.name, root)
