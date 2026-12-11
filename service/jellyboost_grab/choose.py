"""Ranking a search's candidates for one movie or episode. Pure functions, no I/O."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import tiers

from . import estimate as est
from . import meta
from .release import Release, covers_episode, matches, parse

RESOLUTION = 1080
# 720p stands in only when no 1080p release is left (hold_fallback); a 1080p one replaces it later (sharper)
FALLBACK = 720
SOURCE_RANK = {"remux": 2, "bluray": 3, "webdl": 3, "web": 3, "webrip": 2, "hdtv": 1, "dvd": 0, None: 1}
MB = 1024 * 1024
EPISODE_SIZE = (150 * MB, 8 * 1024 * MB)
MOVIE_SIZE = (700 * MB, 40 * 1024 * MB)
MIN_GRABS = 3  # grabs of a group or indexer before its failures count
# a release named like a program or an archive is a fake (malware posing as an episode), whatever its file list says
NOT_VIDEO = re.compile(r"\.(exe|scr|bat|cmd|com|lnk|msi|zip|rar|7z|iso)\s*$", re.I)


@dataclass
class Target:
    """What is searched for: a movie, or one episode of a series."""
    kind: str                     # movie | episode
    names: list[str]              # every known title (TMDB, original, alternative, French)
    original_language: str | None
    year: int | None = None       # movies
    season: int | None = None     # episodes
    episode: int | None = None
    season_episodes: int | None = None  # how many episodes the season has (sizes of packs)
    # the title, original title and the title in each ladder language: always searched (prowlarr.search_target)
    local_names: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if k != "local_names"}  # they are in names too


@dataclass
class Candidate:
    raw: dict                     # the Prowlarr result
    release: Release
    rejected: str | None = None
    estimate: est.Estimate | None = None
    files: list[dict] | None = None  # from its .torrent, when read
    nfo: tiers.Streams | None = None
    page_subs: list[str] = field(default_factory=list)  # subtitle languages its release page names (apply_page)
    notes: list[str] = field(default_factory=list)
    reliability: dict | None = None  # {"group": {n, failed, rate}, "indexer": {...}}, see attach_reliability

    @property
    def penalty(self) -> int:
        """0 unknown or too few grabs, 1 fails often (>= 30%), 2 fails mostly (>= 60%): the worse of group and indexer."""
        worst = 0
        for rel in (self.reliability or {}).values():
            if rel["n"] >= MIN_GRABS:
                worst = max(worst, 2 if rel["rate"] >= 0.6 else 1 if rel["rate"] >= 0.3 else 0)
        return worst

    @property
    def key(self) -> str:
        return self.raw.get("infoHash") or self.raw.get("guid") or self.raw.get("title", "")

    def sort_key(self) -> tuple:
        e = self.estimate
        seeders = self.raw.get("seeders") or 0
        # without history of its own, a release ranks no better than its title promises (estimate.ranking_tier):
        # a known good release is not beaten by an unknown one's class average; a probe or an NFO settles it
        # a 720p release only stands in (hold_fallback): after every 1080p one, so reads and probes go to those first
        return (self.release.resolution != RESOLUTION, round(e.ranking_tier, 1), -round(e.p_all, 1), self.penalty,
                -SOURCE_RANK.get(self.release.source, 1),
                -min(seeders, 30), -(self.raw.get("size") or 0))

    def to_dict(self) -> dict:
        return {"title": self.raw.get("title"), "indexer": self.raw.get("indexer"), "seeders": self.raw.get("seeders"),
                "size": self.raw.get("size"), "infoHash": self.raw.get("infoHash"), "rejected": self.rejected,
                "release": self.release.to_dict(), "estimate": self.estimate.to_dict() if self.estimate else None,
                "nfo": self.nfo.to_dict() if self.nfo else None,
                "reliability": self.reliability, "penalty": self.penalty,
                "files": None if self.files is None else len(self.files), "notes": self.notes}


def screen(raw: dict, target: Target) -> Candidate:
    """Parse a result and reject what can't be the wanted file."""
    c = Candidate(raw, parse(raw.get("title") or ""))
    r = c.release
    if NOT_VIDEO.search(raw.get("title") or ""):
        c.rejected = "not a video (fake)"
    elif r.bad:
        c.rejected = "cam, telesync or 3D"
    elif not matches(r, target.names, target.year if target.kind == "movie" else None):
        c.rejected = "another title"
    elif target.kind == "episode" and not covers_episode(r, target.season, target.episode):
        c.rejected = "another episode"
    elif target.kind == "movie" and r.season is not None:
        c.rejected = "a series"
    elif r.resolution not in (RESOLUTION, FALLBACK):
        c.rejected = f"{r.resolution}p resolution" if r.resolution else "unknown resolution"
    elif not (raw.get("seeders") or 0):
        c.rejected = "no seeders"
    else:
        size = raw.get("size") or 0
        low, high = MOVIE_SIZE if target.kind == "movie" else EPISODE_SIZE
        count = 1
        if target.kind == "episode" and r.pack:
            count = target.season_episodes or 0
        if size and count and not (low * count <= size <= high * count):
            c.rejected = "size out of range"
    return c


def hold_fallback(cands: list[Candidate], allowed: bool) -> None:
    """720p releases stay only when no 1080p release is left and `allowed` (nothing on disk, or a file no sharper
    than 720p): otherwise rejected. A 720p release whose rejection is lifted is noted as a stand-in."""
    full = any(not c.rejected and c.release.resolution == RESOLUTION for c in cands)
    for c in cands:
        if c.rejected or c.release.resolution != FALLBACK:
            continue
        if full:
            c.rejected = f"{FALLBACK}p resolution: a {RESOLUTION}p release exists"
        elif not allowed:
            c.rejected = f"{FALLBACK}p resolution"
        else:
            c.notes.append(f"{FALLBACK}p: no {RESOLUTION}p release found")


def sharper(new_resolution: int | None, current_scene: str | None) -> bool:
    """Whether a 1080p release improves on the file we have because that file is below 1080p (a 720p stand-in), by
    the file's release name; a name that gives no resolution says nothing."""
    cur = parse(current_scene or "").resolution
    return new_resolution == RESOLUTION and cur is not None and cur < RESOLUTION


def apply_files(c: Candidate, files: list[dict]) -> None:
    """What the torrent's file list says: subtitle files, an NFO, how many videos."""
    c.files = files
    subs = meta.sidecar_subs(files)
    if subs:
        c.notes.append("subtitle files: " + ", ".join(subs))
    if meta.nfo_files(files):
        c.notes.append("has an NFO")
    if not meta.videos(files):
        c.rejected = c.rejected or "no video file"


def apply_page(c: Candidate, page) -> None:
    """What the tracker's release page says (trackers.Page): the release name as its group wrote it (the group, the
    languages it names), the file list a magnet lacks, and the tracks of a MediaInfo in the description. A description
    that lists both audio and subtitles counts as an NFO; subtitles named alone count as present, like subtitle files."""
    if page.scene_name:
        r = parse(page.scene_name)
        filled = []
        for attr in ("group", "service", "source"):
            if not getattr(c.release, attr) and getattr(r, attr):
                setattr(c.release, attr, getattr(r, attr))
                filled.append(attr)
        for attr in ("sub_languages", "audio_languages"):
            extra = [x for x in getattr(r, attr) if x not in getattr(c.release, attr)]
            getattr(c.release, attr).extend(extra)
        if filled:
            c.notes.append("release page: " + page.scene_name)
    if page.files and c.files is None:
        apply_files(c, page.files)
    streams = meta.parse_nfo(page.text) if page.text else None
    if streams and streams.audio and streams.subs and c.nfo is None:
        c.nfo = streams
        c.notes.append("release page: audio " + ", ".join(streams.audio) + "; subtitles " + ", ".join(streams.subs))
    elif streams and streams.subs:
        c.page_subs = list(streams.subs)
        c.notes.append("release page: subtitles " + ", ".join(streams.subs))


def rank(cands: list[Candidate], target: Target, priors: list[est.Prior]) -> list[Candidate]:
    """Estimate every candidate not rejected and order them, best first; rejected last."""
    for c in cands:
        if c.rejected:
            continue
        subs = meta.sidecar_subs(c.files or [])
        subs += [x for x in c.page_subs if x not in subs]
        c.estimate = est.estimate(c.release, target.original_language, priors, c.raw.get("indexer"), subs, c.nfo)
    kept = sorted((c for c in cands if not c.rejected), key=Candidate.sort_key)
    return kept + [c for c in cands if c.rejected]


def pick(ranked: list[Candidate]) -> Candidate | None:
    return next((c for c in ranked if not c.rejected), None)


def attach_reliability(cands: list[Candidate], table: dict[str, dict]) -> None:
    """Give each candidate the failure rate of its group and indexer. `table` maps
    "group:<name>" / "indexer:<name>" (lower case) to {grabbed, failed, blocklisted}."""
    for c in cands:
        out = {}
        for kind, name in (("group", c.release.group), ("indexer", c.raw.get("indexer"))):
            row = table.get(f"{kind}:{name.lower()}") if name else None
            if row:
                bad = row["failed"] + row["blocklisted"]
                out[kind] = {"n": row["grabbed"], "failed": bad, "rate": round(bad / max(row["grabbed"], 1), 3)}
        c.reliability = out or None
