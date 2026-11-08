"""ffprobe / ffmpeg / mkvmerge helpers."""
from __future__ import annotations

import json
import re
import subprocess

import numpy as np

# ISO 639 codes as found in files, by canonical 3-letter code
_ALIASES = {
    "fre": {"fre", "fra", "fr", "french"},
    "eng": {"eng", "en", "english"},
    "jpn": {"jpn", "ja", "japanese"},
    "kor": {"kor", "ko", "korean"},
    "spa": {"spa", "es", "spanish"},
    "ger": {"ger", "deu", "de", "german"},
    "ita": {"ita", "it", "italian"},
    "chi": {"chi", "zho", "zh", "chinese", "cmn", "yue"},
    # the other languages of jellyboost-grab's tiers.LANG_CODES, so grab can name them
    "por": {"por", "pt", "portuguese"}, "dut": {"dut", "nld", "nl", "dutch"}, "rus": {"rus", "ru", "russian"},
    "hin": {"hin", "hi", "hindi"}, "tel": {"tel", "te", "telugu"}, "tam": {"tam", "ta", "tamil"},
    "ben": {"ben", "bn", "bengali"}, "swe": {"swe", "sv", "swedish"}, "dan": {"dan", "da", "danish"},
    "nor": {"nor", "nob", "nno", "no", "nb", "norwegian"}, "fin": {"fin", "fi", "finnish"},
    "pol": {"pol", "pl", "polish"}, "tur": {"tur", "tr", "turkish"}, "ara": {"ara", "ar", "arabic"},
    "heb": {"heb", "he", "hebrew"}, "rum": {"rum", "ron", "ro", "romanian"}, "tha": {"tha", "th", "thai"},
    "gre": {"gre", "ell", "el", "greek"}, "cze": {"cze", "ces", "cs", "czech"}, "hun": {"hun", "hu", "hungarian"},
    "ukr": {"ukr", "uk", "ukrainian"}, "vie": {"vie", "vi", "vietnamese"},
    "ind": {"ind", "id", "in", "indonesian"}, "may": {"may", "msa", "ms", "malay"},
    "per": {"per", "fas", "fa", "persian"}, "ice": {"ice", "isl", "is", "icelandic"},
}
TEXT_SUBS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}


class MediaError(Exception):
    pass


def lang3(code: str | None) -> str:
    c = (code or "").strip().lower()
    for k, v in _ALIASES.items():
        if c in v:
            return k
    return c or "und"


def run(cmd: list[str], timeout: int = 3600, binary: bool = False):
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, text=not binary)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise MediaError(f"{cmd[0]}: {e}") from e
    if not (r.returncode == 0 or (cmd[0] == "mkvmerge" and r.returncode == 1)):  # mkvmerge 1 = warnings
        err = r.stderr if not binary else r.stderr.decode(errors="replace")
        raise MediaError(f"{cmd[0]} failed ({r.returncode}): {err.strip()[-400:]}")
    return r.stdout


def probe(path: str) -> dict:
    out = run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path], timeout=300)
    return json.loads(out or "{}")


def duration(info: dict) -> float:
    """The video's duration (the video stream if it says, else the container)."""
    for s in info.get("streams", []):
        if s.get("codec_type") == "video" and s.get("duration"):
            return float(s["duration"])
    for s in info.get("streams", []):
        d = (s.get("tags") or {}).get("DURATION")
        if s.get("codec_type") == "video" and d:
            h, m, sec = d.split(":")
            return int(h) * 3600 + int(m) * 60 + float(sec)
    return float((info.get("format") or {}).get("duration") or 0)


def streams(info: dict, kind: str) -> list[dict]:
    """Streams of one kind ('audio', 'subtitle'), with their per-kind index `n` (ffmpeg a:N / s:N)."""
    out = []
    for s in info.get("streams", []):
        if s.get("codec_type") == kind:
            out.append({"n": len(out), "index": s.get("index"), "lang": lang3((s.get("tags") or {}).get("language")),
                        "codec": s.get("codec_name"), "channels": s.get("channels"), "title": (s.get("tags") or {}).get("title"),
                        "forced": bool((s.get("disposition") or {}).get("forced"))})
    return out


def find_audio(info: dict, lang: str | None) -> int | None:
    """a:N of the first audio stream in `lang`; with no language asked, the first audio stream."""
    a = streams(info, "audio")
    if not a:
        return None
    if not lang:
        return 0
    want = lang3(lang)
    hit = next((s["n"] for s in a if s["lang"] == want), None)
    if hit is None and len(a) == 1 and a[0]["lang"] == "und":
        return 0
    return hit


def is_forced(s: dict) -> bool:
    """A forced subtitle (only the foreign lines): flagged so, or titled so ("FR Forced", "Forcés")."""
    return bool(s.get("forced")) or bool(re.search(r"(?i)forc", s.get("title") or ""))


def find_text_sub(info: dict, lang: str) -> int | None:
    """s:N of the subtitle in `lang` to take from a release: a text one, not forced (a forced subtitle only
    carries the foreign lines). None when there is none."""
    want = lang3(lang)
    text = [s for s in streams(info, "subtitle") if s["lang"] == want and s["codec"] in TEXT_SUBS]
    full = [s for s in text if not is_forced(s)]
    return full[0]["n"] if full else None


def decode(path: str, n: int, rate: int, extra_filter: str | None = None) -> np.ndarray:
    """Audio stream a:n as mono float32 at `rate`, on the file's absolute timeline (a delayed
    stream is padded with silence from 0)."""
    af = f"aresample={rate}:async=1:first_pts=0"
    if extra_filter:
        af = extra_filter + "," + af
    raw = run(["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-map", f"0:a:{n}", "-vn", "-sn", "-dn",
               "-ac", "1", "-af", af, "-f", "f32le", "-acodec", "pcm_f32le", "-"], binary=True)
    return np.frombuffer(raw, dtype=np.float32).copy()


def extract_sub(path: str, n: int, out: str) -> None:
    run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", path, "-map", f"0:s:{n}", "-f", "srt", out])


def to_srt(src: str, out: str) -> None:
    run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src, "-f", "srt", out])
