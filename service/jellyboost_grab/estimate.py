"""What a release probably holds, before downloading it, and the tier that makes.

Five features decide a tier: original audio, French audio, English audio, English
subtitles, French subtitles. Each gets a probability:

1. a default from the title's language class (MULTi, VF, VOSTFR or nothing);
2. shrunk toward what files of the same kind held when we measured them (same group
   and class, same group, same service and class, same class): the priors;
3. replaced by what the release itself shows: subtitle files in its torrent, or its
   NFO (then nearly certain).

The expected tier is the tier averaged over the 32 combinations. Pure functions, no I/O.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field

from . import tiers

from .release import MULTI, PLAIN, VF, VOSTFR, Release

FEATURES = ("orig", "fr_audio", "en_audio", "en_subs", "fr_subs")
SHRINK = 2.0      # how many files the default is worth when the priors update it
CERTAIN = 0.99
GROUNDED_FILES = 3  # measured files of the same group before its history counts


def features(streams: tiers.Streams, original_language: str | None) -> dict[str, bool]:
    """The five features of a measured file."""
    orig = tiers.lang_key(original_language)
    audio = streams.audio
    only_und = len(audio) == 1 and audio[0] == "und"
    has_orig = only_und or (orig not in ("", "und") and orig in audio) or (orig in ("", "und") and bool(audio))
    return {
        "orig": has_orig,
        "fr_audio": "french" in audio or (orig == "french" and only_und),
        "en_audio": "english" in audio or (orig == "english" and only_und),
        "en_subs": "english" in streams.subs,
        "fr_subs": "french" in streams.subs,
    }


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
    if r.dubbed:
        p["en_audio"] = max(p["en_audio"], 0.85)
    if r.eng_subs:
        p["en_subs"] = 0.9
    if orig == "french":
        p["orig"] = p["fr_audio"] = 0.97 if cls in (MULTI, VF, PLAIN) else 0.5
    elif orig == "english":
        p["en_audio"] = p["orig"]
    elif orig in ("", "und"):
        p["orig"] = 0.99
    return p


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
        for f in FEATURES:
            k = sum(1 for x in rows if x.feats[f])
            p[f] = (k + SHRINK * p[f]) / (len(rows) + SHRINK)
        if name.startswith("group"):
            source = "prior"
    for lang in file_subs:
        if lang == "english":
            p["en_subs"] = CERTAIN
            source = "files"
        elif lang == "french":
            p["fr_subs"] = CERTAIN
            source = "files"
    if nfo is not None:
        seen = features(nfo, original_language)
        p = {f: CERTAIN if seen[f] else 1 - CERTAIN for f in FEATURES}
        source = "nfo"
    out = _expect(p, original_language, source, evidence)
    out.title_tier = title_tier
    return out


def from_streams(streams: tiers.Streams, original_language: str | None, source: str) -> Estimate:
    """A certain estimate: the streams are known (a probe, or the file itself)."""
    seen = features(streams, original_language)
    return _expect({f: 1.0 if seen[f] else 0.0 for f in FEATURES}, original_language, source, {})


def _expect(p: dict[str, float], original_language: str | None, source: str, evidence: dict) -> Estimate:
    orig = tiers.lang_key(original_language)
    total = 0.0
    p_all = 0.0
    by_tier: dict[int, float] = {}
    for combo in itertools.product((True, False), repeat=len(FEATURES)):
        f = dict(zip(FEATURES, combo))
        # the original audio is the French or the English audio when that is the original language
        if orig == "french" and f["orig"] != f["fr_audio"]:
            continue
        if orig == "english" and f["orig"] != f["en_audio"]:
            continue
        weight = 1.0
        for name, on in f.items():
            if orig == "french" and name == "fr_audio" or orig == "english" and name == "en_audio":
                continue  # tied to "orig", counted there
            weight *= p[name] if on else 1 - p[name]
        if weight == 0:
            continue
        audio = []
        if f["orig"]:
            audio.append(orig if orig not in ("", "und") else "und")
        if f["fr_audio"] and "french" not in audio:
            audio.append("french")
        if f["en_audio"] and "english" not in audio:
            audio.append("english")
        subs = (["english"] if f["en_subs"] else []) + (["french"] if f["fr_subs"] else [])
        streams = tiers.Streams(audio=audio, subs=subs)
        tier = tiers.measure(streams, original_language).tier
        total += weight * tier
        by_tier[tier] = by_tier.get(tier, 0.0) + weight
        # TODO: tiers.HOUSEHOLD is fixed (french, english); take the household from Jellyboost's Languages endpoint.
        if len(tiers.covers(streams, original_language)) == len(tiers.HOUSEHOLD):
            p_all += weight
    mass = sum(by_tier.values()) or 1.0
    likely = max(by_tier, key=lambda t: (by_tier[t], -t)) if by_tier else tiers.FLOOR
    return Estimate(p, total / mass, likely, p_all / mass, source, evidence)
