"""Release titles: what a title says about the episode, the video and the languages.
Pure functions, no I/O."""
from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass, field

# language classes of a title, from what it promises
MULTI, VF, VOSTFR, PLAIN = "multi", "vf", "vostfr", "plain"

_SEP = re.compile(r"[._\s]+")
_EPISODE = re.compile(r"\bS(\d{1,2})[ ._-]?E(\d{1,3})((?:[ ._-]?-?E\d{1,3})*)\b", re.IGNORECASE)
_CROSS = re.compile(r"\b(\d{1,2})x(\d{2,3})\b", re.IGNORECASE)
_SEASON = re.compile(r"\b(?:S(\d{1,2})|Season[ ._-]?(\d{1,2})|Saison[ ._-]?(\d{1,2}))\b(?![ ._-]?E\d)", re.IGNORECASE)
_COMPLETE = re.compile(r"\b(complete|integrale|intégrale)\b", re.IGNORECASE)
_YEAR = re.compile(r"(?<![0-9])((?:19|20)\d\d)(?![0-9p])")
_RESOLUTION = re.compile(r"\b(2160p|4k|uhd|1080[pi]|720p|576p|480p)\b", re.IGNORECASE)
_SOURCES = [
    ("remux", re.compile(r"\bremux\b", re.IGNORECASE)),
    ("bluray", re.compile(r"\b(blu[ ._-]?ray|bdrip|brrip|bdremux|bd)\b", re.IGNORECASE)),
    ("webdl", re.compile(r"\b(web[ ._-]?dl|webdl)\b", re.IGNORECASE)),
    ("webrip", re.compile(r"\bweb[ ._-]?rip\b", re.IGNORECASE)),
    ("web", re.compile(r"\bweb\b", re.IGNORECASE)),
    ("hdtv", re.compile(r"\b(hdtv|tvrip|hdtvrip)\b", re.IGNORECASE)),
    ("dvd", re.compile(r"\b(dvdrip|dvd)\b", re.IGNORECASE)),
]
# short tags only in their usual case ("It", "Max" and "Cr" are words too)
_SERVICE = re.compile(r"\b(?:(?i:NF|AMZN|DSNP|ATVP|HMAX|HULU|PCOK|PMTP|SKST|CANALP|MYCANAL)|MAX|CR|iT|ADN)\b")
_BAD = re.compile(r"\b(cam|camrip|hdcam|ts|telesync|hdts|tc|telecine|3d|sbs|hsbs)\b", re.IGNORECASE)
_GROUP = re.compile(r"-([A-Za-z0-9][A-Za-z0-9_.]{1,30}?)(?:\[[^\]]*\])?(?:\.(?:mkv|mp4|avi|torrent))?\s*$")

_LANG_TAGS = {
    MULTI: re.compile(r"\b(multi(?:[ ._-]?(?:vff|vfq|vfi|vf2|truefrench))?|dual)\b", re.IGNORECASE),
    VF: re.compile(r"\b(vff|vfq|vfi|vf2|vf|truefrench|french|fr)\b", re.IGNORECASE),
    VOSTFR: re.compile(r"\b(vostfr|subfrench|stfr|vost)\b", re.IGNORECASE),
}
_DUBBED = re.compile(r"\b(dubbed|dub|eng(?:lish)?[ ._-]?dub(?:bed)?)\b", re.IGNORECASE)
_AUDIO_DESC = re.compile(r"\bAD\b")
# Language words in titles (the French scene's are lang_class). Short codes that are also words (nor, dan, fin, esp)
# are left out: a false language only moves a prior, which NFOs, probes and measured files correct.
_LANG_WORDS = {
    "english": r"english|eng", "german": r"german|deutsch|ger", "italian": r"italian|italiano|ita",
    "spanish": r"spanish|castellano|espanol|latino|spa", "swedish": r"swedish|swe", "norwegian": r"norwegian",
    "danish": r"danish", "finnish": r"finnish", "dutch": r"dutch|flemish", "polish": r"polish",
    "portuguese": r"portuguese|ptbr|pt[ ._-]br", "russian": r"russian|rus", "japanese": r"japanese|jpn",
    "korean": r"korean|kor", "chinese": r"chinese|mandarin|cantonese|chs|cht", "hindi": r"hindi",
    "turkish": r"turkish", "arabic": r"arabic", "hebrew": r"hebrew", "czech": r"czech", "hungarian": r"hungarian",
    "ukrainian": r"ukrainian", "icelandic": r"icelandic", "romanian": r"romanian", "thai": r"thai",
    "telugu": r"telugu", "tamil": r"tamil", "bengali": r"bengali", "greek": r"greek", "vietnamese": r"vietnamese",
    "indonesian": r"indonesian|indonesia|indo", "persian": r"persian|farsi",
}  # every language of tiers.LANG_CODES but French (MULTi, VF, VOSTFR say it), so any ladder's languages are read
_NORDIC = ("swedish", "norwegian", "danish", "finnish")
_AUDIO_WORDS = {k: re.compile(rf"\b({v})(?![ ._-]?subs?\b)\b", re.IGNORECASE) for k, v in _LANG_WORDS.items()}
_SUB_WORDS = {k: re.compile(rf"\b({v})[ ._-]?(subs?|subtitles?|subbed)\b|\bsubs?[ ._-]?({v})\b", re.IGNORECASE)
              for k, v in _LANG_WORDS.items()}
_ENG_SUBS = re.compile(r"\b(eng(?:lish)?[ ._-]?subs?|subs?[ ._-]?eng(?:lish)?|multisubs?|multi[ ._-]?subs?)\b", re.IGNORECASE)


@dataclass
class Release:
    """A release title, read."""
    raw: str
    name: str                     # the title part, cleaned ("a couple of lies")
    alt_names: list[str] = field(default_factory=list)  # names in parentheses ("trouble echange")
    year: int | None = None
    season: int | None = None
    episodes: list[int] = field(default_factory=list)  # empty with a season: a season pack
    complete: bool = False        # "COMPLETE" / "Intégrale": every season
    resolution: int | None = None  # 2160, 1080, 720, 480
    source: str | None = None     # remux, bluray, webdl, webrip, web, hdtv, dvd
    service: str | None = None    # NF, AMZN…
    group: str | None = None
    lang_class: str = PLAIN       # multi, vf, vostfr, plain
    dubbed: bool = False          # DUBBED / DUAL: an English dub is likely
    eng_subs: bool = False        # the title promises English subtitles
    audio_languages: list[str] = field(default_factory=list)  # languages the title names as audio (not French)
    sub_languages: list[str] = field(default_factory=list)    # ... and as subtitles
    audio_description: bool = False
    bad: bool = False             # cam, telesync, 3D

    @property
    def pack(self) -> bool:
        return self.season is not None and not self.episodes

    @property
    def several(self) -> bool:
        """Holds more than one episode: a season pack, or a multi-episode file (S01E01E02)."""
        return self.pack or len(self.episodes) > 1

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if k != "raw"}


def norm(text: str | None) -> str:
    """Lower case, no accents, words separated by one space: for comparing titles."""
    t = unicodedata.normalize("NFKD", text or "")
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    t = t.replace("&", " and ").replace("'", "").replace("’", "")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", t).split())


def parse(title: str) -> Release:
    # PublicTracker's titles reach Prowlarr with HTML entities ("90 Day Fianc&eacute; 2014 S06"), read as words
    raw = html.unescape(title).strip()
    alts = [norm(x) for x in re.findall(r"\(([^()]*[A-Za-z][^()]*)\)", raw) if not _YEAR.fullmatch(x.strip())]
    body = re.sub(r"\(([^()]*[A-Za-z][^()]*)\)", " ", raw)  # alternative titles in parentheses
    body = re.sub(r"\.(mkv|mp4|avi|torrent)$", "", body, flags=re.IGNORECASE)
    spaced = _SEP.sub(" ", body)
    r = Release(raw=raw, name="", alt_names=[a for a in alts if a])

    cut = len(spaced)
    m = _EPISODE.search(spaced)
    if m:
        r.season = int(m.group(1))
        first = int(m.group(2))
        more = [int(x) for x in re.findall(r"E(\d{1,3})", m.group(3) or "", re.IGNORECASE)]
        r.episodes = list(range(first, more[-1] + 1)) if more and more[-1] > first else [first]
        cut = min(cut, m.start())
    else:
        m = _CROSS.search(spaced)
        if m:
            r.season, r.episodes = int(m.group(1)), [int(m.group(2))]
            cut = min(cut, m.start())
        else:
            m = _SEASON.search(spaced)
            if m:
                r.season = int(next(g for g in m.groups() if g))
                cut = min(cut, m.start())
    if _COMPLETE.search(spaced):
        r.complete = True
    years = list(_YEAR.finditer(spaced))
    # the year after the title (a title can itself start with a number: "1917", "2012")
    year = next((y for y in years if y.start() > 0), None)
    if year:
        r.year = int(year.group(1))
        cut = min(cut, year.start())
    m = _RESOLUTION.search(spaced)
    if m:
        v = m.group(1).lower()
        r.resolution = 2160 if v in ("2160p", "4k", "uhd") else int(v[:-1])
        cut = min(cut, m.start())
    for name, rx in _SOURCES:
        m = rx.search(spaced)
        if m:
            r.source = name
            cut = min(cut, m.start())
            break
    m = _SERVICE.search(spaced)
    if m:
        r.service = m.group(0).upper()
    m = _GROUP.search(body.strip())
    if m:
        r.group = m.group(1)
    lower_tags = spaced
    for cls in (MULTI, VOSTFR, VF):
        m = _LANG_TAGS[cls].search(lower_tags)
        if m:
            r.lang_class = cls
            cut = min(cut, m.start())
            break
    r.dubbed = bool(_DUBBED.search(spaced)) or bool(re.search(r"\bdual\b", spaced, re.IGNORECASE))
    r.eng_subs = bool(_ENG_SUBS.search(spaced))
    tags = spaced[cut:]  # after the title: "The German" is a name, not a language
    r.sub_languages = [k for k, rx in _SUB_WORDS.items() if rx.search(tags)]
    r.audio_languages = [k for k, rx in _AUDIO_WORDS.items() if rx.search(tags) and k not in r.sub_languages]
    if re.search(r"\bnordic\b", tags, re.IGNORECASE):
        r.audio_languages += [k for k in _NORDIC if k not in r.audio_languages]
    r.audio_description = bool(_AUDIO_DESC.search(spaced))
    r.bad = bool(_BAD.search(spaced))
    r.name = norm(spaced[:cut])
    return r


def matches(r: Release, names: list[str], year: int | None = None) -> bool:
    """Whether the release is for a title known by these names (and, for a movie, that year ±1)."""
    wanted = {norm(n) for n in names if n}
    if not ({r.name, *r.alt_names} & wanted):
        return False
    return year is None or r.year is None or abs(r.year - year) <= 1


def file_is_episode(path: str, season: int | None, episode: int) -> bool:
    """Whether a file of a torrent, by its name, is that episode (a name without a season counts for any)."""
    r = parse(path.rsplit("/", 1)[-1])
    return r.season in (None, season) and episode in r.episodes


def covers_episode(r: Release, season: int, episode: int | None) -> bool:
    """Whether the release holds that episode (a season pack holds all of its season)."""
    if r.complete and r.season is None:
        return True
    if r.season != season:
        return False
    return episode is None or not r.episodes or episode in r.episodes
