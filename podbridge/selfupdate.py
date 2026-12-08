"""Updating PodBridge itself: PodBridge is run from a git clone of its GitHub repository, so an
update is "GitHub's main branch is ahead of the commit I'm running", applied with `git pull`."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

log = logging.getLogger("podbridge.selfupdate")

REPO = "crazychicken0/PodBridge"
BRANCH = "main"
ROOT = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_cache: dict = {"at": 0.0, "info": None}


def _git(*args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, creationflags=_NO_WINDOW)


def _gh(path: str):
    req = urllib.request.Request("https://api.github.com/repos/" + REPO + path,
                                 headers={"User-Agent": "PodBridge/1.0", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def is_clone() -> bool:
    try:
        return _git("rev-parse", "--is-inside-work-tree").stdout.strip() == "true"
    except Exception:
        return False


def check(force: bool = False) -> dict | None:
    """{"sha", "short", "commits": [messages]} when GitHub's main is ahead of this checkout, else None.
    Cached for an hour; None if offline, not a git clone, or the local commits aren't on GitHub."""
    if not force and time.time() - _cache["at"] < 3600:
        return _cache["info"]
    _cache["at"] = time.time()
    _cache["info"] = None
    try:
        if not is_clone():
            return None
        local = _git("rev-parse", "HEAD").stdout.strip()
        cmp = _gh(f"/compare/{local}...{BRANCH}")
        if cmp.get("status") == "ahead":
            commits = cmp.get("commits") or []
            sha = commits[-1]["sha"] if commits else ""
            _cache["info"] = {"sha": sha, "short": sha[:7],
                              "commits": [(c["commit"]["message"].splitlines() or [""])[0]
                                          for c in reversed(commits)][:6],
                              "count": cmp.get("ahead_by", len(commits))}
    except Exception as e:                      # offline, rate limited, local commit unknown to GitHub...
        log.info("couldn't check for a PodBridge update: %s", e)
    return _cache["info"]


def apply() -> str:
    """Fast-forward this checkout to GitHub's main and update dependencies. Raises with a readable
    message if that isn't possible (local changes, diverged history, no network)."""
    dirty = _git("status", "--porcelain", "--untracked-files=no").stdout.strip()
    if dirty:
        raise RuntimeError("PodBridge's folder has changes that aren't committed, so it can't be updated "
                           "automatically. Commit or discard them, or run `git pull` yourself.")
    r = _git("pull", "--ff-only", "origin", BRANCH, timeout=180)
    if r.returncode != 0:
        raise RuntimeError("git pull failed: " + (r.stderr.strip() or r.stdout.strip())[-400:])
    req = ROOT / "requirements.txt"
    if req.exists():
        p = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(req)], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=600, creationflags=_NO_WINDOW)
        if p.returncode != 0:
            log.warning("pip install after update failed: %s", p.stderr.strip()[-300:])
    _cache.update(at=0.0, info=None)
    return _git("rev-parse", "--short", "HEAD").stdout.strip()


def restart(core) -> None:
    """Start a fresh PodBridge in a moment (once this one has released its port), then quit."""
    vbs = ROOT / "PodBridge.vbs"
    if vbs.exists():
        cmd = f'ping -n 4 127.0.0.1 >nul & wscript.exe "{vbs}" /background'
    else:
        cmd = f'ping -n 4 127.0.0.1 >nul & "{sys.executable}" -m podbridge --background'
    line = f'cmd /c "{cmd}"'     # one string: a list would get its inner quotes backslash-escaped, which cmd can't read
    flags = _NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:    # outlive us even if we were started inside a job object
        subprocess.Popen(line, cwd=str(ROOT), close_fds=True,
                         creationflags=flags | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0))
    except OSError:
        subprocess.Popen(line, cwd=str(ROOT), close_fds=True, creationflags=flags)

    def _quit():
        time.sleep(1)
        try:
            core.stop()
        finally:
            os._exit(0)
    threading.Thread(target=_quit, daemon=True).start()
