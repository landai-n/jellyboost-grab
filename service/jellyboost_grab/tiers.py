# Copied from arr-releases on 2026-11-05.
"""Release tiers: what a file actually has (measured) and what a release title
promises (promised). Pure functions, no I/O.

Tiers are integers, lower is better:

  standard ladder (original language is not French)
    1  original audio + French audio, English + French subs
    2  original audio + French audio, English subs
    3  original audio,                English + French subs
    4  original audio,                English subs
    5  English audio (with or without French), no English subs: last acceptable
  French ladder (original language is French)
    1  French audio, English + French subs
    2  French audio, English subs
    3  French audio, French subs
    4  French audio, no subs
  FLOOR (6): below the ladder

When no French dub exists at all (see dub_evidence), the standard tiers 3-5
count as 1-3: the French-audio tiers are out of reach.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

FLOOR = 6
LAST = 5  # standard ladder: English audio without English subs
BEST = 1

# Language names as Radarr/Sonarr spell them -> ISO 639 codes seen in files.
LANG_CODES: dict[str, set[str]] = {
    "english": {"eng", "en"},
    "french": {"fre", "fra", "fr"},
    "japanese": {"jpn", "ja"},
    "korean": {"kor", "ko"},
    "spanish": {"spa", "es"},
    "spanish (latino)": {"spa", "es"},
    "romanian": {"rum", "ron", "ro"},
    "thai": {"tha", "th"},
    "german": {"ger", "deu", "de"},
    "italian": {"ita", "it"},
    "portuguese": {"por", "pt"},
    "portuguese (brazil)": {"por", "pt"},
    "dutch": {"dut", "nld", "nl"},
    "chinese": {"chi", "zho", "zh", "cmn", "yue"},
    "russian": {"rus", "ru"},
    "hindi": {"hin", "hi"},
    "telugu": {"tel", "te"},
    "tamil": {"tam", "ta"},
    "bengali": {"ben", "bn"},
    "swedish": {"swe", "sv"},
    "danish": {"dan", "da"},
    "norwegian": {"nor", "nob", "nno", "no", "nb"},
    "finnish": {"fin", "fi"},
    "polish": {"pol", "pl"},
    "turkish": {"tur", "tr"},
    "arabic": {"ara", "ar"},
    "hebrew": {"heb", "he"},
    "greek": {"gre", "ell", "el"},
    "czech": {"cze", "ces", "cs"},
    "hungarian": {"hun", "hu"},
    "ukrainian": {"ukr", "uk"},
    "vietnamese": {"vie", "vi"},
    "indonesian": {"ind", "id"},
    "persian": {"per", "fas", "fa"},
    "icelandic": {"ice", "isl", "is"},
}
UNDEFINED = {"", "und", "unk", "unknown", "mis", "zxx", "mul"}

# A sidecar subtitle next to a video: <base>[.anything].<lang>[.forced|.sdh|.cc|.hi]*.<ext>
SUB_EXT = {"srt", "ass", "ssa", "sub", "vtt", "idx", "sup"}
SUB_FLAGS = {"forced", "sdh", "cc", "hi", "default", "full"}


def lang_key(name: str | None) -> str:
    """Canonical key for a language name or code ('English', 'eng', 'en' -> 'english')."""
    v = (name or "").strip().lower()
    if v in ("francais", "français", "vf", "vff", "truefrench"):
        return "french"
    if v in LANG_CODES:
        return v
    for key, codes in LANG_CODES.items():
        if v in codes:
            return key
    if v in UNDEFINED:
        return "und"
    # a region or variant after the language: French_Canadian, French_Parisian, fr-CA, pt_BR
    head = re.split(r"[_\-\s(]", v, maxsplit=1)[0]
    if head and head != v:
        key = lang_key(head)
        if key in LANG_CODES:
            return key
    return v


def _title_lang(title: str | None) -> str | None:
    t = (title or "").lower()
    if "english" in t or re.search(r"\beng?\b", t):
        return "english"
    if "french" in t or "français" in t or "francais" in t or re.search(r"\b(vff|vfq|vf|vostfr|fr)\b", t):
        return "french"
    return None


@dataclass
class Streams:
    """Languages found in a file, as canonical keys ('english', 'french', 'und', ...)."""
    audio: list[str] = field(default_factory=list)
    subs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"audio": self.audio, "subs": self.subs}


def streams_from_ffprobe(probe: dict) -> Streams:
    """ffprobe -show_streams -of json output (stream tags language/title)."""
    out = Streams()
    for s in probe.get("streams", []) or []:
        kind = s.get("codec_type")
        tags = s.get("tags") or {}
        lang = lang_key(tags.get("language"))
        if lang == "und":
            lang = _title_lang(tags.get("title")) or "und"
        if kind == "audio":
            out.audio.append(lang)
        elif kind == "subtitle":
            out.subs.append(lang)
    return out


def _split_mi(v: str | None) -> list[str]:
    if not v:
        return []
    return [lang_key(x) for x in re.split(r"[/,]", v) if x.strip()] or []


def streams_from_mediainfo(mi: dict | None) -> Streams | None:
    """Radarr/Sonarr movieFile.mediaInfo: audioLanguages 'eng/fre', subtitles 'eng/fre'."""
    if not mi:
        return None
    audio = _split_mi(mi.get("audioLanguages"))
    if not audio and (mi.get("audioStreamCount") or 0) > 0:
        audio = ["und"] * int(mi.get("audioStreamCount") or 1)
    return Streams(audio=audio, subs=_split_mi(mi.get("subtitles")))


def sidecar_langs(video_name: str, names: list[str]) -> list[str]:
    """Languages of the sidecar subtitles of `video_name` among the file names `names`."""
    base = video_name.rsplit(".", 1)[0].lower()
    out = []
    for n in names:
        low = n.lower()
        if not low.startswith(base + "."):
            continue
        parts = low[len(base) + 1:].split(".")
        if len(parts) < 2 or parts[-1] not in SUB_EXT:
            continue
        parts = parts[:-1]
        while parts and parts[-1] in SUB_FLAGS:
            parts.pop()
        if parts:
            key = lang_key(parts[-1])
            if key in LANG_CODES:
                out.append(key)
    return out


@dataclass
class Tier:
    tier: int                 # 1..4, FLOOR
    ladder: str               # "standard" | "french"
    original: bool            # has the original audio (French ladder: French audio)
    fr_audio: bool
    en_subs: bool
    fr_subs: bool

    @property
    def floor(self) -> bool:
        return self.tier >= FLOOR

    def to_dict(self) -> dict:
        return {"tier": self.tier, "ladder": self.ladder, "original": self.original,
                "frAudio": self.fr_audio, "enSubs": self.en_subs, "frSubs": self.fr_subs}


def ladder_of(original_language: str | None) -> str:
    return "french" if lang_key(original_language) == "french" else "standard"


def rank(ladder: str, original: bool, fr_audio: bool, en: bool, fr: bool, en_audio: bool = False) -> int:
    if ladder == "french":
        if not fr_audio:
            return FLOOR
        if en and fr:
            return 1
        if en:
            return 2
        if fr:
            return 3
        return 4
    if not original or not en:
        return LAST if en_audio else FLOOR
    if fr_audio:
        return 1 if fr else 2
    return 3 if fr else 4


def measure(streams: Streams, original_language: str | None) -> Tier:
    """Tier of a file from its stream languages and the item's original language."""
    ladder = ladder_of(original_language)
    orig = lang_key(original_language)
    audio = streams.audio
    only_und = len(audio) == 1 and audio[0] == "und"
    has_orig = only_und or (orig not in ("", "und") and orig in audio)
    if orig in ("", "und"):  # original language unknown: any audio counts
        has_orig = bool(audio)
    fr_audio = "french" in audio or (ladder == "french" and only_und)
    en = "english" in streams.subs
    fr = "french" in streams.subs
    en_audio = "english" in audio or (orig == "english" and only_und)
    t = rank(ladder, has_orig, fr_audio, en, fr, en_audio)
    return Tier(t, ladder, has_orig if ladder == "standard" else fr_audio, fr_audio, en, fr)


# ---- coverage: which household languages a file serves, whatever its tier
HOUSEHOLD = ("french", "english")  # the languages the ladder serves, in display order; set_household() replaces it
LADDER_LANGUAGES = {"french", "english"}  # the only languages the ladders and the estimates know


def set_household(codes: list[str]) -> tuple[str, ...]:
    """The household from Jellyboost's Languages endpoint ('fr', 'en'...), in its order. An empty list keeps the
    current one. Returns the languages the ladders don't model (they still count for covers() and lost())."""
    global HOUSEHOLD
    keys = tuple(dict.fromkeys(k for k in (lang_key(c) for c in codes) if k not in ("", "und")))
    if keys:
        HOUSEHOLD = keys
    return tuple(k for k in HOUSEHOLD if k not in LADDER_LANGUAGES)


def covers(streams: Streams, original_language: str | None) -> list[str]:
    """Household languages the file serves, in HOUSEHOLD order. A language is served
    by an audio or a subtitle track in it; a lone undefined audio track is the
    original audio, as in measure."""
    orig = lang_key(original_language)
    audio = streams.audio
    only_und = len(audio) == 1 and audio[0] == "und"
    out = []
    for lang in HOUSEHOLD:
        if lang in audio or lang in streams.subs or (only_und and orig == lang):
            out.append(lang)
    return out


def lost(current: Streams, candidate: Streams, original_language: str | None) -> list[str]:
    """Household languages the current file serves and the candidate would not."""
    keep = covers(candidate, original_language)
    return [x for x in covers(current, original_language) if x not in keep]


# Custom format names deploy.sh creates (must match).
CF_MULTI = "Multi"
CF_VO = "VO"
CF_VF_ORIGINAL = "VF Original"
CF_EN_SUBS = "English Subs"
CF_FR_SUBS = "French Subs"
CF_STREAMING = "Streaming WEB"


def promise(custom_formats: list[str], original_language: str | None) -> int:
    """Tier a release title promises, from the custom formats the app matched on it."""
    cf = set(custom_formats)
    ladder = ladder_of(original_language)
    fr_sub = CF_FR_SUBS in cf
    if ladder == "french":
        fr_audio = bool(cf & {CF_VO, CF_VF_ORIGINAL, CF_MULTI})
        en = bool(cf & {CF_EN_SUBS, CF_STREAMING})
        return rank("french", fr_audio, fr_audio, en, fr_sub)
    original = bool(cf & {CF_VO, CF_MULTI})
    # English subs are required on this ladder and rarely in titles: assumed
    return rank("standard", original, CF_MULTI in cf, True, fr_sub)


def label(tier: int | None) -> str:
    if tier is None:
        return "unknown"
    return "below floor" if tier >= FLOOR else f"T{tier}"


# ---- dub availability: when no French dub exists, the ladder shifts up
DUB_YES, DUB_NONE, DUB_UNKNOWN = "yes", "none", "unknown"
MIN_EVIDENCE = 3  # matched releases needed before "no MULTi among them" means "no dub"
_UNMATCHED = re.compile(r"unable to match|unknown (movie|series|episode)|wrong (movie|series)", re.IGNORECASE)


_EN_DUB = re.compile(r"\b(dubbed|eng(lish)?[ ._-]?dub(bed)?|dual[ ._-]?audio|multi[ ._-]?audio)\b", re.IGNORECASE)


def _verdict(hits: int, matched: int) -> str:
    if hits:
        return DUB_YES
    return DUB_NONE if matched >= MIN_EVIDENCE else DUB_UNKNOWN


def dub_evidence(releases: list[dict], original_language: str | None = None) -> dict:
    """From an indexer search of one item: does a French dub exist, and (original not
    English) an English dub? Only releases the app matched to the item count;
    rejections (size, seeders, quality...) do not matter: the question is whether
    a dub exists at all."""
    matched = [r for r in releases if not any(_UNMATCHED.search(x) for x in (r.get("rejections") or []))]
    multi = sum(1 for r in matched if CF_MULTI in {c.get("name") for c in r.get("customFormats") or []})
    out = {"fr": _verdict(multi, len(matched)), "releases": len(matched), "multi": multi, "en": None}
    if lang_key(original_language) not in ("english", "french", "und", ""):
        out["en"] = _verdict(sum(1 for r in matched if _EN_DUB.search(r.get("title") or "")), len(matched))
    return out


def french_dub(title: dict) -> str:
    """Whether a French dub exists for a title (grab): what an administrator marked (titles.french_dub: 'none' or
    'exists') wins over what the searches saw (titles.french_dub_seen: 'yes' or 'none')."""
    mark = title.get("french_dub")
    if mark in ("none", "exists"):
        return DUB_NONE if mark == "none" else DUB_YES
    return title.get("french_dub_seen") or DUB_UNKNOWN


def effective_of(tier: int | None, title: dict) -> int | None:
    """The tier relative to what exists for this title (see effective)."""
    return effective(tier, ladder_of(title.get("original_language")), french_dub(title))


def effective(tier: int | None, ladder: str, dub: str | None) -> int | None:
    """Tier relative to what exists: without any French dub, the two French-audio
    tiers are out of reach, so T3/T4/T5 count as T1/T2/T3 (standard ladder)."""
    if tier is None or ladder != "standard" or dub != DUB_NONE or tier not in (3, 4, LAST):
        return tier
    return tier - 2
