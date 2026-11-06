"""Combination plans (DESIGN.md, "Combining releases to reach the required tier").

When the best single release falls short of tier 1, a plan keeps it as the base (its video) and takes the
missing tracks from donors: the original or a dubbed audio, English or French subtitles. A plan is only
recorded until the alignment checks have passed their measurements on our films (Conf.combine): nothing
is downloaded for it. Pure functions, no I/O.
"""
from __future__ import annotations

from . import estimate as est
from . import tiers
from .choose import Candidate
from .release import parse

TRACKS = ("orig", "fr_audio", "en_audio", "en_subs", "fr_subs")  # what a donor can give: all five features
LIKELY = 0.5        # a feature this probable counts as present
MAX_DONORS = 2      # each donor is a full download
MIN_GAIN = 0.5      # expected tiers a plan must win over its base
SOURCE_FAMILY = {"remux": "disc", "bluray": "disc", "dvd": "dvd", "webdl": "web", "webrip": "web", "web": "web",
                 "hdtv": "tv"}


def _family(c: Candidate) -> str | None:
    return SOURCE_FAMILY.get(c.release.source or "")


def same_cut(base: Candidate, donor: Candidate) -> str:
    """'likely' when both come from the same kind of source (two Blu-rays, two web releases): the same cut and
    speed, so the dub lines up with an offset. 'unknown' otherwise: a TV or DVD source may run at 25 fps or
    differ by scenes, which only the alignment check can tell."""
    a, b = _family(base), _family(donor)
    return "likely" if a and a == b else "unknown"


def _combined(p: dict[str, float], donors: list[tuple[Candidate, list[str]]]) -> dict[str, float]:
    out = dict(p)
    for d, tracks in donors:
        for t in tracks:
            out[t] = max(out[t], d.estimate.p[t])
    return out


def plan(base: Candidate, others: list[Candidate], original_language: str | None) -> dict | None:
    """The plan that takes `base` furthest toward tier 1 with at most MAX_DONORS donors from `others` (screened
    candidates of the same target), or None when base is already tier 1 or no donor wins MIN_GAIN expected tiers."""
    e = base.estimate
    if e is None or e.likely_tier == 1:
        return None
    orig = tiers.lang_key(original_language)
    missing = [t for t in TRACKS if e.p[t] < LIKELY]
    # the original audio of an English or French title is the English or French audio: one track, not two
    if orig == "english":
        missing = [t for t in missing if t != "en_audio"]
    elif orig == "french":
        missing = [t for t in missing if t != "fr_audio"]
    if not missing:
        return None
    pool = [c for c in others if c is not base and c.estimate is not None]
    donors: list[tuple[Candidate, list[str]]] = []
    p = dict(e.p)
    best = est._expect(p, original_language, e.source, {})
    while len(donors) < MAX_DONORS:
        step = None
        for c in pool:
            if any(c is d for d, _ in donors):
                continue
            tracks = [t for t in missing if c.estimate.p[t] >= LIKELY and c.estimate.p[t] > p[t]]
            if not tracks:
                continue
            got = est._expect(_combined(p, [(c, tracks)]), original_language, e.source, {})
            # the lowest expected tier, then a grounded donor, then the same cut, then the candidate order
            rank = (round(got.expected_tier, 2), not c.estimate.grounded, same_cut(base, c) != "likely")
            if step is None or rank < step[0]:
                step = (rank, c, tracks, got)
        if step is None or step[3].expected_tier >= best.expected_tier - 1e-9:
            break
        _, c, tracks, got = step
        donors.append((c, tracks))
        p = _combined(p, [(c, tracks)])
        best = got
        missing = [t for t in missing if p[t] < LIKELY]
        if not missing:
            break
    if not donors or e.expected_tier - best.expected_tier < MIN_GAIN:
        return None
    return {
        "base": {"key": base.key, "title": base.raw.get("title"), "likelyTier": e.likely_tier,
                 "expectedTier": round(e.expected_tier, 2)},
        "donors": [{"key": c.key, "title": c.raw.get("title"), "tracks": tracks,
                    "p": {t: round(c.estimate.p[t], 3) for t in tracks}, "grounded": c.estimate.grounded,
                    "sameCut": same_cut(base, c), "size": c.raw.get("size")} for c, tracks in donors],
        "likelyTier": best.likely_tier, "likelyLabel": tiers.label(best.likely_tier),
        "expectedTier": round(best.expected_tier, 2), "pAll": round(best.p_all, 3),
        "gain": round(e.expected_tier - best.expected_tier, 2),
        "carriedOut": False,
    }


# ---------------------------------------------------------------- dubs for the file in the library (carried out)
AUDIO_FEATURE = {"french": "fr_audio", "english": "en_audio"}  # else the original language: "orig"
MAX_DUB_DONORS = 3  # tried in order, one at a time


def _feature(lang: str, original_language: str | None) -> str:
    return "orig" if lang == tiers.lang_key(original_language) else AUDIO_FEATURE.get(lang, "")


def useful_audio(current: dict, original_language: str | None) -> list[tuple[str, int]]:
    """[(language, tier it reaches)]: the audio languages the file lacks whose addition lowers its tier, the original
    first, then French, then English."""
    cs = current.get("streams") or {}
    cur = tiers.Streams(audio=list(cs.get("audio", [])), subs=list(cs.get("subs", [])))
    cur_tier = current.get("tier") or tiers.measure(cur, original_language).tier
    out = []
    for lang in dict.fromkeys([tiers.lang_key(original_language), "french", "english"]):
        if lang in ("", "und") or lang in cur.audio:
            continue
        tier = tiers.measure(tiers.Streams(audio=cur.audio + [lang], subs=cur.subs), original_language).tier
        if tier < cur_tier:
            out.append((lang, tier))
    return out


def dub_plan(current: dict, others: list[Candidate], original_language: str | None, private=lambda c: False) -> dict | None:
    """Donors of one missing audio track for the file in the library (`current`: a files row with streams, tier and
    scene_name): the candidates that likely carry an audio language the file lacks, when adding it lowers the tier.
    Best first: the tier it reaches, a checked estimate, the same kind of source as the file, then the smaller
    download. The caller leaves private trackers' releases out. None when no audio track would help."""
    cs = current.get("streams") or {}
    cur_tier = current.get("tier") or tiers.measure(tiers.Streams(audio=list(cs.get("audio", [])),
                                                                  subs=list(cs.get("subs", []))), original_language).tier
    wanted = useful_audio(current, original_language)
    if not wanted:
        return None
    base_family = SOURCE_FAMILY.get(parse(current.get("scene_name") or "").source or "")
    rows = []
    for c in others:
        if c.estimate is None:  # `others` were screened by the caller: "not better than" the file alone is fine here
            continue
        for lang, tier in wanted:
            feat = _feature(lang, original_language)
            p = c.estimate.p.get(feat, 0.0) if feat else 0.0
            if p < LIKELY:
                continue
            same = base_family is not None and _family(c) == base_family
            rank = (tier, not c.estimate.grounded, not same, private(c), -round(p, 1), c.raw.get("size") or 0)
            rows.append((rank, c, lang, tier, p, same))
    if not rows:
        return None
    rows.sort(key=lambda r: r[0])
    seen, donors = set(), []
    for _, c, lang, tier, p, same in rows:
        if c.key in seen:
            continue
        seen.add(c.key)
        donors.append({"key": c.key, "title": c.raw.get("title"), "language": lang, "reachesTier": tier,
                       "reachesLabel": tiers.label(tier), "p": round(p, 3), "grounded": c.estimate.grounded,
                       "sameCut": "likely" if same else "unknown", "size": c.raw.get("size"), "raw": c.raw,
                       "files": c.files, "estimate": c.estimate.to_dict()})
        if len(donors) >= MAX_DUB_DONORS:
            break
    return {"currentFileId": current.get("id"), "currentTier": cur_tier, "donors": donors, "tried": []}
