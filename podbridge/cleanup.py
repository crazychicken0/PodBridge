"""Clean up song titles and artists that came with website clutter ("Official Video", "[From ...]",
"Artist - " in front of the title, "- Topic" after the artist ...).

Plain rules decide everything they are sure about. A bracketed part the rules don't know is
put to a local language model (Ollama) as one small question: "is this part of the song's
name, or extra information?" The answer is forced to be SONG or EXTRA, so the model can only
choose what to keep or drop from text that is already there. It never writes new text.
Without Ollama, unknown parts are simply left alone.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.request

from . import config

log = logging.getLogger("podbridge.cleanup")

# bracketed parts that are clutter whatever else they say
_STRONG = re.compile(
    r"\blyrics?\b|\bvideo\b|\baudio\b|\bhd\b|\bhq\b|\b[48]k\b|\bmv\b|\bpv\b|visuali[sz]er|\bfrom\b|\bost\b|"
    r"soundtrack|\bncs\b|remaster|out now|premiere|\b(19|20)\d\d\b|free download|copyright|monstercat|\btrailer\b|"
    r"stream|subtitle|romaji|full (song|album|version)", re.I)
# parts that belong to the song
_KEEP = re.compile(
    r"\bfeat\b|\bft\b|featuring|\bwith\b|remix|\bmix\b|\bedit\b|version|\blive\b|acoustic|instrumental|"
    r"sped up|slowed|nightcore|\bcover\b|\bdemo\b|\bpt\b|\bpart\b|\bvip\b|reprise|extended|radio|\bvocal\b|"
    r"\bdub\b|\bremake\b|\bbonus\b|\bunplugged\b|taylor|\bacapella\b|a cappella", re.I)
# clutter, unless something above says otherwise
_WEAK = re.compile(r"official|\bsub\b|\beng\b|\bkan\b|\brom\b|\bexplicit\b|\bclean\b|\bnew\b|release", re.I)
_BRACKET = re.compile(r"\[[^\]]*\]|\([^)]*\)|【[^】]*】|「[^」]*」|『[^』]*』|〔[^〕]*〕")
_SEP = r"\s+[-–—―]\s+"


def _norm(s: str) -> str:
    return re.sub(r"[^\w]+", "", (s or "").casefold())


def clean_artist(artist: str) -> str:
    return re.sub(r"\s*[-–]\s*topic$", "", (artist or "").strip(), flags=re.I).strip()


def _artist_names(artist: str) -> list[str]:
    parts = re.split(r"\s*(?:;|/|,|&|\bfeat\.?|\bft\.?|\bx\b|\band\b)\s*", clean_artist(artist), flags=re.I)
    return [p for p in parts if p.strip()]


def _strip_artist_prefix(title: str, artist: str) -> str:
    """'Camellia - TEMPO KATANA' -> 'TEMPO KATANA' when the first part is one of the artists."""
    names = {_norm(n) for n in _artist_names(artist)} | {_norm(clean_artist(artist))}
    names.discard("")
    t = title
    for _ in range(2):                              # "Artist - Artist - Title" happens
        m = re.match(r"^(.{1,80}?)" + _SEP + r"(.+)$", t)
        if not m or _norm(m.group(1)) not in names:
            break
        t = m.group(2)
    m = re.match(r"^(.+?)" + _SEP + r"(.{1,80})$", t)         # "Back In Black - AC/DC"
    if m and _norm(m.group(2)) in names:
        t = m.group(1)
    return t


def classify_part(artist: str, song: str, part: str) -> str:
    """'KEEP', 'DROP' or 'UNSURE' for one bracketed part, by rules only."""
    inner = part[1:-1].strip()
    if not inner:
        return "DROP"
    if _STRONG.search(inner):
        return "DROP"
    if _KEEP.search(inner):
        return "KEEP"
    if _WEAK.search(inner):
        return "DROP"
    return "UNSURE"


def rule_clean(title: str, artist: str) -> dict:
    """{"title", "artist", "unsure": [parts the rules can't decide], "dropped": [...]}"""
    out_artist = clean_artist(artist)
    t = (title or "").strip()
    t = re.split(r"\s+\|\s+", t)[0]                         # "Title | Channel / hashtags"
    t = _strip_artist_prefix(t, out_artist or artist)
    dropped, unsure = [], []
    # the front: leading 【MV】 style tags
    while True:
        m = re.match(r"^\s*(" + _BRACKET.pattern + r")\s*", t)
        if m and classify_part(out_artist, t, m.group(1)) == "DROP":
            dropped.append(m.group(1))
            t = t[m.end():]
            t = _strip_artist_prefix(t, out_artist or artist)
        else:
            break
    for part in _BRACKET.findall(t):
        verdict = classify_part(out_artist, t, part)
        if verdict == "DROP":
            dropped.append(part)
        elif verdict == "UNSURE":
            unsure.append(part)
    for part in dropped:
        t = t.replace(part, " ", 1)
    t = re.sub(r"\s{2,}", " ", t).strip(" -–—|·•:,")
    if not t:
        t = (title or "").strip()
        dropped, unsure = [], []
    return {"title": t, "artist": out_artist, "unsure": unsure, "dropped": dropped}


# ---------------------------------------------------------------- the local model (Ollama)
_PREFER = ("qwen3:", "qwen2.5", "llama3.1", "llama3.3", "llama3.2", "gemma3:12b", "gemma3:4b", "phi4", "phi3",
           "mistral", "gemma2", "gemma3", "tinyllama")
_SKIP = ("cloud", "vibe", "embed", "r1", "vision", "coder", "gpt-oss")
_cache: dict = {}
_SCHEMA = {"type": "object", "properties": {"label": {"type": "string", "enum": ["SONG", "EXTRA"]}},
           "required": ["label"]}
_PROMPT = """You help clean up the titles of downloaded songs. A song's title has a part in brackets. Decide whether that part belongs to the song's real title, or is extra information that was added by a website (the video type, quality, where the song is from, a release label, a year, a campaign).

SONG means it is part of the real title: remix or version names, live versions, "feat." credits, part numbers, "Taylor's Version", "Radio Edit", "Sped Up".
EXTRA means it is not: "Official Video", "Lyrics", "HD", "4K", "[From some game or film]", "NCS Release", "Remastered 2011", "Anniversary Edition", a year.

Examples:
Song: Hello | Part: (Official Video) -> EXTRA
Song: Hello | Part: (Acoustic) -> SONG
Song: Blinding Lights | Part: [From the Movie Soundtrack] -> EXTRA
Song: Closer | Part: (feat. Halsey) -> SONG

Artist: %s
Song: %s | Part: %s ->"""


def _url() -> str:
    return (config.load().get("ollama_url") or "http://127.0.0.1:11434").rstrip("/")


def models() -> list[str]:
    """Models installed in Ollama (empty if it isn't running)."""
    try:
        with urllib.request.urlopen(_url() + "/api/tags", timeout=3) as r:
            return [m["name"] for m in json.load(r).get("models", [])]
    except Exception:
        return []


def pick_model(available: list[str] | None = None) -> str:
    """The model setting if it is installed, else the best one installed (TinyLlama only as a last resort)."""
    cfg = config.load()
    av = available if available is not None else models()
    want = (cfg.get("cleanup_model") or "").strip()
    if want and (want in av or not av):
        return want
    ok =[m for m in av if not any(s in m.lower() for s in _SKIP)]
    for pref in _PREFER:
        for m in ok:
            if m.lower().startswith(pref):
                return m
    return ""


def ask_model(model: str, artist: str, song: str, part: str) -> str:
    """'SONG' or 'EXTRA' (or '' when the model can't be reached)."""
    key = (model, artist, song, part)
    if key in _cache:
        return _cache[key]
    body = {"model": model, "prompt": _PROMPT % (artist, song, part), "stream": False, "format": _SCHEMA,
            "think": False, "options": {"temperature": 0, "num_predict": 20}}
    req = urllib.request.Request(_url() + "/api/generate", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            label = json.loads(json.load(r)["response"]).get("label", "")
    except Exception as e:
        log.info("the language model didn't answer: %s", e)
        return ""
    label = label if label in ("SONG", "EXTRA") else ""
    _cache[key] = label
    return label


def suggest(title: str, artist: str, *, model: str = "") -> dict:
    """{"changes": {"title": new, "artist": new}, "note": why} (empty changes: leave it alone)."""
    r = rule_clean(title, artist)
    t, how = r["title"], []
    if r["dropped"]:
        how.append("removed " + ", ".join(r["dropped"]))
    drop_more = []
    if r["unsure"] and model:
        base = _BRACKET.sub(" ", t)
        base = re.sub(r"\s{2,}", " ", base).strip()
        for part in r["unsure"]:
            if ask_model(model, r["artist"] or artist, base, part) == "EXTRA":
                drop_more.append(part)
        for part in drop_more:
            t = t.replace(part, " ", 1)
        t = re.sub(r"\s{2,}", " ", t).strip(" -–—|·•:,")
        if drop_more:
            how.append(f"removed {', '.join(drop_more)} (decided by {model})")
    changes = {}
    if t and t != (title or "").strip():
        changes["title"] = t
    if r["artist"] and r["artist"] != (artist or "").strip():
        changes["artist"] = r["artist"]
        if not changes.get("title") and not how:
            how.append("took '- Topic' off the artist")
    if "title" in changes and not how:
        how.append("took the artist's name out of the title")
    return {"changes": changes, "note": "; ".join(how), "unsure": [p for p in r["unsure"] if p not in drop_more]}
