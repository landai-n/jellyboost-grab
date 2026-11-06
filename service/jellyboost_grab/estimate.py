"""What a release probably holds, before downloading it, and the tier that makes.

The features that decide a tier come from the ladder (tiers.set_ladder): the original audio, audio in each
dub language and in the first subtitle language, subtitles in each subtitle language. With the default
lists, five: original audio, French audio, English audio, English subtitles, French subtitles. Each gets a
probability:

1. a default from the title's language class (MULTi, VF, VOSTFR or nothing);
2. shrunk toward what files of the same kind held when we measured them (same group
   and class, same group, same service and class, same class): the priors;
3. replaced by what the release itself shows: subtitle files in its torrent, or its
   NFO (then nearly certain).

The expected tier is the tier averaged over every combination. Pure functions, no I/O.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field

from . import tiers

from .release import MULTI, PLAIN, VF, VOSTFR, Release



def code(lang: str) -> str:
    """The short name of a language in feature names: 'fr' for french, as before the lists."""
    return next((c for c in sorted(tiers.LANG_CODES.get(lang, ())) if len(c) == 2), lang[:3])


def audio_feature(lang: str) -> str:
    return f"{code(lang)}_audio"


def subs_feature(lang: str) -> str:
    return f"{code(lang)}_subs"


def audio_languages() -> tuple[str, ...]:
    """Languages whose audio the ladder looks at: the dub languages and the first subtitle language (LAST)."""
    return tuple(dict.fromkeys(tiers.DUBS + tiers.SUBS[:1]))


def feature_names() -> tuple[str, ...]:
    """With the default lists: orig, fr_audio, en_audio, en_subs, fr_subs."""
    return ("orig",) + tuple(audio_feature(x) for x in audio_languages()) + tuple(subs_feature(x) for x in tiers.SUBS)


SHRINK = 2.0      # how many files the default is worth when the priors update it
CERTAIN = 0.99
GROUNDED_FILES = 3  # measured files of the same group before its history counts


def features(streams: tiers.Streams, original_language: str | None) -> dict[str, bool]:
    """The features of a measured file."""
    orig = tiers.lang_key(original_language)
    audio = streams.audio
    only_und = len(audio) == 1 and audio[0] == "und"
    has_orig = only_und or (orig not in ("", "und") and orig in audio) or (orig in ("", "und") and bool(audio))
    out = {"orig": has_orig}
    for lang in audio_languages():
        out[audio_feature(lang)] = lang in audio or (orig == lang and only_und)
    for lang in tiers.SUBS:
        out[subs_feature(lang)] = lang in streams.subs
    return out


def defaults(r: Release, original_language: str | None) -> dict[str, float]:
    """What the title alone suggests."""
    orig = tiers.lang_key(original_language)
    cls = r.lang_class
    p = {
        MULTI: {"orig": 0.92, "fr_audio": 0.95, "en_audio": 0.15, "en_subs": 0.35, "fr_subs": 0.7},
        VF: {"orig": 0.08, "fr_audio": 0.97, "en_audio": 0.05, "en_subs": 0.15, "fr_subs": 0.5},
        VOSTFR: {"orig": 0.95, "fr_audio": 0.03, "en_audio": 0.05, "en_subs": 0.1, "fr_subs": 0.97},
        PLAIN: {"orig": 0.9, "fr_audio": 0.05, "en_audio": 0.2, "en_subs": 0.6, "fr_subs": 0.3},
    }[cls].copy()
    for lang in audio_languages():  # beyond French and English: what the title names, else rare
        f = audio_feature(lang)
        if f not in p:
            p[f] = 0.9 if lang in r.audio_languages else 0.1 if cls == MULTI else 0.03
    for lang in tiers.SUBS:
        f = subs_feature(lang)
        if f not in p:
            p[f] = 0.85 if lang in r.sub_languages else 0.25 if cls == MULTI else 0.15
    if r.dubbed:
        p["en_audio"] = max(p["en_audio"], 0.85)
    if r.eng_subs:
        p["en_subs"] = 0.9
    if orig == "french":
        p["orig"] = p["fr_audio"] = 0.97 if cls in (MULTI, VF, PLAIN) else 0.5
    elif orig in ("", "und"):
        p["orig"] = 0.99
    elif orig in audio_languages():  # the original audio is that language's audio: one track
        p[audio_feature(orig)] = p["orig"]
    names = set(feature_names())
    return {k: v for k, v in p.items() if k in names}


@dataclass
class Prior:
    """One measured file, reduced to what the priors need."""
    group: str | None
    lang_class: str
    service: str | None
    indexer: str | None
    feats: dict[str, bool]
    title: str | None = None      # the title part of its release name (release.norm), when known


def _levels(r: Release, indexer: str | None) -> list:
    """From the most general to the most specific."""
    g = (r.group or "").lower() or None
    return [
        ("class", lambda p: p.lang_class == r.lang_class),
        ("service+class", (lambda p: p.service == r.service and p.lang_class == r.lang_class) if r.service else None),
        ("group", (lambda p: (p.group or "").lower() == g) if g else None),
        ("group+class", (lambda p: (p.group or "").lower() == g and p.lang_class == r.lang_class) if g else None),
        ("group+class+indexer", (lambda p: (p.group or "").lower() == g and p.lang_class == r.lang_class
                                 and p.indexer == indexer) if g and indexer else None),
        # the same group's release of the same title: the other episodes of a pack, an earlier copy
        ("title+group", (lambda p: p.title == r.name and (p.group or "").lower() == g
                         and p.lang_class == r.lang_class) if g and r.name else None),
    ]


@dataclass
class Estimate:
    p: dict[str, float]
    expected_tier: float
    likely_tier: int              # the most probable tier
    p_all: float                  # probability that both household languages are served
    source: str                   # nfo, files, prior, title
    evidence: dict = field(default_factory=dict)  # files behind each prior level
    title_tier: float | None = None  # the expected tier from the title alone, before any prior

    @property
    def ranking_tier(self) -> float:
        """The expected tier used to rank: an estimate that isn't grounded can't look better than its title alone
        promises (a class average may make it look worse, never better)."""
        if self.grounded or self.title_tier is None:
            return self.expected_tier
        return max(self.expected_tier, self.title_tier)

    @property
    def grounded(self) -> bool:
        """Whether the estimate rests on this release itself (NFO, probe), on a measured file of the same title from the
        same group (another episode of the pack, an earlier copy), or on at least 3 measured files of its group.
        A class average ("MULTi files usually…") is not enough: that's how BYOR's missing English subtitles slipped by."""
        if self.source in ("nfo", "probe", "file"):
            return True
        if self.evidence.get("title+group", 0) >= 1:
            return True
        return any(n >= GROUNDED_FILES for k, n in self.evidence.items() if k.startswith("group"))

    def to_dict(self) -> dict:
        return {"grounded": self.grounded, "rankingTier": round(self.ranking_tier, 2), "p": {k: round(v, 3) for k, v in self.p.items()}, "expectedTier": round(self.expected_tier, 2),
                "likelyTier": self.likely_tier, "likelyLabel": tiers.label(self.likely_tier),
                "pAll": round(self.p_all, 3), "source": self.source, "evidence": self.evidence}


def estimate(r: Release, original_language: str | None, priors: list[Prior] = (), indexer: str | None = None,
             file_subs: list[str] = (), nfo: tiers.Streams | None = None) -> Estimate:
    p = defaults(r, original_language)
    title_tier = _expect(dict(p), original_language, "title", {}).expected_tier
    source = "title"
    evidence = {}
    for name, keep in _levels(r, indexer):
        if keep is None:
            continue
        rows = [x for x in priors if keep(x)]
        if not rows:
            continue
        evidence[name] = len(rows)
        for f in feature_names():
            k = sum(1 for x in rows if x.feats.get(f))
            p[f] = (k + SHRINK * p[f]) / (len(rows) + SHRINK)
        if name.startswith("group"):
            source = "prior"
    for lang in file_subs:
        if lang in tiers.SUBS:
            p[subs_feature(lang)] = CERTAIN
            source = "files"
    if nfo is not None:
        seen = features(nfo, original_language)
        p = {f: CERTAIN if seen[f] else 1 - CERTAIN for f in feature_names()}
        source = "nfo"
    out = _expect(p, original_language, source, evidence)
    out.title_tier = title_tier
    return out


def from_streams(streams: tiers.Streams, original_language: str | None, source: str) -> Estimate:
    """A certain estimate: the streams are known (a probe, or the file itself)."""
    seen = features(streams, original_language)
    return _expect({f: 1.0 if seen[f] else 0.0 for f in feature_names()}, original_language, source, {})


def _expect(p: dict[str, float], original_language: str | None, source: str, evidence: dict) -> Estimate:
    orig = tiers.lang_key(original_language)
    names = feature_names()
    tied = audio_feature(orig) if orig in audio_languages() else None  # the original audio is that language's
    langs = {audio_feature(x): x for x in audio_languages()}
    subs = {subs_feature(x): x for x in tiers.SUBS}
    total = 0.0
    p_all = 0.0
    by_tier: dict[int, float] = {}
    for combo in itertools.product((True, False), repeat=len(names)):
        f = dict(zip(names, combo))
        if tied and f["orig"] != f[tied]:
            continue
        weight = 1.0
        for name, on in f.items():
            if name == tied:
                continue  # tied to "orig", counted there
            weight *= p[name] if on else 1 - p[name]
        if weight == 0:
            continue
        audio = [orig if orig not in ("", "und") else "und"] if f["orig"] else []
        audio += [lang for name, lang in langs.items() if f[name] and lang not in audio]
        streams = tiers.Streams(audio=audio, subs=[lang for name, lang in subs.items() if f[name]])
        tier = tiers.measure(streams, original_language).tier
        total += weight * tier
        by_tier[tier] = by_tier.get(tier, 0.0) + weight
        if len(tiers.covers(streams, original_language)) == len(tiers.HOUSEHOLD):
            p_all += weight
    mass = sum(by_tier.values()) or 1.0
    likely = max(by_tier, key=lambda t: (by_tier[t], -t)) if by_tier else tiers.FLOOR
    return Estimate(p, total / mass, likely, p_all / mass, source, evidence)
