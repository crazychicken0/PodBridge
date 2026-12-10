import sys, tempfile
sys.path.insert(0, r"D:\PodBridge")
from pathlib import Path
from podbridge import ipodfs, devices, ipod
src, g, mp3 = sys.argv[1], sys.argv[2], Path(sys.argv[3])
remote = ipodfs.LocalRemoteFS(src)
st = ipodfs.Stage(remote, tempfile.mkdtemp(prefix="stg"))
st.pull()
dev = devices.IPodInfo(drive=str(st.root)+"\\", name="stage", kind=devices.NANO7, model="nano7", serial=g, guid=bytes.fromhex(g))
b = ipod.open_backend(dev)
n0 = len(b.list_tracks())
b.add_track(mp3, {"title":"StageTest","artist":"PB","album":"PB Album"}, None, "")
b.commit(); b.close()
plan = st.plan(); print("plan:", [r.split("/")[-1] for r in plan["upload"]], "delete", len(plan["delete"]))
print("push:", st.push())
st.close()
# fresh stage from the "iPod" after the push
st2 = ipodfs.Stage(remote, tempfile.mkdtemp(prefix="stg")); st2.pull()
dev2 = devices.IPodInfo(drive=str(st2.root)+"\\", name="stage", kind=devices.NANO7, model="nano7", serial=g, guid=bytes.fromhex(g))
b2 = ipod.open_backend(dev2)
tr = b2.list_tracks()
print("tracks", n0, "->", len(tr), "| has new:", any(t["title"]=="StageTest" for t in tr))
new = [t for t in tr if t["title"]=="StageTest"][0]
print("file on iPod:", Path(str(new["path"]).replace(str(st2.root), src)).exists())
b2.close(); st2.close()