"""Combination plans (DESIGN.md, "Combining releases to reach the required tier").

When the best single release falls short of tier 1, a plan keeps it as the base (its video) and takes the
missing tracks from donors: the original or a dubbed audio, subtitles (the ladder's languages, est.feature_names). A plan is only
recorded until the alignment checks have passed their measurements on our films (Conf.combine): nothing
is downloaded for it. Pure functions, no I/O.
"""
from __future__ import annotations

from . import estimate as est
from . import meta, tiers
from .choose import Candidate
from .release import file_is_episode, parse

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
            out[t] = max(out.get(t, 0.0), d.estimate.p.get(t, 0.0))
    return out


def plan(base: Candidate, others: list[Candidate], original_language: str | None) -> dict | None:
    """The plan that takes `base` furthest toward tier 1 with at most MAX_DONORS donors from `others` (screened
    candidates of the same target), or None when base is already tier 1 or no donor wins MIN_GAIN expected tiers."""
    e = base.estimate
    if e is None or e.likely_tier == 1:
        return None
    orig = tiers.lang_key(original_language)
    missing = [t for t in est.feature_names() if e.p.get(t, 0.0) < LIKELY]  # what a donor can give: every feature
    # the original audio of a title in a ladder language is that language's audio: one track, not two
    if orig in est.audio_languages():
        missing = [t for t in missing if t != est.audio_feature(orig)]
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
            tracks = [t for t in missing if c.estimate.p.get(t, 0.0) >= LIKELY and c.estimate.p.get(t, 0.0) > p.get(t, 0.0)]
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


# ---------------------------------------------------------------- tracks for the file in the library (carried out)
MAX_DUB_DONORS = 3  # tried in order, one at a time
AUDIO, SUBS = "audio", "subs"  # what a donor gives: an audio track (merged in) or a subtitle (a file next to the video)


def _feature(lang: str, original_language: str | None) -> str:
    if lang == tiers.lang_key(original_language):
        return "orig"
    return est.audio_feature(lang) if lang in est.audio_languages() else ""


def useful_audio(current: dict, original_language: str | None) -> list[tuple[str, int]]:
    """[(language, tier it reaches)]: the audio languages the file lacks whose addition lowers its tier, the original
    first, then the dub languages, then the first subtitle language's."""
    cs = current.get("streams") or {}
    cur = tiers.Streams(audio=list(cs.get("audio", [])), subs=list(cs.get("subs", [])))
    cur_tier = current.get("tier") or tiers.measure(cur, original_language).tier
    out = []
    for lang in dict.fromkeys([tiers.lang_key(original_language), *est.audio_languages()]):
        if lang in ("", "und") or lang in cur.audio:
            continue
        tier = tiers.measure(tiers.Streams(audio=cur.audio + [lang], subs=cur.subs), original_language).tier
        if tier < cur_tier:
            out.append((lang, tier))
    return out


def useful_subs(current: dict, original_language: str | None) -> list[tuple[str, int]]:
    """[(language, tier it reaches)]: the subtitle languages the file lacks whose addition lowers its tier, in the
    ladder's order."""
    cs = current.get("streams") or {}
    cur = tiers.Streams(audio=list(cs.get("audio", [])), subs=list(cs.get("subs", [])))
    cur_tier = current.get("tier") or tiers.measure(cur, original_language).tier
    out = []
    for lang in tiers.SUBS:
        if lang in cur.subs:
            continue
        tier = tiers.measure(tiers.Streams(audio=cur.audio, subs=cur.subs + [lang]), original_language).tier
        if tier < cur_tier:
            out.append((lang, tier))
    return out


def useful_tracks(current: dict, original_language: str | None, kinds=(AUDIO, SUBS)) -> list[tuple[str, str, int]]:
    """[(kind, language, tier it reaches)] of the tracks of `kinds` the file lacks whose addition lowers its tier."""
    out = [(AUDIO, lang, tier) for lang, tier in useful_audio(current, original_language)] if AUDIO in kinds else []
    if SUBS in kinds:
        out += [(SUBS, lang, tier) for lang, tier in useful_subs(current, original_language)]
    return out


def item_bytes(c: Candidate, season: int | None = None, episode: int | None = None,
               season_episodes: int | None = None) -> int:
    """What a donor costs: the bytes of the one file downloaded from it (a donor fetches only the item's video), not
    the torrent's. From its file list when read; else a season pack's size shared among its episodes."""
    size = int(c.raw.get("size") or 0)
    vids = meta.videos(c.files or [])
    if episode is not None:
        vids = [f for f in vids if file_is_episode(f["path"], season, episode)] or vids
    if vids:
        return max(int(f["size"]) for f in vids)
    shared = season_episodes if c.release.pack else len(c.release.episodes)
    return size // shared if c.release.several and shared else size


def dub_plan(current: dict, others: list[Candidate], original_language: str | None, private=lambda c: False,
             kinds=(AUDIO, SUBS), item: tuple[int | None, int | None, int | None] = (None, None, None)) -> dict | None:
    """Donors of one missing track for the file in the library (`current`: a files row with streams, tier and
    scene_name): the candidates that likely carry an audio or subtitle language (of `kinds`) the file lacks, when
    adding it lowers the tier. Best first: the tier it reaches, a checked estimate, the same kind of source as the
    file, then the smaller download (`item_bytes`: the item's file, `item` = season, episode, episodes in the
    season). The caller leaves private trackers' releases out. None when no track would help."""
    cs = current.get("streams") or {}
    cur_tier = current.get("tier") or tiers.measure(tiers.Streams(audio=list(cs.get("audio", [])),
                                                                  subs=list(cs.get("subs", []))), original_language).tier
    wanted = useful_tracks(current, original_language, kinds)
    if not wanted:
        return None
    base_family = SOURCE_FAMILY.get(parse(current.get("scene_name") or "").source or "")
    rows = []
    for c in others:
        if c.estimate is None:  # `others` were screened by the caller: "not better than" the file alone is fine here
            continue
        for kind, lang, tier in wanted:
            feat = _feature(lang, original_language) if kind == AUDIO else est.subs_feature(lang)
            p = c.estimate.p.get(feat, 0.0) if feat else 0.0
            if p < LIKELY:
                continue
            same = base_family is not None and _family(c) == base_family
            cost = item_bytes(c, *item)
            rank = (tier, not c.estimate.grounded, not same, private(c), -round(p, 1), cost)
            rows.append((rank, c, kind, lang, tier, p, same, cost))
    if not rows:
        return None
    rows.sort(key=lambda r: r[0])
    seen, donors = set(), []
    for _, c, kind, lang, tier, p, same, cost in rows:
        if c.key in seen:
            continue
        seen.add(c.key)
        donors.append({"key": c.key, "title": c.raw.get("title"), "track": kind, "language": lang, "reachesTier": tier,
                       "reachesLabel": tiers.label(tier), "p": round(p, 3), "grounded": c.estimate.grounded,
                       "sameCut": "likely" if same else "unknown", "size": c.raw.get("size"), "itemSize": cost, "raw": c.raw,
                       "files": c.files, "estimate": c.estimate.to_dict()})
        if len(donors) >= MAX_DUB_DONORS:
            break
    return {"currentFileId": current.get("id"), "currentTier": cur_tier, "donors": donors, "tried": []}
