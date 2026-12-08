"""Updating PodBridge itself: PodBridge is run from a git clone of its GitHub repository, so an
update is "the chosen branch on GitHub (main, or dev for testing) is ahead of the commit I'm running",
applied with a fast-forward merge."""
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

from . import config

log = logging.getLogger("podbridge.selfupdate")

REPO = "crazychicken0/PodBridge"
BRANCHES = ("main", "dev")
ROOT = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_cache: dict = {"at": 0.0, "info": None, "error": "", "branch": ""}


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


def head() -> str:
    return _git("rev-parse", "HEAD").stdout.strip()


def _previous_head() -> str:
    """The commit HEAD was on before it last moved (from the reflog), '' if it never moved."""
    now = head()
    for line in _git("reflog", "--format=%H", "-n", "50").stdout.split():
        if line and line != now:
            return line
    return ""


def whats_new(seen: str) -> dict | None:
    """The changes since the commit whose changelog was last shown: {"from", "to", "entries": [{"short",
    "title", "note"}]}. With nothing remembered yet, uses the commit before the last update (reflog).
    None if there is nothing new (or this isn't a git clone)."""
    try:
        if not is_clone():
            return None
        now = head()
        base = seen or _previous_head()
        if not base or base == now:
            return {"to": now, "entries": []}
        if _git("merge-base", "--is-ancestor", base, now).returncode != 0:
            return {"to": now, "entries": []}        # branch switch / rewound: nothing sensible to list
        raw = _git("log", "--format=%x1e%h%x1f%s%x1f%b", "-n", "40", f"{base}..{now}").stdout
        entries = []
        for rec in raw.split("\x1e"):
            parts = rec.split("\x1f")
            if len(parts) < 3 or not parts[1].strip():
                continue
            para = parts[2].strip().split("\n\n")[0]          # the first paragraph of the commit message body
            note = " ".join(l.strip() for l in para.splitlines() if not l.lower().startswith("co-authored-by"))
            entries.append({"short": parts[0].strip(), "title": parts[1].strip(), "note": note})
        return {"from": base[:7], "to": now, "entries": entries}
    except Exception as e:
        log.info("couldn't build the changelog: %s", e)
        return None


def _settings() -> tuple[str, int]:
    cfg = config.load()
    branch = cfg.get("update_branch")
    try:
        minutes = max(0, int(cfg.get("update_check_minutes", 60)))
    except (TypeError, ValueError):
        minutes = 60
    return (branch if branch in BRANCHES else "main"), minutes


def current_branch() -> str:
    return _git("branch", "--show-current").stdout.strip()


def last_check() -> dict:
    return {"checked_at": _cache["at"], "error": _cache["error"], "branch": _cache["branch"],
            "current": current_branch() if is_clone() else "", "rev": _git("rev-parse", "--short", "HEAD").stdout.strip()}


def check(force: bool = False) -> dict | None:
    """What an update would bring: {"sha", "short", "commits": [messages], "count", "switch": branch or ""}
    when the chosen branch on GitHub is ahead of (or isn't) the branch this checkout is on, else None.
    Looks at GitHub at most every `update_check_minutes` (0 = only when asked); None if offline,
    not a git clone, or the local commits aren't on GitHub."""
    branch, minutes = _settings()
    stale = (_cache["branch"] != branch
             or (minutes > 0 and time.time() - _cache["at"] >= minutes * 60))
    if not (force or stale):
        return _cache["info"]
    _cache.update(at=time.time(), info=None, error="", branch=branch)
    try:
        if not is_clone():
            _cache["error"] = "PodBridge isn't running from a git clone, so it can't update itself."
            return None
        local = _git("rev-parse", "HEAD").stdout.strip()
        tip = _gh(f"/commits/{branch}")["sha"]
        if tip == local:
            return None
        switch = branch if current_branch() != branch else ""
        commits, count = [], 0
        try:
            cmp = _gh(f"/compare/{local}...{branch}")
            if cmp.get("status") == "ahead":
                commits = [(c["commit"]["message"].splitlines() or [""])[0] for c in reversed(cmp.get("commits") or [])]
                count = cmp.get("ahead_by", len(commits))
        except Exception:
            pass                                  # e.g. local commits GitHub doesn't know
        if not commits and not switch:
            return None
        _cache["info"] = {"sha": tip, "short": tip[:7], "commits": commits[:6], "count": count, "switch": switch}
    except Exception as e:                      # offline, rate limited...
        _cache["error"] = f"Couldn't reach GitHub: {e}"
        log.info("couldn't check for a PodBridge update: %s", e)
    return _cache["info"]


def apply() -> str:
    """Bring this checkout to the chosen branch's latest commit (switching branch if needed) and update
    dependencies. Raises with a readable message if that isn't possible (local changes, diverged
    history, no network)."""
    branch, _ = _settings()
    dirty = _git("status", "--porcelain", "--untracked-files=no").stdout.strip()
    if dirty:
        raise RuntimeError("PodBridge's folder has changes that aren't committed, so it can't be updated "
                           "automatically. Commit or discard them, or run `git pull` yourself.")
    cur = current_branch()

    def run(*args, timeout=180):
        r = _git(*args, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed: " + (r.stderr.strip() or r.stdout.strip())[-400:])

    run("fetch", "origin", branch)
    if cur == branch:
        run("merge", "--ff-only", f"origin/{branch}")
    else:
        try:
            if _git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0:
                run("switch", branch)
                run("merge", "--ff-only", f"origin/{branch}")
            else:
                run("switch", "-c", branch, "--track", f"origin/{branch}")
        except Exception:
            if cur:
                _git("switch", cur)               # put things back as they were
            raise
    req = ROOT / "requirements.txt"
    if req.exists():
        p = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(req)], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=600, creationflags=_NO_WINDOW)
        if p.returncode != 0:
            log.warning("pip install after update failed: %s", p.stderr.strip()[-300:])
    _cache.update(at=0.0, info=None, error="")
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
