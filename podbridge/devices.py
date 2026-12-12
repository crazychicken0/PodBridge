"""Find mounted iPods (Windows drive letters, macOS /Volumes, Linux mounts) and work out model + FireWire GUID."""
from __future__ import annotations

import ctypes
import json
import logging
import os
import plistlib
import re
import shutil
import string
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import config

log = logging.getLogger("podbridge.devices")

NANO7 = "nano7"        # SQLite (iTunes Library.itlp) + hashAB  — also covers nano 6G
CLASSIC_DB = "itunesdb"  # classic iTunesDB (nano 2G and other older iPods)
SHUFFLE = "shuffle"      # iPod shuffle (iTunesSD): recognised and given a library, but not synced yet

_HEX16 = re.compile(r"(?<![0-9A-Fa-f])([0-9A-Fa-f]{16})(?![0-9A-Fa-f])")
_NO_WINDOW = 0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"


@dataclass
class IPodInfo:
    drive: str                 # "E:\\" on Windows, the mount folder ("/Volumes/IPOD") elsewhere
    name: str                  # volume label / iPod name
    kind: str                  # NANO7, CLASSIC_DB or SHUFFLE
    model: str                 # human readable
    serial: str                # FireWire GUID hex (stable device id) or volume serial fallback
    guid: bytes | None = None  # FireWire GUID bytes (needed for nano 6G/7G hashAB)
    total_bytes: int = 0
    free_bytes: int = 0
    extra: dict = field(default_factory=dict)

    @property
    def root(self) -> Path:
        return Path(self.drive)

    @property
    def control(self) -> Path:
        return self.root / "iPod_Control"

    def as_dict(self) -> dict:
        return {"drive": self.drive, "id": drive_id(self.drive), "name": self.name, "kind": self.kind, "model": self.model,
                "serial": self.serial, "total_bytes": self.total_bytes, "free_bytes": self.free_bytes,
                "guid_ok": self.guid is not None}


def drive_id(drive: str) -> str:
    """Short name for a drive in URLs and settings: the letter on Windows, the volume name elsewhere."""
    if IS_WIN:
        return drive[:1].upper()
    return Path(drive).name


def _mounts() -> list[str]:
    """Folders where removable disks are mounted (macOS and Linux)."""
    roots = []
    if IS_MAC:
        roots = [Path("/Volumes")]
    else:
        user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        roots = [Path("/media") / user, Path("/run/media") / user, Path("/media"), Path("/mnt")]
    out = []
    for r in roots:
        try:
            for p in sorted(r.iterdir()):
                if p.is_dir() and not p.is_symlink() and os.path.ismount(p):
                    out.append(str(p))      # (macOS lists the startup disk as a symlink: skipped)
        except OSError:
            pass
    return out


def _drives() -> list[str]:
    if not IS_WIN:
        return _mounts()
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    out = []
    for i, letter in enumerate(string.ascii_uppercase):
        if mask & (1 << i) and letter not in "AB":
            drive = f"{letter}:\\"
            # An iPod is a removable or fixed disk. Looking inside a network drive (a NAS that's off, full
            # or asleep) can block for minutes, which would stall the whole device loop, so skip those.
            if ctypes.windll.kernel32.GetDriveTypeW(drive) in (2, 3):
                out.append(drive)
    return out


def _run(cmd: list[str], timeout: int = 20) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                              creationflags=_NO_WINDOW).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _diskutil(drive: str) -> dict:
    out = subprocess.run(["diskutil", "info", "-plist", drive], capture_output=True, timeout=20).stdout \
        if IS_MAC else b""
    try:
        return plistlib.loads(out) if out else {}
    except Exception:
        return {}


def _volume_label(drive: str) -> tuple[str, int]:
    if not IS_WIN:
        uuid = _diskutil(drive).get("VolumeUUID") or ""
        if not uuid and not IS_MAC:     # Linux: the filesystem UUID
            dev = _run(["findmnt", "-no", "SOURCE", drive]).strip()
            uuid = _run(["lsblk", "-no", "UUID", dev]).strip() if dev else ""
        digits = re.sub(r"[^0-9A-Fa-f]", "", uuid)[:8]
        return Path(drive).name, int(digits, 16) if digits else 0
    buf = ctypes.create_unicode_buffer(261)
    serial = ctypes.c_ulong()
    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(drive), buf, 261, ctypes.byref(serial), None, None, None, 0)
    return (buf.value if ok else ""), serial.value


def _ps(cmd: str) -> str:
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                           capture_output=True, text=True, timeout=20, creationflags=_NO_WINDOW)
        return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _find_usb_serial(node, bsd: str) -> dict | None:
    """Walk system_profiler's USB tree for the device that has the disk `bsd` (e.g. disk4) as media."""
    if isinstance(node, list):
        for n in node:
            r = _find_usb_serial(n, bsd)
            if r:
                return r
    elif isinstance(node, dict):
        for m in node.get("Media") or []:
            if isinstance(m, dict) and (m.get("bsd_name") == bsd or
                                        any(v.get("bsd_name", "").startswith(bsd) for v in m.get("volumes") or [])):
                return {"SerialNumber": node.get("serial_num") or "", "Path": "",
                        "FriendlyName": node.get("_name") or "", "Model": node.get("_name") or ""}
        for v in node.values():
            if isinstance(v, (list, dict)):
                r = _find_usb_serial(v, bsd)
                if r:
                    return r
    return None


def _disk_identity(drive: str) -> dict:
    """Serial / USB path / model of the physical disk behind a drive."""
    if IS_MAC:
        whole = _diskutil(drive).get("ParentWholeDisk") or ""
        out = _run(["system_profiler", "SPUSBDataType", "SPUSBHostDataType", "-json"], 40)
        try:
            return (whole and _find_usb_serial(json.loads(out), whole)) or {}
        except ValueError:
            return {}
    if not IS_WIN:
        dev = _run(["findmnt", "-no", "SOURCE", drive]).strip()
        props = dict(l.split("=", 1) for l in _run(["udevadm", "info", "--query=property", "--name", dev]).splitlines()
                     if "=" in l) if dev else {}
        return {"SerialNumber": props.get("ID_SERIAL_SHORT", ""), "Path": props.get("ID_PATH", ""),
                "Model": props.get("ID_MODEL", "")}
    letter = drive[0]
    out = _ps(f"$d = Get-Partition -DriveLetter {letter} -ErrorAction SilentlyContinue | Get-Disk; "
              "if ($d) { $d | Select-Object SerialNumber,Path,FriendlyName,Model | ConvertTo-Json -Compress }")
    try:
        return json.loads(out) if out else {}
    except ValueError:
        return {}


def _read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _guid_from_text(text: str) -> bytes | None:
    m = re.search(r"(?:FireWireGUID|FirewireGuid)\D{0,40}?(?:0x)?([0-9A-Fa-f]{16})", text, re.I | re.S)
    return bytes.fromhex(m.group(1)) if m else None


def _model_from_sysinfo(text: str) -> str:
    m = re.search(r"ModelNumStr:\s*(\S+)", text)
    return m.group(1) if m else ""


def detect(drive: str) -> IPodInfo | None:
    root = Path(drive)
    control = root / "iPod_Control"
    if not (control / "iTunes").is_dir():
        return None
    label, vol_serial = _volume_label(drive)
    itlp = control / "iTunes" / "iTunes Library.itlp"
    sysinfo = _read_text(control / "Device" / "SysInfo")
    sysinfo_ext = _read_text(control / "Device" / "SysInfoExtended")

    kind = NANO7 if itlp.is_dir() else SHUFFLE if (control / "iTunes" / "iTunesSD").is_file() else CLASSIC_DB
    family = re.search(r"<key>FamilyID</key>\s*<integer>(\d+)</integer>", sysinfo_ext)
    model_num = _model_from_sysinfo(sysinfo)
    if kind == NANO7:
        model = "iPod nano (7th gen)"
        if family and family.group(1) == "16":   # nano 6G family id
            model = "iPod nano (6th gen)"
    elif kind == SHUFFLE:
        model = "iPod shuffle"
    else:
        model = "iPod nano (2nd gen)" if model_num[-4:] in ("A477", "A426", "A428", "A487", "A489",
                                                            "A497", "A725", "A726", "A899") else "iPod"
        if model_num:
            model += f" [{model_num}]"

    # FireWire GUID: manual override -> SysInfo(Extended) -> USB disk serial
    overrides = config.load().get("firewire_guid_overrides") or {}
    guid = None
    ov = overrides.get(drive_id(drive)) or overrides.get(drive)
    if ov and re.fullmatch(r"(0x)?[0-9A-Fa-f]{16}", ov.strip()):
        guid = bytes.fromhex(ov.strip()[-16:])
    guid = guid or _guid_from_text(sysinfo_ext) or _guid_from_text(sysinfo)
    ident = _disk_identity(drive)
    if guid is None:
        for src in (ident.get("SerialNumber") or "", ident.get("Path") or ""):
            m = _HEX16.search(src)
            if m:
                guid = bytes.fromhex(m.group(1))
                break
    if guid is None and kind == NANO7:
        log.warning("Could not determine FireWire GUID for %s", drive)

    usage = shutil.disk_usage(drive)
    serial = guid.hex().upper() if guid else f"VOL{vol_serial:08X}"
    return IPodInfo(drive=drive, name=label or "iPod", kind=kind, model=model, serial=serial, guid=guid,
                    total_bytes=usage.total, free_bytes=usage.free,
                    extra={"disk": ident, "model_num": model_num})


def scan() -> list[IPodInfo]:
    found = []
    for d in _drives():
        try:
            info = detect(d)
        except Exception as e:
            log.debug("probe %s failed: %s", d, e)
            continue
        if info:
            found.append(info)
    return found


def quick_present() -> list[str]:
    """Cheap check (no PowerShell) which drives currently hold an iPod_Control folder."""
    out = []
    for d in _drives():
        try:
            if (Path(d) / "iPod_Control" / "iTunes").is_dir():
                out.append(d)
        except OSError:
            pass
    return out


def _eject_other(drive: str) -> bool:
    """macOS / Linux: unmount and eject, then wait for the folder to go."""
    import time
    if IS_MAC:
        cmds = [["diskutil", "eject", drive]]
    else:
        dev = _run(["findmnt", "-no", "SOURCE", drive]).strip()
        cmds = [["udisksctl", "unmount", "-b", dev], ["udisksctl", "power-off", "-b", dev]] if dev else []
        cmds.append(["umount", drive])
    for c in cmds:
        _run(c, 60)
        if not Path(drive).exists() or not (Path(drive) / "iPod_Control").exists():
            break
    for _ in range(20):
        if not (Path(drive) / "iPod_Control").exists():
            return True
        time.sleep(0.5)
    return False


def eject(drive: str) -> bool:
    """Safely eject the drive (same as 'Eject' in Explorer)."""
    if not IS_WIN:
        return _eject_other(drive)
    letter = drive[0]
    # Verb names carry an accelerator ("E&ject"), so match with '&' stripped.
    cmd = ("$s = New-Object -ComObject Shell.Application; "
           f"$v = $s.Namespace(17).ParseName('{letter}:').Verbs() | "
           "Where-Object { $_.Name.Replace('&','') -eq 'Eject' } | Select-Object -First 1; "
           "if ($v) { $v.DoIt(); Start-Sleep 4 }")   # DoIt is async: keep the process alive
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-STA", "-Command", cmd],
                       capture_output=True, text=True, timeout=30, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        pass
    import time
    for _ in range(20):
        if not Path(f"{letter}:\\").exists():
            return True
        time.sleep(0.5)
    return not Path(f"{letter}:\\iPod_Control").exists()
