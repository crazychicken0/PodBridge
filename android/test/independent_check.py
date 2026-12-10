import sys, hashlib, io
sys.path.insert(0, sys.argv[1] + r"\\pylib")
from pyfatfs.PyFatFS import PyFatFS
w = sys.argv[1]
cases = [("512-superfloppy",0),("512-mbr",2048*512),("4096-superfloppy-1spc",0),("4096-mbr-ipodlike",63*4096)]
allok = True
for name, off in cases:
    exp = {}
    for line in open(f"{w}\\{name}.md5", encoding="utf-8"):
        h, p = line.rstrip("\n").split("  ", 1); exp[p] = h
    fs = PyFatFS(f"{w}\\{name}.img", offset=off)
    bad = 0; seen = 0
    for p, h in exp.items():
        try:
            with fs.openbin("/" + p) as f: d = f.read()
        except Exception as e:
            bad += 1; print("  cannot read", p, e); continue
        seen += 1
        if hashlib.md5(d).hexdigest() != h: bad += 1; print("  md5 mismatch", p)
    # anything extra on the disk that we did not write?
    extra = []
    for root, dirs, files in fs.walk.walk("/"):
        for f in files:
            rel = (root.rstrip("/") + "/" + f.name).lstrip("/")
            if rel not in exp: extra.append(rel)
    fs.close()
    print(f"{name}: independent reader opened {seen}/{len(exp)} files, {bad} wrong, {len(extra)} unexpected extra files {extra[:3]}")
    allok &= (bad == 0 and not extra)
print("INDEPENDENT CHECK:", "PASS" if allok else "FAIL")

