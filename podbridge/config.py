"""Paths and persistent settings."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

# Not %LOCALAPPDATA%: packaged (MSIX) apps get a virtualised copy of it, so data
# written there by one launcher would be invisible to another.
APP_DIR = Path(os.environ.get("PODBRIDGE_HOME") or Path.home() / "PodBridge")
APP_DIR.mkdir(parents=True, exist_ok=True)

SETTINGS_FILE = APP_DIR / "settings.json"
STATE_DB = APP_DIR / "state.db"
BACKUP_DIR = APP_DIR / "backups"
CACHE_DIR = APP_DIR / "cache"
LOG_FILE = APP_DIR / "podbridge.log"

DEFAULTS = {
    # Where the music library lives. Downtify downloads go to <library>/Downtify,
    # songs pulled off an iPod go to <library>/From iPod.
    "library_dir": str(Path.home() / "Music" / "PodBridge"),
    "downtify_dir": str(APP_DIR / "downtify"),
    "downtify_port": 8738,
    "ui_port": 8737,
    "auto_sync": True,            # sync automatically when an iPod is plugged in
    "push_to_ipod": True,         # library -> iPod
    "pull_from_ipod": True,       # iPod -> library
    "fetch_missing_metadata": True,  # fill missing cover art / lyrics / year online
    "mp3_bitrate": "320k",        # used when a non-MP3 file must be converted for the nano 7G
    "keep_backups": 5,
    # Optional manual FireWire GUIDs, keyed by drive letter or serial, if auto-detect fails.
    "firewire_guid_overrides": {},
    # Videos (<library>/Videos): pushed to iPods that can play them (nano 7G).
    "videos_to_ipod": True,
    "sync_playlists": True,
    "jellyfin_url": "",           # e.g. http://192.168.1.10:8096
    "jellyfin_api_key": "",       # Jellyfin Dashboard -> API Keys
    "jellyfin_user": "",          # whose library to browse (blank = first user)
    "jellyfin_server_transcode": True,  # let the server shrink movies before download
    "jellyfin_mirror": False,     # copy every library song into jellyfin_mirror_dir, then tell Jellyfin to rescan
    "jellyfin_mirror_dir": "",    # folder (or network share) a Jellyfin music library reads from
    "companion_promo_hidden": False,    # "Don't show this again" on the Companion app offer
    "companion_update_skipped": "",     # release tag the user chose to skip
    "app_update_skipped": "",           # PodBridge commit the user chose to skip
    "changelog_seen_rev": "",           # commit whose "What's new" popup was last shown
    "update_branch": "main",           # which GitHub branch PodBridge updates from: "main" or "dev"
    "theme": "system",                  # system | light-modern | dark-modern | light-classic | dark-classic
    "cookies_browser": "",              # yt-dlp reads YouTube cookies from this browser ("" = none)
    "hiss_notice_seen": False,          # the one-time "some videos may hiss on the iPod" popup was shown
    "cleanup_use_llm": True,           # title cleanup asks a local Ollama model about parts the rules don't know
    "cleanup_model": "",                # "" = the best installed model
    "ollama_url": "http://127.0.0.1:11434",
    "update_check_minutes": 60,         # how often to look for updates; 0 = only when asked
}

_lock = threading.Lock()


def load() -> dict:
    data = dict(DEFAULTS)
    try:
        # utf-8-sig: Notepad / PowerShell may save the file with a BOM
        data.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError):
        pass
    return data


def save(updates: dict) -> dict:
    with _lock:
        data = load()
        for k, v in updates.items():
            if k in DEFAULTS:
                data[k] = v
        SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return data


def library_dir() -> Path:
    p = Path(load()["library_dir"])
    p.mkdir(parents=True, exist_ok=True)
    return p


def downloads_dir() -> Path:
    p = library_dir() / "Downtify"
    p.mkdir(parents=True, exist_ok=True)
    return p


def videos_dir() -> Path:
    p = library_dir() / "Videos"
    p.mkdir(parents=True, exist_ok=True)
    return p


def audiobooks_dir() -> Path:
    p = library_dir() / "Audiobooks"
    p.mkdir(parents=True, exist_ok=True)
    return p


def from_ipod_dir() -> Path:
    p = library_dir() / "From iPod"
    p.mkdir(parents=True, exist_ok=True)
    return p
