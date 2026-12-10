"""Glue between the Android UI (Java) and the PodBridge engine. Everything here is called from Java
background threads; status() is polled by the UI."""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import threading
import time
import traceback
from pathlib import Path

_S = {"busy": "", "log": [], "phase": "", "done": 0, "total": 0, "current": "", "ipod": None}
_lock = threading.Lock()
_inited = False
_cancel = threading.Event()


def say(msg: str) -> None:
    with _lock:
        _S["log"].append(f"{time.strftime('%H:%M:%S')}  {msg}")
        del _S["log"][:-300]
    logging.getLogger("pbandroid").info(msg)


def status() -> str:
    with _lock:
        return json.dumps(_S)


def cancel() -> None:
    _cancel.set()


# ---------------------------------------------------------------- setup
def init(files_dir: str, library_dir: str) -> None:
    global _inited
    if _inited:
        return
    os.environ["PODBRIDGE_HOME"] = str(Path(files_dir) / "PodBridge")
    os.environ["HOME"] = str(files_dir)
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")
    from podbridge import config, fsx
    config.save({"library_dir": library_dir, "pull_from_ipod": True, "videos_to_ipod": False,
                 "fetch_missing_metadata": True, "mp3_bitrate": "320k", "keep_backups": 3})
    fsx.transcode = _transcode
    _patch_ytdlp()
    _inited = True
    say("PodBridge engine ready")


def _transcode(src, dst, bitrate="320k"):
    from java import jclass
    cmd = (f'-y -v error -i "{src}" -map 0:a:0 -vn -c:a libmp3lame -b:a {bitrate} -ar 44100 '
           f'-id3v2_version 3 "{dst}"')
    s = jclass("com.arthenica.ffmpegkit.FFmpegKit").execute(cmd)
    if not s.getReturnCode().isValueSuccess():
        raise RuntimeError("ffmpeg failed: " + str(s.getOutput() or s.getFailStackTrace())[-300:])


def _patch_ytdlp() -> None:
    """Make yt-dlp solve YouTube's JS challenges in the app's WebView instead of an external runtime."""
    from java import jclass
    from yt_dlp.extractor.youtube.jsc._builtin import quickjs as q
    from yt_dlp.utils import _jsruntime as jr

    runner = jclass("com.podbridge.app.JsRunner")

    def _info(self):
        return jr.JsRuntimeInfo(name="quickjs", path="webview", version="9999", version_tuple=(9999,), supported=True)

    def _run(self, stdin, /):
        return str(runner.run(stdin, 180))

    jr.QuickJsRuntime._info = _info
    q.QuickJSJCP._run_js_runtime = _run


# ---------------------------------------------------------------- background jobs
def _job(name: str, fn, *args) -> bool:
    with _lock:
        if _S["busy"]:
            return False
        _S["busy"] = name
        _S.update(phase="", done=0, total=0, current="")
    _cancel.clear()

    def run():
        try:
            fn(*args)
        except Exception as e:
            say(f"Failed: {e}")
            logging.getLogger("pbandroid").error(traceback.format_exc())
        finally:
            with _lock:
                _S["busy"] = ""
                _S["phase"] = ""

    threading.Thread(target=run, name=name, daemon=True).start()
    return True


def add_music(text: str) -> bool:
    def go():
        import pbdl
        from podbridge import config
        files = pbdl.add(text, _transcode, say, config.downloads_dir(), _cancel.is_set)
        if files:
            say("Indexing the library...")
            _library().scan()
    return _job("download", go)


def add_files(paths: list) -> bool:
    """Copy picked audio files into the library."""
    def go():
        from podbridge import config
        d = config.library_dir() / "Imported"
        d.mkdir(parents=True, exist_ok=True)
        n = 0
        for p in paths:
            p = Path(str(p))
            dst = d / p.name
            if dst.exists():
                dst = d / f"{p.stem}-{int(time.time())}{p.suffix}"
            shutil.copyfile(p, dst)
            t0 = time.time() - 60
            os.utime(dst, (t0, t0))
            n += 1
        say(f"Copied {n} file(s)")
        _library().scan()
    return _job("import", go)


_lib = None


def _library():
    global _lib
    if _lib is None:
        from podbridge.library import Library
        from podbridge.state import State
        _lib = Library(State())
    return _lib


def library_summary() -> str:
    lib = _library()
    tr = lib.tracks()
    tr.sort(key=lambda t: t.get("added") or t.get("mtime") or 0, reverse=True)
    return json.dumps({"count": len(tr),
                       "recent": [f"{t['artist']} - {t['title']}" for t in tr[:40]]})


def rescan() -> bool:
    return _job("scan", lambda: say(f"Library: {_library().scan()}"))


# ---------------------------------------------------------------- iPod sync
def _jfs(usb):
    from podbridge import ipodfs

    class JavaFS(ipodfs.RemoteFS):
        def listdir(self, path):
            out = []
            for e in usb.listdir(path):
                n, k, sz = str(e).split("\t")
                out.append((n, k == "D", int(sz)))
            return out

        def read_to(self, path, local):
            usb.readTo(path, str(local))

        def write_from(self, local, path):
            usb.writeFrom(str(local), path)

        def delete(self, path):
            usb.delete(path)

        def mkdirs(self, path):
            usb.mkdirs(path)

        def usage(self):
            return int(usb.total()), int(usb.free())

        def flush(self):
            usb.flush()
    return JavaFS()


def ipod_info(usb) -> str:
    """What's on the connected iPod (read-only)."""
    from podbridge import devices
    fs = _jfs(usb)
    ok = bool(fs.listdir("iPod_Control/iTunes"))
    total, free = fs.usage()
    return json.dumps({"name": str(usb.name), "serial": str(usb.serial), "is_ipod": ok,
                       "total": total, "free": free})


def sync(usb, guid_override="") -> bool:
    return _job("sync", _sync, usb, str(guid_override or ""))


def _sync(usb, guid_override="") -> None:
    import re
    from podbridge import config, devices, ipodfs
    from podbridge.sync import SyncEngine

    serial = guid_override or str(usb.serial or "")
    m = re.search(r"[0-9A-Fa-f]{16}", serial)
    if not m:
        raise RuntimeError("couldn't read this iPod's ID over USB, so it can't be signed for")
    guid = bytes.fromhex(m.group(0))
    stage_dir = Path(os.environ["PODBRIDGE_HOME"]) / "stage"

    def prog(phase, done, total, cur):
        with _lock:
            _S.update(phase=phase, done=done, total=total, current=cur)

    fs = _jfs(usb)
    stage = ipodfs.Stage(fs, stage_dir, progress=prog)
    try:
        say("Checking the iPod's file system...")
        bad = str(usb.verify())
        if bad:
            raise RuntimeError("the iPod's file system has errors, so nothing was changed: " + bad[:200])
        stage.pull()
        itlp = stage.root / "iPod_Control" / "iTunes" / "iTunes Library.itlp"
        kind = devices.NANO7 if itlp.is_dir() else devices.CLASSIC_DB
        total, free = fs.usage()
        dev = devices.IPodInfo(drive=str(stage.root) + os.sep, name=str(usb.name), kind=kind,
                               model="iPod nano (7th gen)" if kind == devices.NANO7 else "iPod",
                               serial=guid.hex().upper(), guid=guid, total_bytes=total, free_bytes=free)
        engine = SyncEngine(_library().state, _library())
        t = threading.Thread(target=lambda: None)
        say("Syncing music...")
        stop = threading.Event()

        def watch():
            while not stop.is_set():
                p = engine.progress
                with _lock:
                    if p.get("phase") and p.get("running"):
                        _S.update(phase=p["phase"], done=p.get("done", 0), total=p.get("total", 0),
                                  current=p.get("current", ""))
                time.sleep(0.4)
        threading.Thread(target=watch, daemon=True).start()
        try:
            result = engine.sync(dev)
        finally:
            stop.set()
        if result.get("error") or engine.progress.get("error"):
            raise RuntimeError(str(result.get("error") or engine.progress.get("error")))
        say(f"Sync done: {result.get('pulled', 0)} copied from the iPod, {result.get('pushed', 0)} added to the iPod"
            + (f", {len(result['errors'])} problem(s)" if result.get("errors") else ""))
        for e in result.get("errors", [])[:5]:
            say("  " + str(e))
        plan = stage.plan()
        say(f"Writing {len(plan['upload'])} file(s) ({plan['bytes'] >> 20} MB) to the iPod...")
        r = stage.push()
        usb.flush()
        bad = str(usb.verify())
        if bad:
            say("WARNING: the iPod's file system reports problems after writing: " + bad[:200])
        else:
            say(f"Finished. {r['uploaded']} file(s) written, file system checked OK. Safe to unplug.")
    finally:
        stage.close()
