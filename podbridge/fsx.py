"""Hooks that let the sync engine run against an iPod that isn't a drive letter.

On Windows nothing is installed and both helpers fall straight through to the normal calls.
On Android, ipodfs.Stage installs them: the engine works on a local copy ("stage") of the iPod's
database area, where music files are empty placeholders until something actually needs them.
"""
from __future__ import annotations

import shutil
from pathlib import Path

_materialize = None
_disk_usage = None
transcode = None      # Android: callable(src, dst, bitrate) -> None, replaces the ffmpeg command line


def set_hooks(materialize=None, disk_usage=None) -> None:
    global _materialize, _disk_usage
    _materialize, _disk_usage = materialize, disk_usage


def materialize(path) -> None:
    """Make sure a file that lives on the iPod is really there (downloads it if it's a placeholder)."""
    if _materialize is not None:
        _materialize(Path(path))


def disk_usage(path):
    """shutil.disk_usage, but answering for the real iPod when running on a stage."""
    if _disk_usage is not None:
        return _disk_usage(path)
    return shutil.disk_usage(path)
