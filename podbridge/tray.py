"""A notification-area (system tray) icon with "Open in browser" and "Exit".

Plain ctypes on the Win32 API, so it needs no extra package. The icon lives on its own thread
with a hidden message-only window.
"""
from __future__ import annotations

import ctypes
import logging
import os
import tempfile
import threading
from ctypes import wintypes

log = logging.getLogger("podbridge.tray")

WM_USER = 0x0400
WM_TRAY = WM_USER + 1
WM_LBUTTONDBLCLK, WM_RBUTTONUP, WM_COMMAND, WM_DESTROY = 0x0203, 0x0205, 0x0111, 0x0002
NIM_ADD, NIM_DELETE = 0, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 1, 2, 4
ID_OPEN, ID_EXIT = 1001, 1002

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASS(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HANDLE),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


class NOTIFYICONDATA(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HANDLE),
                ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256), ("uTimeout", wintypes.UINT),
                ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD)]


_nid: NOTIFYICONDATA | None = None      # set once the icon exists


def notify(title: str, text: str) -> None:
    """Show a Windows notification (a balloon / toast from the tray icon). Does nothing without the icon."""
    nid = _nid
    if nid is None:
        return
    try:
        nid.uFlags = 0x10                       # NIF_INFO
        nid.szInfoTitle, nid.szInfo, nid.dwInfoFlags = title[:63], text[:255], 1   # NIIF_INFO
        ctypes.windll.shell32.Shell_NotifyIconW(1, ctypes.byref(nid))              # NIM_MODIFY
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
    except Exception:
        log.debug("notification failed", exc_info=True)


def _make_icon() -> wintypes.HANDLE | None:
    """Draw a small iPod-ish glyph, save it as an .ico and load it."""
    try:
        from PIL import Image, ImageDraw
        im = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.rounded_rectangle((12, 2, 52, 62), radius=9, fill=(40, 44, 52, 255))
        d.rounded_rectangle((17, 8, 47, 30), radius=3, fill=(86, 156, 255, 255))
        d.ellipse((17, 34, 47, 58), fill=(225, 228, 235, 255))
        d.ellipse((27, 42, 37, 52), fill=(40, 44, 52, 255))
        path = os.path.join(tempfile.gettempdir(), "podbridge-tray.ico")
        im.save(path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48)])
        # LR_LOADFROMFILE | LR_DEFAULTSIZE, IMAGE_ICON
        return ctypes.windll.user32.LoadImageW(None, path, 1, 0, 0, 0x10 | 0x40)
    except Exception:
        log.debug("tray icon image failed", exc_info=True)
        return None


APP_ID = "PodBridge"       # Windows may show this id itself as the app name, so it's the name


def _register_app_name() -> None:
    """Windows labels notifications with the app's name: for a script that's "python". Give this process an
    app id and register its display name (per-user, no admin needed) so they say PodBridge."""
    try:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{APP_ID}") as k:
            winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, "PodBridge")
            ico = os.path.join(tempfile.gettempdir(), "podbridge-tray.ico")
            if os.path.exists(ico):
                winreg.SetValueEx(k, "IconUri", 0, winreg.REG_SZ, ico)
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(ctypes.c_wchar_p(APP_ID))
    except Exception:
        log.debug("couldn't register the app name", exc_info=True)


def start(on_open, on_exit, tip: str = "PodBridge") -> None:
    """Show the tray icon (returns at once). on_open / on_exit run on the tray thread."""
    if os.name != "nt":
        return
    _register_app_name()
    threading.Thread(target=_run, args=(on_open, on_exit, tip), name="tray", daemon=True).start()


def _run(on_open, on_exit, tip):
    try:
        u, s = ctypes.windll.user32, ctypes.windll.shell32
        u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.DefWindowProcW.restype = LRESULT
        H = wintypes.HANDLE
        u.CreateWindowExW.restype = wintypes.HWND
        u.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, H, H, H,
                                      ctypes.c_void_p]
        u.CreatePopupMenu.restype = wintypes.HMENU
        u.AppendMenuW.argtypes = [H, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
        u.TrackPopupMenu.argtypes = [H, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, H, ctypes.c_void_p]
        u.DestroyMenu.argtypes = [H]
        u.SetForegroundWindow.argtypes = [H]
        u.LoadImageW.restype = wintypes.HANDLE
        u.LoadImageW.argtypes = [H, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        ctypes.windll.kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        s.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.c_void_p]
        hicon = _make_icon() or u.LoadIconW(None, wintypes.LPCWSTR(32512))   # IDI_APPLICATION
        global _nid
        nid = NOTIFYICONDATA()

        def wndproc(hwnd, msg, wp, lp):
            if msg == WM_TRAY:
                if lp == WM_LBUTTONDBLCLK:
                    on_open()
                elif lp == WM_RBUTTONUP:
                    menu = u.CreatePopupMenu()
                    u.AppendMenuW(menu, 0, ID_OPEN, "Open in browser")
                    u.AppendMenuW(menu, 0, ID_EXIT, "Exit")
                    pt = wintypes.POINT()
                    u.GetCursorPos(ctypes.byref(pt))
                    u.SetForegroundWindow(hwnd)     # so the menu closes when you click elsewhere
                    cmd = u.TrackPopupMenu(menu, 0x0100 | 0x0002, pt.x, pt.y, 0, hwnd, None)  # RETURNCMD|RIGHTBUTTON
                    u.DestroyMenu(menu)
                    if cmd == ID_OPEN:
                        on_open()
                    elif cmd == ID_EXIT:
                        s.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                        on_exit()
                return 0
            if msg == WM_DESTROY:
                u.PostQuitMessage(0)
                return 0
            return u.DefWindowProcW(hwnd, msg, wp, lp)

        proc = WNDPROC(wndproc)             # keep a reference for the life of the thread
        wc = WNDCLASS()
        wc.lpfnWndProc, wc.lpszClassName = proc, "PodBridgeTray"
        wc.hInstance = ctypes.windll.kernel32.GetModuleHandleW(None)
        u.RegisterClassW(ctypes.byref(wc))
        hwnd = u.CreateWindowExW(0, "PodBridgeTray", "PodBridge", 0, 0, 0, 0, 0, None, None, wc.hInstance, None)
        nid.cbSize, nid.hWnd, nid.uID = ctypes.sizeof(NOTIFYICONDATA), hwnd, 1
        nid.uFlags, nid.uCallbackMessage, nid.hIcon, nid.szTip = NIF_MESSAGE | NIF_ICON | NIF_TIP, WM_TRAY, hicon, tip
        if not s.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
            log.warning("couldn't add the tray icon")
            return
        _nid = nid
        msg = wintypes.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))
    except Exception:
        log.exception("tray icon failed")
