"""What a release holds before downloading it: the file list of its .torrent and its
NFO (a MediaInfo dump, often). Pure functions, no I/O."""
from __future__ import annotations

import re

from . import tiers

VIDEO_EXT = {"mkv", "mp4", "avi", "m4v", "ts", "m2ts"}


class TorrentError(ValueError):
    pass


def bdecode(data: bytes):
    """Decode bencoded bytes (a .torrent)."""
    def at(i: int):
        c = data[i:i + 1]
        if c == b"i":
            j = data.index(b"e", i)
            return int(data[i + 1:j]), j + 1
        if c == b"l":
            i, out = i + 1, []
            while data[i:i + 1] != b"e":
                v, i = at(i)
                out.append(v)
            return out, i + 1
        if c == b"d":
            i, out = i + 1, {}
            while data[i:i + 1] != b"e":
                k, i = at(i)
                v, i = at(i)
                out[k] = v
            return out, i + 1
        if c.isdigit():
            j = data.index(b":", i)
            n = int(data[i:j])
            return data[j + 1:j + 1 + n], j + 1 + n
        raise TorrentError(f"bad bencode at {i}")
    try:
        value, _ = at(0)
    except (ValueError, IndexError) as e:
        raise TorrentError(str(e)) from e
    return value


def torrent_files(data: bytes) -> list[dict]:
    """The files of a .torrent: [{path, size}], paths relative to the torrent."""
    meta = bdecode(data)
    if not isinstance(meta, dict) or b"info" not in meta:
        raise TorrentError("no info dictionary")
    info = meta[b"info"]
    name = info.get(b"name", b"").decode("utf-8", "replace")
    if b"files" not in info:
        return [{"path": name, "size": int(info.get(b"length", 0))}]
    return [{"path": "/".join(p.decode("utf-8", "replace") for p in f.get(b"path.utf-8", f.get(b"path", []))),
             "size": int(f.get(b"length", 0))} for f in info[b"files"]]


def ext(path: str) -> str:
    return path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""


def videos(files: list[dict]) -> list[dict]:
    """The video files, without samples and extras."""
    return [f for f in files if ext(f["path"]) in VIDEO_EXT and not re.search(r"(?i)\b(sample|trailer|extras?)\b", f["path"])]


def nfo_files(files: list[dict]) -> list[dict]:
    return [f for f in files if ext(f["path"]) == "nfo" and f["size"] < 512 * 1024]


_SUB_NAME = re.compile(r"(?i)(?:^|[/._ \-\[(])(?:\d+_)?([a-z]{2,3}|english|french|francais|français)(?:[._ \-\])](?:forced|sdh|cc|hi|full))*\.(srt|ass|ssa|sub|idx|sup|vtt)$")


def sidecar_subs(files: list[dict]) -> list[str]:
    """Subtitle languages shipped as files in the torrent (Subs/English.srt, movie.fr.srt…)."""
    out = []
    for f in files:
        name = f["path"].rsplit("/", 1)[-1]
        m = _SUB_NAME.search("/" + name)
        if m:
            lang = tiers.lang_key(m.group(1))
            if lang != "und" and lang not in out and lang in tiers.LANG_CODES:
                out.append(lang)
    return out


# ---- NFO: MediaInfo text ("Audio #1 … Language : French") or the free-form blocks of
# French release NFOs ("Langue(s) : Français, Anglais", "Sous-titres : Français").

_FREE_LANG = {
    "francais": "french", "français": "french", "french": "french", "vff": "french", "vfq": "french", "vfi": "french",
    "truefrench": "french", "anglais": "english", "english": "english", "vo": None, "suedois": "swedish",
    "suédois": "swedish", "allemand": "german", "espagnol": "spanish", "italien": "italian", "japonais": "japanese",
    "coreen": "korean", "coréen": "korean", "danois": "danish", "norvegien": "norwegian", "norvégien": "norwegian",
    "neerlandais": "dutch", "néerlandais": "dutch", "portugais": "portuguese", "russe": "russian",
}


def _lang(word: str) -> str | None:
    w = word.strip().strip("()[]:-").lower()
    if not w:
        return None
    if w in _FREE_LANG:
        return _FREE_LANG[w]
    key = tiers.lang_key(w)
    return key if key in tiers.LANG_CODES else None


def _langs_in(text: str) -> list[str]:
    out = []
    for word in re.split(r"[,/;+&|]|\bet\b|\band\b|\s-\s", text):
        first = word.strip().split(" ")[0] if word.strip() else ""
        lang = _lang(first) or _lang(word)
        if lang and lang not in out:
            out.append(lang)
    return out


def parse_nfo(text: str) -> tiers.Streams | None:
    """Audio and subtitle languages an NFO lists, or None when it lists none."""
    audio: list[str] = []
    subs: list[str] = []
    section = None
    for line in text.replace("\r", "").split("\n"):
        s = line.strip().strip("│║|*:#=-").strip()
        if not s:
            continue
        head = re.match(r"(?i)^(audio|text|subtitles?|sous[ -]?titres?|video|general|menu|chapters?)(?:\s*#\s*\d+)?\s*$", s)
        if head:
            word = head.group(1).lower()
            section = "audio" if word == "audio" else "subs" if word.startswith(("text", "sub", "sous")) else None
            continue
        kv = re.match(r"(?i)^([A-Za-zéèô()\s/-]+?)\s*[:.]{1,}\s*(.+)$", s)
        if not kv:
            continue
        key, value = kv.group(1).strip().lower(), kv.group(2).strip()
        if key in ("language", "langue") and section:
            lang = _lang(value.split(" ")[0]) or _lang(value)
            if lang:
                (audio if section == "audio" else subs).append(lang)
        elif re.fullmatch(r"(audio|audios|langues?|langue\(s\)|langue audio|pistes? audio|languages?)", key):
            for lang in _langs_in(value):
                if lang not in audio:
                    audio.append(lang)
        elif re.fullmatch(r"(sous[ -]?titres?(?:\(s\))?|subtitles?|subs?|st)", key):
            for lang in _langs_in(value):
                if lang not in subs:
                    subs.append(lang)
    if not audio and not subs:
        return None
    return tiers.Streams(audio=audio, subs=subs)
