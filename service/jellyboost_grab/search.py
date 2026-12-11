"""One search for a movie, an episode or a season: Prowlarr, screening, ranking, reads, pick.

`decide()` stores the search with its whole decision (target, top candidates, rejections,
pick and an ordered queue of fallbacks). `grab()` starts the next untried candidate of a
stored search, so a rejected or stalled download leads to the next one without searching again."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from . import tiers

from . import choose, combine, meta, trackers
from . import estimate as est
from . import prowlarr as prowlarr_mod
from . import subtitles as subtitles_mod
from .choose import Candidate, Target
from .release import MULTI, VF, norm, parse

log = logging.getLogger("jellyboost-grab.search")

AIR_DELAY = timedelta(hours=6)   # a new episode is searched this long after its air date
QUEUE = 10                       # candidates kept for the fallbacks of a search
TOP = 20                         # candidates stored with the search
DUB_EVIDENCE = 5                 # releases of a title, none MULTi or VF: no French dub exists (until one shows up)
NOT_THE_TITLE = ("not a video (fake)", "another title", "a series")  # results that say nothing about the title
UNSURE = (0.2, 0.8)              # p_all range in which a probe is worth its download


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(text: str | None) -> datetime | None:
    """An ISO date or datetime as an aware UTC datetime; None when empty or unreadable."""
    if not text:
        return None
    try:
        d = datetime.fromisoformat(text)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def aired(air_date: str | None, now: datetime | None = None) -> bool:
    """Whether an episode aired at least AIR_DELAY ago (a day with no time counts from its midnight, UTC)."""
    d = parse_time(air_date)
    return d is not None and d + AIR_DELAY <= (now or utcnow())


def is_dry_run(exc: BaseException) -> bool:
    from .downloads import DryRun
    return isinstance(exc, DryRun)


class Searcher:
    def __init__(self, conf, store, prowlarr, nfo_reader, downloads, fetch_torrent=None, clock=None,
                 results_ttl: float = 600, fetch_page=None, connectors=None, monotonic=None, subtitles=None):
        self.conf, self.store, self.prowlarr, self.nfo, self.downloads = conf, store, prowlarr, nfo_reader, downloads
        self._fetch = fetch_torrent or prowlarr_mod.torrent_bytes
        self._fetch_page = fetch_page or trackers.http_get
        self._connectors = trackers.connectors(conf.page_trackers) if connectors is None else connectors
        self._monotonic = monotonic or time.monotonic
        self._subtitles = subtitles or (lambda: subtitles_mod.providers(self.conf))  # the subtitle sites set up
        self._clock = clock or utcnow
        self._ttl = results_ttl
        self._cache: dict[tuple, tuple[datetime, list[dict]]] = {}

    # ---- the target
    def target(self, title: dict, season: int | None = None, episode: int | None = None) -> Target:
        # the title in each language of the ladder, dub languages first: a release is named in the language of its
        # audio ("Le Parrain 1972 MULTi" on a French tracker, which "The Godfather" doesn't find)
        by_lang = title.get("local_names") or {}
        local = [title.get("name"), title.get("original_name"),
                 *(n for lang in tiers.HOUSEHOLD for n in by_lang.get(lang) or [])]
        names, seen = [], set()
        for n in [*local, *(title.get("names") or [])]:
            if n and norm(n) not in seen:
                seen.add(norm(n))
                names.append(n)
        local = [n for n in names if n in local]
        if title["kind"] == "movie":
            return Target("movie", names, title.get("original_language"), year=title.get("year"), local_names=local)
        count = self.store.one("SELECT COUNT(*) n FROM episodes WHERE title_id=? AND season=?", (title["id"], season))["n"]
        return Target("episode", names, title.get("original_language"), season=season, episode=episode,
                      season_episodes=count or None, local_names=local)

    def _missing_ids(self, title_id: int, season: int, also: int | None) -> list[int]:
        """Aired, wanted episodes of the season with no current file (plus `also`)."""
        now = self._clock()
        rows = self.store.q("SELECT e.id, e.air_date FROM episodes e WHERE e.title_id=? AND e.season=? AND e.wanted=1"
                            " AND NOT EXISTS (SELECT 1 FROM files f WHERE f.episode_id=e.id AND f.state='current')"
                            " ORDER BY e.episode", (title_id, season))
        ids = [r["id"] for r in rows if aired(r["air_date"], now)]
        if also is not None and also not in ids:
            ids.append(also)
        return ids

    def _season_group(self, title_id: int, season: int, other_than: int | None) -> str | None:
        """The release the season follows, lower case: its target (set when an upgrade moved it to a better group, see
        importer.py), else the group the season's other current files share; None when they are mixed, unknown (a
        renamed file) or absent."""
        target = self.store.kv_get(season_key(title_id, season))
        if target:
            return target
        rows = self.store.q("SELECT f.scene_name FROM files f JOIN episodes e ON e.id=f.episode_id WHERE f.title_id=?"
                            " AND e.season=? AND f.state='current' AND e.id IS NOT ?", (title_id, season, other_than))
        groups = {(parse(r["scene_name"] or "").group or "").lower() for r in rows}
        return groups.pop() if len(groups) == 1 and "" not in groups else None

    def _season_ids(self, title_id: int, season: int) -> list[int]:
        """Every episode a season pack replaces: those with a current file and the aired, wanted ones without."""
        have = [r["id"] for r in self.store.q(
            "SELECT DISTINCT e.id, e.episode FROM episodes e JOIN files f ON f.episode_id=e.id AND f.state='current'"
            " WHERE e.title_id=? AND e.season=? ORDER BY e.episode", (title_id, season))]
        return have + [i for i in self._missing_ids(title_id, season, None) if i not in have]

    # ---- the search
    def decide(self, title_id: int, season: int | None = None, episode: int | None = None,
               reason: str = "manual", reuse: bool = False) -> dict:
        """Search, rank, read and pick; returns the stored search row (decision decoded).
        `reuse` lets a recent Prowlarr answer for the same title stand in (the scheduler walks
        many episodes of one series). Outcome: picked, nothing-better, no-results or error."""
        title = self.store.get("titles", title_id)
        if title is None:
            raise LookupError(f"no title {title_id}")
        ep_row = None
        if title["kind"] == "series":
            if season is None:
                raise ValueError("a series search needs a season")
            if episode is not None:
                ep_row = self.store.one("SELECT * FROM episodes WHERE title_id=? AND season=? AND episode=?",
                                        (title_id, season, episode))
                if ep_row is None:
                    raise LookupError(f"no episode S{season}E{episode} in title {title_id}")
        else:
            season = episode = None
        target = self.target(title, season, episode)
        ep_id = ep_row["id"] if ep_row else None
        current = self.store.current_file(title_id, ep_id) if (title["kind"] == "movie" or ep_row) else None
        cur_tier = None
        if current:
            cur_tier = current["tier"] if current.get("tier") is not None else tiers.FLOOR
        purpose = "upgrade" if current else "missing"
        decision: dict = {"target": target.to_dict(), "purpose": purpose, "reason": reason,
                          "current": {"fileId": current["id"], "tier": cur_tier, "label": tiers.label(cur_tier)}
                          if current else None}
        try:
            decision.update(self._decide(title, target, ep_row, cur_tier, purpose, reuse, current))
            outcome = decision.pop("outcome")
        except Exception as e:  # noqa: BLE001 - recorded, the caller decides
            log.warning("search %s: %s", title.get("name"), e)
            decision["error"] = str(e)
            outcome = "error"
        sid = self.store.insert("searches", {"title_id": title_id, "season": season, "episode": episode,
                                             "at": self._now(), "reason": reason, "decision": decision,
                                             "outcome": outcome})
        pick = decision.get("pick")
        self.store.event("searched", title_id, ep_id, outcome=outcome, searchId=sid, reason=reason,
                         pick=pick["title"] if pick else None)
        return self.store.get("searches", sid)

    def _now(self) -> str:
        return self._clock().isoformat(timespec="seconds")

    def _results(self, title: dict, target: Target, reuse: bool) -> list[dict]:
        key = (title["id"], target.kind)
        hit = self._cache.get(key)
        if reuse and hit and (self._clock() - hit[0]).total_seconds() < self._ttl:
            return hit[1]
        results = self.prowlarr.search_target(target)
        self._cache[key] = (self._clock(), results)
        return results

    def _decide(self, title: dict, target: Target, ep_row: dict | None, cur_tier: int | None,
                purpose: str, reuse: bool, current: dict | None = None) -> dict:
        results = self._results(title, target, reuse)
        cands = [choose.screen(r, target) for r in results]
        self._note_dub(title, cands, current)
        blocked = {b.lower() for b in self.store.blocked(title["id"])}
        measured = self.store.measured_rejects(title["id"])
        spare: list[Candidate] = []  # blocklisted as no better, but measured: donors whose audio is known
        for c in cands:
            if not c.rejected:
                keys = {(c.raw.get("infoHash") or "").lower(), norm(c.raw.get("title")), c.key.lower()} - {""}
                if keys & blocked:
                    c.rejected = "blocklisted"
                    streams = next((measured[k] for k in keys if k in measured), None)
                    if streams:
                        c.estimate = est.from_streams(tiers.Streams(audio=list(streams.get("audio", [])),
                                                                    subs=list(streams.get("subs", []))),
                                                      target.original_language, "file")
                        spare.append(c)
        choose.attach_reliability(cands, self.store.reliability())
        priors = self.store.priors_list()
        ranked = choose.rank(cands, target, priors)
        torrents: dict[str, bytes] = {}
        if self.conf.torrent_reads:
            self._read_torrents(ranked, torrents)
            ranked = choose.rank(ranked, target, priors)
        if self.conf.page_reads:
            self._read_pages(ranked)
            ranked = choose.rank(ranked, target, priors)
        if self.conf.nfo_reads and self.nfo is not None:
            self._read_nfos(ranked, torrents)
            ranked = choose.rank(ranked, target, priors)
        probed = self._probe(ranked, title) if self.conf.probe_reads and self.downloads is not None else {}
        ranked = choose.rank(ranked, target, priors)
        if probed:
            for c in ranked:
                if c.key in probed:
                    c.estimate = est.from_streams(probed[c.key], target.original_language, "probe")
                    c.notes.append("probed: " + tiers.label(c.estimate.likely_tier))
            kept = sorted((c for c in ranked if not c.rejected), key=Candidate.sort_key)
            ranked = kept + [c for c in ranked if c.rejected]

        season_search = target.kind == "episode" and target.episode is None
        if season_search:  # a whole season asked for: only packs make sense
            for c in ranked:
                if not c.rejected and not c.release.pack:
                    c.rejected = "not a season pack"
        cur_res = parse(current.get("scene_name") or "").resolution if current else None
        choose.hold_fallback(ranked, allowed=current is None or (cur_res is not None and cur_res <= choose.FALLBACK))
        viable = [c for c in ranked if not c.rejected]
        out: dict = {"counts": {"results": len(results), "viable": len(viable), "rejected": _count_rejected(ranked)}}
        if not viable:
            out.update(outcome="no-results", candidates=[c.to_dict() for c in ranked[:TOP]], pick=None, queue=[])
            if cur_tier is not None:  # no release for it, but donors: measured ones left, or OpenSubtitles
                self._dub_plan(out, current, spare, target, season_search)
                if "dubPlan" in out:
                    out["outcome"] = "nothing-better"
            return out
        whole = list(viable)  # before the upgrade filter: a release no better alone may still be a base or a donor
        group = (self._season_group(title["id"], target.season, ep_row["id"])
                 if target.kind == "episode" and ep_row else None)
        if cur_tier is not None:
            # An upgrade must be expected better than the file we have (lower tier is better).
            cur_group = (parse(current.get("scene_name") or "").group or "").lower() if current else ""
            for c in viable:
                same = group and not c.release.pack and (c.release.group or "").lower() == group
                # an episode the season's release can bring in line: as good is enough, the season becomes one release
                follows = same and cur_group != group and c.estimate.likely_tier == cur_tier
                # as good in 1080p replaces a 720p stand-in
                sharp = choose.sharper(c.release.resolution, current.get("scene_name") if current else None) \
                    and c.estimate.likely_tier == cur_tier
                if sharp:
                    c.notes.append(f"{choose.RESOLUTION}p over the {cur_res}p file")
                if c.estimate.likely_tier >= cur_tier and not follows and not sharp:
                    c.rejected = f"not better than {tiers.label(cur_tier)}"
                elif group and not c.release.pack and not same:
                    c.notes.append(f"moves season {target.season} from {group} to {(c.release.group or '?').lower()}")
                if not c.rejected and self.conf.private(c.raw.get("indexer")):
                    # ratio: an upgrade from a private tracker takes a single release whose content is checked
                    if c.release.pack and target.kind == "episode":
                        c.rejected = "private tracker: an upgrade takes single episodes there, not season packs"
                    elif not c.estimate.grounded:
                        c.rejected = "private tracker: an upgrade needs a checked estimate (NFO, probe or the group's record)"
            viable = [c for c in viable if not c.rejected]
            out["counts"].update(viable=len(viable), rejected=_count_rejected(ranked))
            ranked = viable + [c for c in ranked if c.rejected]
            if not viable:
                out.update(outcome="nothing-better", candidates=[c.to_dict() for c in ranked[:TOP]], pick=None, queue=[])
                p = combine.plan(whole[0], whole, target.original_language)
                if p and p["likelyTier"] < cur_tier:
                    out["plan"] = p
                self._dub_plan(out, current, whole + spare, target, season_search)
                return out

        pack_ids: list[int] = []
        if target.kind == "episode" and purpose == "missing":
            pack_ids = self._missing_ids(title["id"], target.season, ep_row["id"] if ep_row else None)
        # at equal quality a public release wins: private trackers keep a ratio (stable sort, the rest of the order stays)
        viable.sort(key=lambda c: (round(c.estimate.ranking_tier, 1), -round(c.estimate.p_all, 1),
                                   self.conf.private(c.raw.get("indexer"))))
        pick = _prefer_pack(viable, pack_ids)
        if group and not pick.release.pack and (pick.release.group or "").lower() != group:
            # the season's own release when it is as good
            same = [c for c in viable if not c.release.pack and (c.release.group or "").lower() == group
                    and round(c.estimate.ranking_tier, 1) <= round(pick.estimate.ranking_tier, 1)]
            pick = same[0] if same else pick
        order = [pick] + [c for c in viable if c is not pick]
        season_ids = (self._season_ids(title["id"], target.season)
                      if target.kind == "episode" and purpose == "upgrade" and any(c.release.pack for c in order[:QUEUE])
                      else [])
        queue = []
        for c in order[:QUEUE]:
            queue.append({"key": c.key, "raw": c.raw, "estimate": c.estimate.to_dict(), "files": c.files,
                          "episodeIds": _covered(c, target, ep_row, pack_ids, purpose, season_ids)})
        e = pick.estimate
        why = (f"best expected tier {tiers.label(e.likely_tier)} (expected {e.expected_tier:.1f}, all served "
               f"{e.p_all:.0%}, from {e.source})")
        if pick.release.pack and len(queue[0]["episodeIds"]) > 1:
            why += f"; season pack covering {len(queue[0]['episodeIds'])} missing episodes"
        out.update(outcome="picked", candidates=[c.to_dict() for c in ranked[:TOP]], queue=queue,
                   pick={**pick.to_dict(), "key": pick.key, "episodeIds": queue[0]["episodeIds"]}, why=why, tried=[])
        # the pick may still disappoint once measured: the dub for the file we have stays ready
        self._dub_plan(out, current, whole + spare, target, season_search)
        p = combine.plan(pick, whole, target.original_language)
        if p:
            out["plan"] = p
            log.info("plan for %s: %s + %s, %s (recorded only)", title.get("name"), pick.raw.get("title"),
                     " + ".join(d["title"] or "?" for d in p["donors"]), p["likelyLabel"])
        return out

    def _note_dub(self, title: dict, cands: list[Candidate], current: dict | None) -> None:
        """Whether a dub exists in each dub language, from what this search found (tiers.dub_state): a release of the
        title that names it (French: MULTi or VF), or that audio in the file we have, says yes. For French, whose
        releases are tagged, DUB_EVIDENCE releases of the title without any also say none, until one shows up; other
        languages are rarely in the titles of these indexers, so only an administrator says none."""
        orig = tiers.lang_key(title.get("original_language"))
        matched = [c for c in cands if c.rejected not in NOT_THE_TITLE]
        audio = ((current or {}).get("streams") or {}).get("audio", [])
        dubs = dict(title.get("dubs") or {})
        for lang in tiers.DUBS:
            if lang == orig:
                continue
            if lang == "french":
                has = any(c.release.lang_class in (MULTI, VF) for c in matched)
            else:
                has = any(lang in c.release.audio_languages for c in matched)
            seen = (tiers.DUB_YES if has or lang in audio else
                    tiers.DUB_NONE if lang == "french" and len(matched) >= DUB_EVIDENCE else None)
            entry = dict(dubs.get(lang) or {})
            if seen and seen != entry.get("seen"):
                dubs[lang] = {**entry, "seen": seen}
                self.store.event("dub-seen", title["id"], language=lang, seen=seen, releases=len(matched))
        if dubs != (title.get("dubs") or {}):
            self.store.update("titles", title["id"], {"dubs": dubs})
            title["dubs"] = dubs

    def _dub_plan(self, out: dict, current: dict | None, whole: list[Candidate], target: Target, season_search: bool) -> None:
        """A missing audio or subtitle track for the file we have (recorded always; carried out when Conf.combine_dubs
        or Conf.combine_subs is on for its kind): when no release is better alone, or when the pick turns out no
        better once measured."""
        if not current or season_search:
            return
        # never a private tracker's release: its picture is the reason to download it, not one audio track (and ratio)
        donors = [c for c in whole if not self.conf.private(c.raw.get("indexer"))]
        dp = combine.dub_plan(current, donors, target.original_language,
                              item=(target.season, target.episode, target.season_episodes))
        # a subtitle from a subtitle site comes before any release downloaded for one: picked when the donor starts
        if "subs" in self.conf.donor_tracks() and self._subtitles():
            wanted = combine.useful_subs(current, target.original_language)
            if wanted:
                dp = dp or {"currentFileId": current.get("id"), "currentTier": current.get("tier"), "donors": [],
                            "tried": []}
                dp["donors"] = [{"key": f"subtitles:{lang}", "title": f"Subtitle sites ({lang})", "source": "subtitles",
                                 "track": "subs", "language": lang, "reachesTier": tier, "reachesLabel": tiers.label(tier)}
                                for lang, tier in sorted(wanted, key=lambda w: w[1])] + dp["donors"]
        if dp:
            out["dubPlan"] = dp

    # ---- reads
    def _read_torrents(self, ranked: list[Candidate], bytes_by_key: dict[str, bytes]) -> None:
        """File lists of the top candidates, from the cache or their .torrent."""
        for c in [c for c in ranked if not c.rejected][:self.conf.max_torrent_reads]:
            row = self.store.torrent_get(c.key)
            files = row.get("files") if row else None
            if files is None:
                data = self._fetch(c.raw)
                if data is None:  # a magnet: no file list until downloaded
                    continue
                try:
                    files = meta.torrent_files(data)
                except ValueError as e:
                    log.debug("torrent %s: %s", c.raw.get("title"), e)
                    continue
                bytes_by_key[c.key] = data
                self.store.torrent_put(c.key, files=files)
            choose.apply_files(c, files)

    def _read_pages(self, ranked: list[Candidate]) -> None:
        """The trackers' release pages of the candidates (trackers.py): cheap next to a probe, so read broadly, before
        any probe, for every candidate whose tracker has a connector and whose tracks are not known yet. Cached pages
        first; then each tracker's queue, in ranking order, up to its own limit, the trackers side by side, until
        `page_seconds`. A page that cannot be read changes nothing."""
        queues: dict[trackers.Connector, list[Candidate]] = {}
        budget = self.conf.max_page_reads
        for c in ranked:
            if c.rejected or c.nfo is not None:
                continue
            conn = trackers.connector_for(c.raw, self._connectors)
            if conn is None:
                continue
            row = self.store.torrent_get(c.key)
            cached = row.get("page") if row else None
            if isinstance(cached, dict):
                self._apply_page(c, trackers.Page.from_dict(cached), conn)
            elif budget > 0 and len(queues.setdefault(conn, [])) < conn.max_reads:
                queues[conn].append(c)
                budget -= 1
        queues = {conn: cands for conn, cands in queues.items() if cands}
        if not queues:
            return
        deadline = self._monotonic() + self.conf.page_seconds

        def read(conn: trackers.Connector, cands: list[Candidate]) -> list[tuple[Candidate, trackers.Page]]:
            got = []
            for c in cands:
                if self._monotonic() >= deadline:
                    log.info("pages on %s: out of time after %d of %d", conn.name, len(got), len(cands))
                    break
                try:
                    page = conn.page(c.raw, self._fetch_page)
                except (prowlarr_mod.ClientError, ValueError) as e:
                    log.info("page of %s on %s: %s", c.raw.get("title"), conn.name, e)
                    continue
                except Exception:  # noqa: BLE001 - a page the connector cannot read never fails the search
                    log.warning("page of %s on %s: unreadable", c.raw.get("title"), conn.name, exc_info=True)
                    continue
                if page is not None:
                    got.append((c, page))
            return got

        with ThreadPoolExecutor(max_workers=len(queues), thread_name_prefix="pages") as pool:
            futures = {conn: pool.submit(read, conn, cands) for conn, cands in queues.items()}
        for conn, future in futures.items():
            for c, page in future.result():
                self.store.torrent_put(c.key, page=page.to_dict())
                self._apply_page(c, page, conn)
        log.info("pages read: %s", ", ".join(f"{conn.name} {len(f.result())}/{len(queues[conn])}" for conn, f in futures.items()))

    @staticmethod
    def _apply_page(c: Candidate, page: trackers.Page, conn: trackers.Connector) -> None:
        try:
            choose.apply_page(c, page)
        except Exception:  # noqa: BLE001
            log.warning("page of %s on %s: not applied", c.raw.get("title"), conn.name, exc_info=True)

    def _read_nfos(self, ranked: list[Candidate], bytes_by_key: dict[str, bytes]) -> None:
        reads = 0
        for c in ranked:
            if c.rejected or not c.files or not meta.nfo_files(c.files):
                continue
            if reads >= self.conf.max_nfo_reads:
                break
            reads += 1
            row = self.store.torrent_get(c.key)
            cached = row.get("nfo") if row else None
            text = cached.get("text") if isinstance(cached, dict) else cached
            if text is None:
                data = bytes_by_key.get(c.key) or self._fetch(c.raw)
                if data is None:
                    continue
                try:
                    text = self.nfo.read(data, c.files)
                except Exception as e:  # noqa: BLE001
                    log.info("NFO of %s: %s", c.raw.get("title"), e)
                    continue
                if text is None:
                    continue
                self.store.torrent_put(c.key, nfo={"text": text})
            streams = meta.parse_nfo(text)
            if streams:
                c.nfo = streams
                c.notes.append("NFO read")

    def _probe(self, ranked: list[Candidate], title: dict) -> dict[str, tiers.Streams]:
        """Header probes of the top candidates whose estimate is still unsure."""
        out: dict[str, tiers.Streams] = {}
        # worth a probe: an estimate with nothing of the release or its group behind it, or an ambiguous one
        unsure = [c for c in ranked if not c.rejected and c.estimate and c.estimate.source in ("title", "prior", "files")
                  and (not c.estimate.grounded or UNSURE[0] <= c.estimate.p_all <= UNSURE[1])]
        for c in unsure[:self.conf.max_probes]:
            row = self.store.torrent_get(c.key)
            cached = row.get("probe") if row else None
            streams = None
            if isinstance(cached, dict):
                streams = tiers.Streams(audio=cached.get("audio", []), subs=cached.get("subs", []))
            else:
                try:
                    streams = self.downloads.probe_header(c, title)
                except Exception as e:  # noqa: BLE001
                    log.info("probe of %s: %s", c.raw.get("title"), e)
            if streams is not None:
                out[c.key] = streams
        return out

    # ---- starting
    def _site_down(self, name: str, error: str | None) -> None:
        """Note a subtitle site refusing its key (shown in the health's `degraded`), or that it answers again."""
        key = f"subtitle-site:{name}"
        if error is None:
            self.store.x("DELETE FROM kv WHERE key=?", (key,))
            return
        if self.store.kv_get(key) is None:
            log.warning("%s refuses its API key or account: %s (check it on the dashboard)", name, error)
            self.store.event("subtitle-site-refused", None, None, None, site=name, error=error)
        self.store.kv_put(key, json.dumps({"error": error[:200], "at": self._now()}))

    def grab_donor(self, search_id: int, episode_ids: list[int]) -> dict | None:
        """Start the next untried donor of a stored search's dub plan (one file: the item's). Returns {downloadId,
        language}, or None when none is left (or a dry run)."""
        s = self.store.get("searches", search_id)
        if s is None:
            raise LookupError(f"no search {search_id}")
        d = s["decision"] or {}
        plan = d.get("dubPlan") or {}
        title = self.store.get("titles", s["title_id"])
        tried = plan.setdefault("tried", [])
        blocked = {b.lower() for b in self.store.blocked(s["title_id"])}
        blocked |= self.store.rejected_for_item(s["title_id"], episode_ids)
        kinds = self.conf.donor_tracks()
        for donor in plan.get("donors") or []:
            if donor.get("track", "audio") not in kinds:  # turned off since the search
                continue
            keys = {donor["key"].lower(), norm(donor.get("title"))} - {""}
            spare = keys & set(self.store.measured_rejects(s["title_id"]))
            if donor["key"] in tried or (keys & blocked and not spare):  # a donor that failed (no better ones stay)
                continue
            if donor.get("source") in ("subtitles", "opensubtitles"):  # 1.10.0 named it opensubtitles
                got = self._subtitle_donor(s, d, plan, donor, title, episode_ids, tried, blocked)
                if got:
                    return got
                continue
            tried.append(donor["key"])
            self.store.update("searches", search_id, {"decision": d})
            try:
                did = self.downloads.start(title, episode_ids, _rebuild(donor), "donor", search_id)
            except Exception as e:  # noqa: BLE001
                if is_dry_run(e):
                    return None
                log.warning("start donor %s: %s", donor.get("title"), e)
                continue
            track = donor.get("track", "audio")
            self.store.kv_put(f"dub:{did}", json.dumps({"track": track, "language": donor["language"],
                                                         "fileId": plan.get("currentFileId"),
                                                         "reachesTier": donor["reachesTier"]}))
            return {"downloadId": did, "track": track, "language": donor["language"]}
        return None

    def _subtitle_donor(self, s: dict, d: dict, plan: dict, donor: dict, title: dict, episode_ids: list[int],
                        tried: list, blocked: set[str]) -> dict | None:
        """The next subtitle in the donor's language for the file in the library, from the subtitle sites set up
        (subtitles.py; their candidates ranked together), saved as a ready donor (a 'completed' download whose file is
        that subtitle) for dubbing.py to line up and check. None when none is left: up to max_subtitle_tries per
        language, then the plan's releases. A site whose quota is used up is left for the rest of the request."""
        lang = donor["language"]
        current = self.store.get("files", plan.get("currentFileId")) if plan.get("currentFileId") else None
        sites = self._subtitles()
        code = subtitles_mod.lang2(lang)
        prefix = f"subtitles:{lang}:"
        done = [k[len(prefix):] for k in tried if k.startswith(prefix)]
        if not current or not sites or not code or len(done) >= self.conf.max_subtitle_tries:
            tried.append(donor["key"])
            self.store.update("searches", s["id"], {"decision": d})
            return None
        ep = self.store.get("episodes", episode_ids[0]) if episode_ids else None
        ids = {"kind": title["kind"], "tmdb_id": title.get("tmdb_id"), "season": ep and ep["season"],
               "episode": ep and ep["episode"]}
        moviehash = subtitles_mod.file_hash(current["path"])
        by_site, cands = {}, []

        def leave_out(site, e: Exception) -> None:
            """The site refuses its key, or its day's downloads are used up: not asked again in this request."""
            tried.append(f"{prefix}exhausted:{site.name}")
            by_site.pop(site.name, None)
            if _refused(e):
                self._site_down(site.name, str(e))

        for site in sites:
            if f"{prefix}exhausted:{site.name}" in tried:
                continue
            by_site[site.name] = site
            try:
                cands += site.search(ids, code, moviehash)
            except (prowlarr_mod.ClientError, ValueError) as e:
                log.info("%s search for %s (%s): %s", site.name, title.get("name"), lang, e)
                if _refused(e):
                    leave_out(site, e)
            else:
                self._site_down(site.name, None)
        skip = set(done) | {k for k in blocked}
        for cand in subtitles_mod.rank(cands, current.get("scene_name"), skip=skip):
            if norm(f"{cand['provider']} {cand['key']}") in blocked:
                continue
            site = by_site.get(cand["provider"])
            if site is None:  # out of quota since
                continue
            tried.append(prefix + cand["key"])
            self.store.update("searches", s["id"], {"decision": d})
            try:
                data, ext = site.fetch(cand)
            except (prowlarr_mod.ClientError, ValueError) as e:
                log.info("%s download %s: %s", site.name, cand["key"], e)
                if _refused(e) or re.search(r"HTTP (406|429)|quota|limit", str(e), re.IGNORECASE):
                    leave_out(site, e)
                if len(done) + 1 >= self.conf.max_subtitle_tries:
                    break
                done.append(cand["key"])
                continue
            if self.conf.dry_run:
                return None
            release = {"title": f"{site.name} {cand['key']}", "release": cand.get("release"),
                       "hashMatch": cand.get("hashMatch"), "indexer": site.name}
            did = self.store.insert("downloads", {"title_id": title["id"], "episode_ids": episode_ids,
                                                  "search_id": s["id"], "purpose": "donor", "release": release,
                                                  "indexer": site.name, "state": "completed", "progress": 1.0,
                                                  "size": len(data), "added_at": self._now(), "finished_at": self._now()})
            work = os.path.join(self.conf.combine_dir, str(did))
            os.makedirs(work, exist_ok=True)
            path = os.path.join(work, f"{site.name.lower()}-{did}.{code}.{ext}")
            with open(path, "wb") as f:
                f.write(data)
            self.store.kv_put(f"dl:{did}:files", json.dumps([{"path": path, "size": len(data), "kind": "sub"}]))
            self.store.kv_put(f"dub:{did}", json.dumps({"track": "subs", "language": lang, "fileId": current["id"],
                                                         "reachesTier": donor["reachesTier"], "source": site.name}))
            self.store.event("subtitle-found", title["id"], current.get("episode_id"), did, language=lang,
                             provider=site.name, release=cand.get("release"), hashMatch=cand.get("hashMatch"))
            log.info("%s: %s subtitles (%s) for %s", site.name, lang,
                     "made for this file" if cand.get("hashMatch") else cand.get("release"), current["path"])
            return {"downloadId": did, "track": "subs", "language": lang}
        tried.append(donor["key"])
        self.store.update("searches", s["id"], {"decision": d})
        return None

    def grab(self, search_id: int) -> dict | None:
        """Start the next untried candidate of a stored search. Returns {downloadId, episodeIds}, or
        None: nothing to start (queue used up or `max_attempts` tried: outcome 'exhausted'), or a dry
        run (outcome 'dry-run'). A candidate whose start fails counts as tried."""
        s = self.store.get("searches", search_id)
        if s is None:
            raise LookupError(f"no search {search_id}")
        d = s["decision"] or {}
        queue = d.get("queue") or []
        if not queue:
            return None
        title = self.store.get("titles", s["title_id"])
        tried = d.setdefault("tried", [])
        for entry in queue:
            if entry["key"] in tried:
                continue
            if len(tried) >= self.conf.max_attempts:
                break
            tried.append(entry["key"])
            try:
                did = self.downloads.start(title, entry["episodeIds"], _rebuild(entry), d.get("purpose", "missing"),
                                           search_id)
            except Exception as e:  # noqa: BLE001
                if is_dry_run(e):
                    self.store.update("searches", search_id, {"decision": d, "outcome": "dry-run"})
                    return None
                log.warning("start %s: %s", entry["raw"].get("title"), e)
                continue
            self.store.update("searches", search_id, {"decision": d, "outcome": "downloading"})
            return {"downloadId": did, "episodeIds": entry["episodeIds"]}
        self.store.update("searches", search_id, {"decision": d, "outcome": "exhausted"})
        return None


def season_key(title_id: int, season: int) -> str:
    """kv key of a season's target release group (a season stays one release)."""
    return f"season:{title_id}:{season}"


def _count_rejected(ranked: list[Candidate]) -> dict[str, int]:
    out: dict[str, int] = {}
    for c in ranked:
        if c.rejected:
            out[c.rejected] = out.get(c.rejected, 0) + 1
    return out


def _single(c: Candidate) -> bool:
    return bool(c.release.episodes)


def _prefer_pack(viable: list[Candidate], missing_ids: list[int]) -> Candidate:
    """The top candidate, except when a season's several episodes are missing: then a season pack
    wins as soon as its expected tier is as good as the best single episode's (rounded as the
    ranking does), because one download then fills all of them. A worse pack is not worth it.
    With one episode missing, a single that is as good as the top candidate wins over a pack."""
    best = viable[0]
    packs = [c for c in viable if c.release.pack]
    singles = [c for c in viable if _single(c)]
    if not packs or not singles:
        return best
    tie = round(packs[0].estimate.expected_tier, 1) <= round(singles[0].estimate.expected_tier, 1)
    if len(missing_ids) >= 2:
        return packs[0] if tie else best
    # one episode missing: the single is as good for a fraction of the download
    return singles[0] if round(singles[0].estimate.expected_tier, 1) <= round(best.estimate.expected_tier, 1) else best


def _covered(c: Candidate, target: Target, ep_row: dict | None, pack_ids: list[int], purpose: str,
             season_ids: list[int] = ()) -> list[int]:
    if target.kind == "movie":
        return []
    if c.release.pack and purpose == "missing":
        return list(pack_ids)  # the pack fills every missing episode of the season
    if c.release.pack and purpose == "upgrade" and season_ids:
        return list(season_ids)  # the pack replaces the whole season, imported whole or not at all (importer.py)
    return [ep_row["id"]] if ep_row else []


def _refused(e: Exception) -> bool:
    """A subtitle site refusing the account (a wrong, rotated or revoked key): HTTP 401 or 403."""
    return bool(re.search(r"HTTP (401|403)\b", str(e)))


def site_problems(store) -> list[str]:
    """The subtitle sites that refused their key at the last asking (`health.degraded`)."""
    return [f"{r['key'].split(':', 1)[1]}: {json.loads(r['value'])['error']}"
            for r in store.q("SELECT key, value FROM kv WHERE key LIKE 'subtitle-site:%' ORDER BY key")]


def _rebuild(entry: dict) -> Candidate:
    c = Candidate(entry["raw"], parse(entry["raw"].get("title") or ""))
    e = entry["estimate"]
    c.estimate = est.Estimate(e["p"], e["expectedTier"], e["likelyTier"], e["pAll"], e["source"], e.get("evidence") or {})
    c.files = entry.get("files")
    return c
