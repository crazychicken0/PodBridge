"""Start PodBridge:  python -m podbridge [--background]"""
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


def main():
    # pythonw (PodBridge.vbs, Startup) has no stdout/stderr: give libraries something to write to
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    ap = argparse.ArgumentParser(prog="podbridge")
    ap.add_argument("--background", action="store_true", help="no window (e.g. when started with Windows)")
    ap.add_argument("--browser", action="store_true", help="(kept for old shortcuts; PodBridge always opens in the browser)")
    args = ap.parse_args()

    port = int(config.load()["ui_port"])
    url = f"http://127.0.0.1:{port}/"
    if _port_busy(port):  # already running: just show it
        if not args.background:
            webbrowser.open(url)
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

    tray.start(lambda: webbrowser.open(url), quit_app)

    try:
        if not args.background:
            webbrowser.open(url)
        t.join()          # runs until Exit is chosen from the tray icon
    except KeyboardInterrupt:
        pass
    finally:
        server.should_exit = True
        core.stop()


if __name__ == "__main__":
    main()
