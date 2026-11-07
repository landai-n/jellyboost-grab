# Copied from arr-releases on 2026-11-05.
"""Release tiers: what a file actually has (measured) and what a release title
promises (promised). Pure functions, no I/O.

Tiers are integers, lower is better. The ladder is built from two ordered lists set on the dashboard
(Conf.dub_languages, Conf.sub_languages; set_ladder):

  required   the original audio and subtitles in the first subtitle language; a title whose original
             language is a dub language only needs its audio
  wants      in order: audio in each dub language (but the original's), then subtitles in each other
             subtitle language (all of them for a title in a dub language)
  tier       1 + the missing wants read as a binary number, the first want weighing most: with k wants,
             tiers 1..2^k; LAST (2^k + 1): audio in the first subtitle language without the required
             subtitles; FLOOR (2^k + 2): below the ladder

With the defaults (dub: French; subtitles: English, French), as before:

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

When no dub exists in a dub language (see french_dub / dub_state), its wants count as met: effective_of.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

FLOOR = 6
LAST = 5  # standard ladder: audio in the first subtitle language without its subtitles
BEST = 1
DUBS: tuple[str, ...] = ("french",)             # audio wanted in these (set_ladder)
SUBS: tuple[str, ...] = ("english", "french")   # subtitles wanted in these; the first one is required
MAX_LANGUAGES = 6  # dub + subtitle languages: up to 32 tiers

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


def file_code(lang: str) -> str:
    """The code a subtitle file is named with (<name>.fr.srt): the 2-letter one, else a 3-letter one."""
    codes = sorted(LANG_CODES.get(lang_key(lang), {lang}), key=lambda c: (len(c), c))
    return next((c for c in codes if len(c) == 2), codes[0])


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
    tier: int                 # 1..2^k, LAST or FLOOR
    ladder: str               # "standard", or the dub language the title is in
    original: bool            # has the original audio
    have: dict[str, bool] = field(default_factory=dict)  # each want ("audio:french", "subs:english") -> present

    @property
    def floor(self) -> bool:
        return self.tier >= FLOOR

    @property
    def fr_audio(self) -> bool:
        return self.have.get("audio:french", self.ladder == "french" and self.original)

    def to_dict(self) -> dict:
        return {"tier": self.tier, "ladder": self.ladder, "original": self.original, "have": self.have}


@dataclass(frozen=True)
class Ladder:
    dubs: tuple[str, ...]
    subs: tuple[str, ...]

    @property
    def last(self) -> int:
        return 2 ** (len(self.dubs) + len(self.subs) - 1) + 1

    @property
    def floor(self) -> int:
        return self.last + 1


def make_ladder(dubs, subs) -> Ladder:
    """The ladder from the dashboard's two lists (language names or codes, or comma-separated texts). Raises
    ValueError for an empty subtitle list, an unknown language or too many languages."""
    d, s = _languages(dubs), _languages(subs)
    if not s:
        raise ValueError("at least one subtitle language is needed")
    if len(d) + len(s) > MAX_LANGUAGES:
        raise ValueError(f"at most {MAX_LANGUAGES} dub and subtitle languages together")
    return Ladder(d, s)


def current_ladder() -> Ladder:
    return Ladder(DUBS, SUBS)


def set_ladder(dubs, subs) -> bool:
    """Makes the ladder the current one; returns whether it changed."""
    global DUBS, SUBS, LAST, FLOOR, HOUSEHOLD
    lad = make_ladder(dubs, subs)
    changed = lad != current_ladder()
    DUBS, SUBS, LAST, FLOOR = lad.dubs, lad.subs, lad.last, lad.floor
    HOUSEHOLD = tuple(dict.fromkeys(lad.dubs + lad.subs))
    return changed


def _languages(names) -> tuple[str, ...]:
    if isinstance(names, str):
        names = [x for x in names.split(",")]
    out = []
    for n in names:
        if not str(n).strip():
            continue
        key = lang_key(str(n))
        if key not in LANG_CODES or key in ("spanish (latino)", "portuguese (brazil)"):
            raise ValueError(f"unknown language {str(n).strip()!r}")
        out.append(key)
    return tuple(dict.fromkeys(out))


def describe(ladder: Ladder | None = None) -> list[dict]:
    """The tiers of a film whose original language is not a dub language, for the dashboard: what each needs."""
    lad = ladder or current_ladder()
    wants = wants_of("", lad)
    out = []
    for t in range(1, 2 ** len(wants) + 1):
        missing = t - 1
        have = [w for i, w in enumerate(wants) if not missing & (1 << (len(wants) - 1 - i))]
        out.append({"tier": t, "label": label_of(t, lad), "original": True,
                    "audio": [x for k, x in have if k == "audio"],
                    "subs": [lad.subs[0]] + [x for k, x in have if k == "subs"]})
    out.append({"tier": lad.last, "label": label_of(lad.last, lad), "original": False, "audio": [lad.subs[0]], "subs": []})
    return out


def label_of(tier: int, ladder: Ladder) -> str:
    return "below floor" if tier >= ladder.floor else f"T{tier}"


def ladder_of(original_language: str | None, ladder: Ladder | None = None) -> str:
    orig = lang_key(original_language)
    return orig if orig in (ladder or current_ladder()).dubs else "standard"


def wants_of(original_language: str | None, ladder: Ladder | None = None) -> list[tuple[str, str]]:
    """The wants, in order: ("audio", language) and ("subs", language)."""
    lad = ladder or current_ladder()
    orig = lang_key(original_language)
    dub_orig = orig in lad.dubs
    return [("audio", d) for d in lad.dubs if d != orig] + [("subs", s) for s in (lad.subs if dub_orig else lad.subs[1:])]


def _encode(have: list[bool]) -> int:
    return 1 + sum((not h) << (len(have) - 1 - i) for i, h in enumerate(have))


def measure(streams: Streams, original_language: str | None, ladder: Ladder | None = None) -> Tier:
    """Tier of a file from its stream languages and the item's original language (on the current ladder, or on
    `ladder`: a preview)."""
    lad = ladder or current_ladder()
    orig = lang_key(original_language)
    audio = streams.audio
    only_und = len(audio) == 1 and audio[0] == "und"
    has_orig = bool(audio) if orig in ("", "und") else only_und or orig in audio

    def has_audio(lang: str) -> bool:  # a lone undefined track is the original audio
        return lang in audio or (only_und and orig == lang)

    wants = wants_of(orig, lad)
    have = {f"{kind}:{lang}": has_audio(lang) if kind == "audio" else lang in streams.subs for kind, lang in wants}
    dub_orig = orig in lad.dubs
    if has_orig and (dub_orig or lad.subs[0] in streams.subs):
        t = _encode(list(have.values()))
    elif not dub_orig and has_audio(lad.subs[0]):
        t = lad.last
    else:
        t = lad.floor
    return Tier(t, ladder_of(orig, lad), has_orig, have)


# ---- coverage: which household languages a file serves, whatever its tier
HOUSEHOLD = ("french", "english")  # the ladder's languages, dub languages first (set_ladder)


def beyond_ladder(codes: list[str]) -> tuple[str, ...]:
    """Languages of Jellyboost's household ('fr', 'en'...) the ladder does not rank: for a warning only, the
    dashboard's lists decide."""
    return tuple(k for k in dict.fromkeys(lang_key(c) for c in codes) if k not in ("", "und") and k not in HOUSEHOLD)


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


def label(tier: int | None) -> str:
    if tier is None:
        return "unknown"
    return "below floor" if tier >= FLOOR else f"T{tier}"


# ---- dub availability: when no dub exists in a dub language, its wants are out of reach
DUB_YES, DUB_NONE, DUB_UNKNOWN = "yes", "none", "unknown"


def dub_state(title: dict, lang: str) -> str:
    """Whether a dub in `lang` exists for a title: an administrator's mark ('none' | 'exists') wins over what the
    searches saw ('yes' | 'none'). titles.dubs: {language: {"mark": ..., "seen": ...}}."""
    d = (title.get("dubs") or {}).get(lang) or {}
    if d.get("mark") in ("none", "exists"):
        return DUB_NONE if d["mark"] == "none" else DUB_YES
    return d.get("seen") or DUB_UNKNOWN


def dubs_json(title: dict) -> list[dict]:
    """For the API: each dub language a title can lack (not its original language), in ladder order."""
    orig = lang_key(title.get("original_language"))
    out = []
    for lang in DUBS:
        if lang == orig:
            continue
        d = (title.get("dubs") or {}).get(lang) or {}
        out.append({"language": lang, "value": dub_state(title, lang), "mark": d.get("mark"), "seen": d.get("seen")})
    return out


def effective_of(tier: int | None, title: dict, ladder: Ladder | None = None) -> int | None:
    """The tier relative to what exists for this title: the wants for audio in a dub language that has no dub count
    as met (default ladder: without a French dub, T3/T4 count as T1/T2). LAST and FLOOR stay."""
    lad = ladder or current_ladder()
    if tier is None or not 1 <= tier < lad.last:
        return tier
    wants = wants_of(title.get("original_language"), lad)
    missing = tier - 1
    for i, (kind, lang) in enumerate(wants):
        if kind == "audio" and dub_state(title, lang) == DUB_NONE:
            missing &= ~(1 << (len(wants) - 1 - i))
    return 1 + missing
