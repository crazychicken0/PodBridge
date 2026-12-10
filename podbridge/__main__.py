"""Start PodBridge:  python -m podbridge [--background] [--browser]"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import socket
import sys
import threading
import time
import webbrowser

import uvicorn

from . import config


def _port_busy(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def _ask_running_instance_to_show(url: str) -> bool:
    """A second start: bring the running instance's (hidden) window back instead of opening another."""
    import json
    import urllib.request
    try:
        req = urllib.request.Request(url + "api/show-window", b"{}", {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=3) as r:
            return bool(json.load(r).get("shown"))
    except Exception:
        return False


def main():
    # pythonw (PodBridge.vbs, Startup) has no stdout/stderr: give libraries something to write to
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    ap = argparse.ArgumentParser(prog="podbridge")
    ap.add_argument("--background", action="store_true", help="no window (e.g. when started with Windows)")
    ap.add_argument("--browser", action="store_true", help="open in the default browser instead of an app window")
    args = ap.parse_args()

    port = int(config.load()["ui_port"])
    url = f"http://127.0.0.1:{port}/"
    if _port_busy(port):  # already running: just show it
        if not args.background and not _ask_running_instance_to_show(url):
            _show(url, args.browser, None)
        return

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        handlers=[logging.handlers.RotatingFileHandler(config.LOG_FILE, maxBytes=2_000_000,
                                                                       backupCount=2, encoding="utf-8"),
                                  logging.StreamHandler(sys.stderr) if sys.stderr else logging.NullHandler()])
    from .core import App
    from .server import create

    core = App()
    core.start()
    # log_config=None: uvicorn's own log setup needs a console and crashes under pythonw (no stdout)
    server = uvicorn.Server(uvicorn.Config(create(core), host="127.0.0.1", port=port, log_level="warning",
                                           log_config=None))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        time.sleep(0.05)
    logging.getLogger("podbridge").info("PodBridge ready at %s", url)

    def quit_app():
        logging.getLogger("podbridge").info("Exit chosen from the tray icon")
        server.should_exit = True
        core.stop()
        os._exit(0)

    from . import tray

    def open_ui():
        w = _window["w"]
        if w is not None:                     # the app window is just hidden: bring it back
            try:
                w.show()
                w.restore()
                return
            except Exception:
                _window["w"] = None
        webbrowser.open(url)

    tray.start(open_ui, quit_app)
    core.show_window = lambda: bool(_window["w"] is not None and (open_ui() or True))

    try:
        if args.background:
            t.join()
        else:
            _show(url, args.browser, t)
    except KeyboardInterrupt:
        pass
    finally:
        server.should_exit = True
        core.stop()


_window: dict = {"w": None}


def _show(url: str, browser: bool, server_thread):
    if not browser:
        try:
            import webview  # pywebview: a real app window (Edge WebView2)
            win = webview.create_window("PodBridge", url, width=1240, height=820, min_size=(420, 500))
            if server_thread is not None and config.load().get("close_to_tray", True):
                _window["w"] = win

                def on_closing():
                    # keep running in the tray so iPods still sync; "Open" there shows the window again
                    win.hide()
                    return False
                win.events.closing += on_closing
            webview.start()
            return  # closing the window quits the app (when it isn't kept in the tray)
        except ImportError:
            pass
    webbrowser.open(url)
    if server_thread is not None:
        server_thread.join()


if __name__ == "__main__":
    main()
