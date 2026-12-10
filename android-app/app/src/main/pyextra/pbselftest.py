import importlib, sys, traceback

def run():
    out = ["python " + sys.version.split()[0]]
    for m in ["sqlite3", "mutagen", "PIL", "ipodsync", "ipodsync.library", "ipodsync.importer", "pygpod", "httpx",
              "podbridge.config", "podbridge.state", "podbridge.library", "podbridge.metadata", "podbridge.ipod",
              "podbridge.itunescdb", "podbridge.sync", "podbridge.devices", "podbridge.video"]:
        try:
            importlib.import_module(m)
            out.append("ok   " + m)
        except Exception:
            out.append("FAIL " + m + "\n" + traceback.format_exc(limit=2))
    return "\n".join(out)
