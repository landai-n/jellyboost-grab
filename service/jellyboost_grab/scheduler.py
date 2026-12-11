"""When to search, what to start, and how to back off. `tick()` is the whole loop body.

An item is a movie (-1, -1 in `schedule`) or one episode. It is due when it is wanted and has no
file (an unaired episode or an unreleased movie is not), or its current file is below tier 1 and a
better version was asked for (`schedule.upgrade_at`, or every file with Conf.auto_upgrade), and its
`next_at` has passed. Each search moves `next_at` along the backoff ladder. An upgrade asked for is
searched once: it ends when that search finds nothing better, or when the file it brings is tier 1."""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import choose, tiers
from .downloads import block_keys as dl_keys
from .dubbing import item_keys
from .release import parse
from .search import aired, parse_time, utcnow
from .store import MOVIE

log = logging.getLogger("jellyboost-grab.scheduler")

BACKOFF = [timedelta(hours=1), timedelta(hours=6), timedelta(days=1), timedelta(days=7)]
NOTHING_BETTER = timedelta(days=30)
RUNNING = ("downloading", "completed", "importing")        # count against max_downloads
ACTIVE = ("queued", *RUNNING)                               # an item with one of these is left alone
RETRY = ("rejected", "failed")                              # these lead to the next candidate
SEARCHES_PER_TICK = 10                                      # Prowlarr is slow (search_gap between queries)
RETRY_WINDOW = timedelta(days=2)
HUNT_EVERY = timedelta(hours=1)                             # a held download's search for another release


@dataclass
class Item:
    title_id: int
    season: int
    episode: int
    episode_id: int | None
    reason: str                  # missing | upgrade

    @property
    def key(self) -> tuple[int, int, int]:
        return (self.title_id, self.season, self.episode)


class Scheduler:
    def __init__(self, conf, store, searcher, downloads, importer, library, tmdb=None, clock=None, dubber=None):
        self.conf, self.store, self.searcher = conf, store, searcher
        self.downloads, self.importer, self.library, self.tmdb = downloads, importer, library, tmdb
        self.dubber = dubber
        if dubber is not None:
            dubber.on_done = self._dub_done
            dubber.asked = self._dub_asked
        self._clock = clock or utcnow
        self._lock = threading.Lock()
        self._last_sync = self._last_purge = self._clock()  # __main__ runs the first sync itself

    def _now(self) -> datetime:
        return self._clock()

    def _iso(self, t: datetime) -> str:
        return t.isoformat(timespec="seconds")

    # ---- the loop
    def tick(self) -> dict:
        """One round; never raises. Returns what it did, for logs."""
        done = {"started": 0, "retried": 0, "imported": 0, "searched": 0}
        if not self._lock.acquire(blocking=False):
            return done
        try:
            self._step("poll", self.downloads.poll)
            self._step("watchdog", self.downloads.watch)
            self._step("import", lambda: self._import_completed(done))
            if self.dubber is not None:
                self._step("dubs", self.dubber.step)
            self._step("retry", lambda: self._retry_dead(done))
            self._step("hunt", lambda: self._hunt(done))
            self._step("due", lambda: self._start_due(done))
            self._step("housekeeping", self._housekeeping)
        finally:
            self._lock.release()
        return done

    def _step(self, name: str, fn) -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001 - a tick must never die
            log.exception("tick: %s failed", name)

    # ---- imports
    def _import_completed(self, done: dict) -> None:
        for d in self.store.q("SELECT id, title_id, episode_ids FROM downloads WHERE state='completed'"
                              " AND purpose != 'donor' ORDER BY id"):  # a donor goes to the dubber
            try:
                self.importer.run(d["id"])
            except Exception as e:  # noqa: BLE001
                log.exception("import of download %s failed", d["id"])
                self.store.update("downloads", d["id"], {"state": "failed", "error": f"import: {e}"})
                self.store.event("failed", d["title_id"], download_id=d["id"], error=str(e))
                continue
            after = self.store.get("downloads", d["id"])
            if after and after["state"] == "imported":
                done["imported"] += 1
                self._after_import(after)

    def _after_import(self, d: dict) -> None:
        """Imported: done, unless the file is still below tier 1, then an upgrade search is due now (searched only
        when upgrades are on or one was asked for). An episode of the download that still has no file (its own file
        was rejected) is missing still: searched again on the ladder."""
        for item_row in self._items_of(d):
            tid, season, episode, ep_id = item_row
            f = self.store.current_file(tid, ep_id)
            if f is None:
                self._backoff([item_row], "rejected")
                continue
            low = bool(f and f.get("tier") is not None and f["tier"] > 1)
            self._set(tid, season, episode, self._now() if low else self._now() + NOTHING_BETTER, 0, "imported")
            if not low:
                self.upgrade_done(tid, season, episode)

    # ---- after a rejected or stalled download: the next candidate of the same search
    def _retry_dead(self, done: dict) -> None:
        since = self._iso(self._now() - RETRY_WINDOW)
        rows = self.store.q(
            "SELECT * FROM downloads d WHERE d.search_id IS NOT NULL AND d.purpose != 'donor' AND d.added_at >= ?"
            " AND (d.state IN ('rejected','failed') OR (d.state='removed' AND d.error IS NOT NULL AND d.error != ''))"
            " AND NOT EXISTS (SELECT 1 FROM kv WHERE key='retry:' || d.id) ORDER BY d.id", (since,))
        for d in rows:
            if self._running() >= self.conf.max_downloads:
                return
            self.store.kv_put(f"retry:{d['id']}", 1)
            items = self._items_of(d)
            if not self._still_needed(items):
                continue
            got = self.searcher.grab(d["search_id"])
            if got:
                done["retried"] += 1
                self._started(self._items_of({"title_id": d["title_id"], "episode_ids": got["episodeIds"]}), "downloading")
            else:
                s = self.store.get("searches", d["search_id"])
                if s and len(items) == 1 and d["purpose"] == "upgrade" and self._start_dub(s, Item(*items[0], "upgrade")):
                    done["retried"] += 1  # no release better alone after all: the dub for the file we have
                    continue
                self._backoff(items, s["outcome"] if s else "exhausted")
                for tid, season, episode, _ep in items:
                    self.upgrade_done(tid, season, episode)  # no candidate left: the upgrade asked for is over

    # ---- held downloads: stalled, no other release to try (Downloads._hold)
    def _hunt(self, done: dict) -> None:
        """Search again for a held download's items every HUNT_EVERY. The first other release bringing all of them
        starts, and then the held one goes (blocklisted, as a stalled one); until then the held one keeps
        downloading."""
        held = getattr(self.downloads, "held", None)
        for d in held() if held else []:
            key = f"hunt:{d['id']}"
            last = self.store.kv_get(key)
            if last and self._now() - parse_time(last) < HUNT_EVERY:
                continue
            self.store.kv_put(key, self._iso(self._now()))
            items = self._items_of(d)
            if not self._still_needed(items):
                continue
            seasons = {season for _t, season, _e, _ep in items}
            if len(seasons) != 1:
                continue
            season = seasons.pop()
            if season == MOVIE:
                where = (None, None)
            else:
                where = (season, items[0][2] if len(items) == 1 else None)
            s = self.searcher.decide(d["title_id"], *where, reason="alternative")
            done["searched"] += 1
            dec = s.get("decision") or {}
            mine = {k.lower() for k in dl_keys(d)}
            need = set(d.get("episode_ids") or [])
            queue = dec.get("queue") or []
            # another release that brings every held episode (a single episode does not replace a held pack)
            other = [e for e in queue if e["key"].lower() not in mine and need <= set(e.get("episodeIds") or [])]
            if not other:
                log.info("download %s held: still no other release", d["id"])
                continue
            tried = dec.setdefault("tried", [])
            tried.extend(e["key"] for e in queue if e not in other and e["key"] not in tried)
            self.store.update("searches", s["id"], {"decision": dec})
            got = self.searcher.grab(s["id"])
            if not got:
                continue
            done["started"] += 1
            self.store.kv_put(f"retry:{d['id']}", 1)  # replaced here: not the next candidate of its old search
            why = (json.loads(self.store.kv_get(f"dl:{d['id']}:holding") or "{}")).get("reason") or "stalled"
            self.downloads.remove(d["id"], True, f"{why}; replaced by download {got['downloadId']}")
            self._started(self._items_of({"title_id": d["title_id"], "episode_ids": got["episodeIds"]}), "downloading")
            log.info("download %s held: replaced by download %s", d["id"], got["downloadId"])

    def _still_needed(self, items: list[tuple]) -> bool:
        for tid, season, episode, ep_id in items:
            f = self.store.current_file(tid, ep_id)
            if f is None and self.store.archived_file(tid, ep_id):
                continue
            if f is None or ((f.get("tier") or 0) > 1 and self.upgrading(tid, season, episode)):
                return True
        return False

    # ---- upgrades: only when asked (or Conf.auto_upgrade)
    def upgrading(self, title_id: int, season: int, episode: int) -> bool:
        if self.conf.auto_upgrade:
            return True
        row = self.store.one("SELECT upgrade_at FROM schedule WHERE title_id=? AND season=? AND episode=?",
                             (title_id, season, episode))
        return bool(row and row["upgrade_at"])

    def _start_dub(self, s: dict, it: Item) -> bool:
        """No better release alone: a donor of a missing audio or subtitle track, when on and the search found one."""
        if not (self.conf.donor_tracks() and self.dubber is not None and (s.get("decision") or {}).get("dubPlan")):
            return False
        got = self.searcher.grab_donor(s["id"], [it.episode_id] if it.episode_id else [])
        if not got:
            return False
        self._started([(it.title_id, it.season, it.episode, it.episode_id)], "dub")
        return True

    def _dub_asked(self, title_id: int, episode_ids: list[int]) -> bool:
        """Whether an upgrade is still asked for the donor's item (a cancelled one starts no further donor)."""
        return any(self.upgrading(*key) for key in item_keys(self.store, title_id, episode_ids))

    def _dub_done(self, title_id: int, episode_ids: list[int]) -> None:
        for key in item_keys(self.store, title_id, episode_ids):
            self.upgrade_done(*key)

    def upgrade_done(self, title_id: int, season: int, episode: int) -> None:
        self.store.x("UPDATE schedule SET upgrade_at=NULL WHERE title_id=? AND season=? AND episode=?",
                     (title_id, season, episode))

    # ---- due items
    def _eligible(self) -> list[Item]:
        now = self._now()
        out: list[Item] = []
        auto = self.conf.auto_upgrade
        asked = {(r["title_id"], r["season"], r["episode"])
                 for r in self.store.q("SELECT title_id, season, episode FROM schedule WHERE upgrade_at IS NOT NULL")}
        for t in self.store.q(
                "SELECT t.id, t.wanted, t.release_date, t.original_language, t.dubs,"
                " f.id fid, f.tier ftier, f.scene_name fscene,"
                " EXISTS (SELECT 1 FROM files a WHERE a.title_id=t.id AND a.episode_id IS NULL AND a.state='archived') archived"
                " FROM titles t LEFT JOIN files f ON f.title_id=t.id AND f.episode_id IS NULL AND f.state='current'"
                " WHERE t.kind='movie'"):
            if t["fid"] is None:
                if t["archived"]:  # on Jellyboost's archive disk: had, restored by Jellyboost, never downloaded again
                    continue
                rel = parse_time(t["release_date"])
                if t["wanted"] and (rel is None or rel <= now):
                    out.append(Item(t["id"], MOVIE, MOVIE, None, "missing"))
            elif (tiers.effective_of(t["ftier"], t) or 0) > 1 and (auto or (t["id"], MOVIE, MOVIE) in asked) \
                    or _stand_in(t["fscene"]):
                out.append(Item(t["id"], MOVIE, MOVIE, None, "upgrade"))
        targets = {}
        for r in self.store.q("SELECT key, value FROM kv WHERE key LIKE 'season:%'"):
            _, tid, season = r["key"].split(":")
            targets[(int(tid), int(season))] = r["value"]
        for e in self.store.q(
                "SELECT e.id, e.title_id, e.season, e.episode, e.wanted, e.air_date, COUNT(f.id) nfiles, MIN(f.tier) ftier,"
                " t.original_language, t.dubs,"
                " MAX(f.scene_name) fscene,"
                " EXISTS (SELECT 1 FROM files a WHERE a.episode_id=e.id AND a.state='archived') archived"
                " FROM episodes e JOIN titles t ON t.id=e.title_id"
                " LEFT JOIN files f ON f.episode_id=e.id AND f.state='current'"
                " WHERE t.kind='series' GROUP BY e.id"):
            if e["nfiles"] == 0:
                if e["archived"]:
                    continue
                if e["wanted"] and aired(e["air_date"], now):
                    out.append(Item(e["title_id"], e["season"], e["episode"], e["id"], "missing"))
            elif _stand_in(e["fscene"]):  # a 720p stand-in: the 1080p release is looked for even without upgrades
                out.append(Item(e["title_id"], e["season"], e["episode"], e["id"], "upgrade"))
            elif not (auto or (e["title_id"], e["season"], e["episode"]) in asked):
                continue
            elif (tiers.effective_of(e["ftier"], e) or 0) > 1:  # below the best that exists for it
                out.append(Item(e["title_id"], e["season"], e["episode"], e["id"], "upgrade"))
            elif (target := targets.get((e["title_id"], e["season"]))) and \
                    (parse(e["fscene"] or "").group or "").lower() != target:
                # its season moved to another release (importer.py): this episode follows, even at T1
                out.append(Item(e["title_id"], e["season"], e["episode"], e["id"], "upgrade"))
        return out

    def due(self) -> list[Item]:
        """Eligible items whose next_at has passed (items never scheduled get a row due now)."""
        now = self._now()
        rows = {(r["title_id"], r["season"], r["episode"]): r for r in self.store.q("SELECT * FROM schedule")}
        due = []
        for it in self._eligible():
            row = rows.get(it.key)
            if row is None:
                self._set(*it.key, now, 0, None)
                due.append((now, it))
            elif (parse_time(row["next_at"]) or now) <= now:
                due.append((parse_time(row["next_at"]) or now, it))
        due.sort(key=lambda p: (p[1].reason != "missing", p[0]))
        return [it for _, it in due]

    def _active_items(self) -> set[tuple[int, int | None]]:
        out = set()
        for d in self.store.q(f"SELECT title_id, episode_ids FROM downloads WHERE state IN ({_in(ACTIVE)})"):
            ids = d["episode_ids"] or []
            out.update((d["title_id"], i) for i in ids) if ids else out.add((d["title_id"], None))
        return out

    def _running(self) -> int:
        """Downloads using a slot; a held one (stalled, waiting for its seeders) uses none."""
        return self.store.one(f"SELECT COUNT(*) n FROM downloads d WHERE state IN ({_in(RUNNING)})"
                              " AND NOT EXISTS (SELECT 1 FROM kv WHERE kv.key='dl:' || d.id || ':holding')")["n"]

    def _start_due(self, done: dict) -> None:
        active = self._active_items()
        searches = 0
        for it in self.due():
            if self._running() >= self.conf.max_downloads or searches >= SEARCHES_PER_TICK:
                break
            if (it.title_id, it.episode_id) in active:
                continue
            if self._archived_now(it):
                continue
            searches += 1
            try:
                self._search_item(it, active, done)
            except Exception:  # noqa: BLE001 - the next item still gets its turn
                log.exception("item %s failed", it.key)
                self._backoff([(it.title_id, it.season, it.episode, it.episode_id)], "error")

    def _archived_now(self, it: Item) -> bool:
        """Archived by Jellyboost since the last library sync: had, never searched (its row leaves the eligible list)."""
        check = getattr(self.library, "archived_now", None)
        if check is None or not check(it.title_id, [it.episode_id] if it.episode_id else None):
            return False
        log.info("%s was archived meanwhile: not searched", it.key)
        return True

    def _search_item(self, it: Item, active: set, done: dict) -> None:
        s = self.searcher.decide(it.title_id, None if it.season == MOVIE else it.season,
                                 None if it.episode == MOVIE else it.episode, reason=it.reason, reuse=True)
        done["searched"] += 1
        own = [(it.title_id, it.season, it.episode, it.episode_id)]
        outcome = s["outcome"]
        if outcome == "picked":
            got = self.searcher.grab(s["id"])
            if got:
                done["started"] += 1
                covered = self._items_of({"title_id": it.title_id, "episode_ids": got["episodeIds"]}) or own
                active.update((tid, ep) for tid, _s, _e, ep in covered)
                self._started(covered, "downloading")
                return
            outcome = self.store.get("searches", s["id"])["outcome"]  # dry-run or exhausted
        if it.reason == "upgrade" and outcome == "nothing-better" and self._start_dub(s, it):
            done["started"] += 1
            return  # the upgrade asked for goes on with the dub
        if it.reason == "upgrade":
            self.upgrade_done(*it.key)  # asked once, searched once
        if outcome == "nothing-better":
            self._set(*it.key, self._now() + NOTHING_BETTER, 0, outcome)
        else:
            self._backoff(own, outcome)

    # ---- the schedule table
    def _items_of(self, d: dict) -> list[tuple[int, int, int, int | None]]:
        """(title_id, season, episode, episode_id) of what a download covers."""
        ids = d.get("episode_ids") or []
        if not ids:
            return [(d["title_id"], MOVIE, MOVIE, None)]
        rows = self.store.q(f"SELECT id, season, episode FROM episodes WHERE id IN ({_in(ids)})", tuple(ids))
        return [(d["title_id"], r["season"], r["episode"], r["id"]) for r in rows]

    def _set(self, title_id: int, season: int, episode: int, next_at: datetime, attempts: int, outcome: str | None) -> None:
        self.store.x(
            "INSERT INTO schedule(title_id,season,episode,next_at,attempts,last_at,last_outcome) VALUES(?,?,?,?,?,?,?)"
            " ON CONFLICT(title_id,season,episode) DO UPDATE SET next_at=excluded.next_at, attempts=excluded.attempts,"
            " last_at=excluded.last_at, last_outcome=excluded.last_outcome",
            (title_id, season, episode, self._iso(next_at), attempts, self._iso(self._now()), outcome))

    def _backoff(self, items: list[tuple], outcome: str) -> None:
        """The ladder: 1 h after the first miss, then 6 h, 1 day, 7 days."""
        for tid, season, episode, _ep in items:
            row = self.store.one("SELECT attempts FROM schedule WHERE title_id=? AND season=? AND episode=?",
                                 (tid, season, episode))
            n = row["attempts"] if row else 0
            self._set(tid, season, episode, self._now() + BACKOFF[min(n, len(BACKOFF) - 1)], n + 1, outcome)

    def _started(self, items: list[tuple], outcome: str) -> None:
        """A download is running: look again after the first backoff step if it comes to nothing."""
        for tid, season, episode, _ep in items:
            row = self.store.one("SELECT attempts FROM schedule WHERE title_id=? AND season=? AND episode=?",
                                 (tid, season, episode))
            self._set(tid, season, episode, self._now() + BACKOFF[0], (row["attempts"] if row else 0), outcome)

    # ---- housekeeping
    def _housekeeping(self) -> None:
        now = self._now()
        if now - self._last_sync >= timedelta(hours=self.conf.library_hours):
            self._last_sync = now
            self._step("library sync", self.library.sync)
        if now - self._last_purge >= timedelta(days=1):
            self._last_purge = now
            self._step("undo purge", self.importer.purge_undo)

    # ---- asked from the dashboard
    def ask_upgrade(self, title_id: int, season: int | None = None, episode: int | None = None,
                    by: str | None = None) -> int:
        """Search a better version of the title's files below tier 1, or below the best that exists without a dub
        (tiers.effective_of), of one season or episode, now; and of a season
        episode behind its season's target release. Returns the number of items."""
        t = self.store.get("titles", title_id)
        if not t:
            raise LookupError(f"no title {title_id}")
        if t["kind"] == "movie":
            f = self.store.current_file(title_id, None)
            keys = [(title_id, MOVIE, MOVIE)] if f and (tiers.effective_of(f.get("tier"), t) or 0) > 1 else []
        else:
            targets = {int(r["key"].split(":")[2]): r["value"] for r in
                       self.store.q("SELECT key, value FROM kv WHERE key LIKE ?", (f"season:{title_id}:%",))}
            keys = []
            for e in self.store.q(
                    "SELECT e.season, e.episode, f.tier, f.scene_name FROM episodes e JOIN files f ON f.episode_id=e.id"
                    " AND f.state='current' WHERE e.title_id=?", (title_id,)):
                if (season is not None and e["season"] != season) or (episode is not None and e["episode"] != episode):
                    continue
                target = targets.get(e["season"])
                if (tiers.effective_of(e["tier"], t) or 0) > 1 or (target and (parse(e["scene_name"] or "").group or "").lower() != target):
                    keys.append((title_id, e["season"], e["episode"]))
        now = self._iso(self._now())
        for tid, sea, ep in keys:
            self.store.x(
                "INSERT INTO schedule(title_id,season,episode,next_at,attempts,upgrade_at) VALUES(?,?,?,?,0,?)"
                " ON CONFLICT(title_id,season,episode) DO UPDATE SET next_at=excluded.next_at, attempts=0,"
                " upgrade_at=excluded.upgrade_at", (tid, sea, ep, now, now))
        if keys:
            self.store.event("upgrade-requested", title_id, season=season, episode=episode, items=len(keys),
                             requestedBy=by)
        return len(keys)

    def drop_reached(self, title_id: int) -> int:
        """Drops the upgrades asked for items already at the best that exists (after a dub mark)."""
        t = self.store.get("titles", title_id) or {}
        n = 0
        for r in self.store.q(
                "SELECT s.season, s.episode, f.tier FROM schedule s LEFT JOIN episodes e ON e.title_id=s.title_id"
                " AND e.season=s.season AND e.episode=s.episode JOIN files f ON f.title_id=s.title_id AND f.state='current'"
                " AND (f.episode_id=e.id OR (e.id IS NULL AND f.episode_id IS NULL))"
                " WHERE s.title_id=? AND s.upgrade_at IS NOT NULL", (title_id,)):
            if (r["tier"] or 0) > 1 and (tiers.effective_of(r["tier"], t) or 0) <= 1:  # T1 ones follow a season move
                n += self.store.x("UPDATE schedule SET upgrade_at=NULL WHERE title_id=? AND season=? AND episode=?",
                                  (title_id, r["season"], r["episode"]))
        return n

    def cancel_upgrade(self, title_id: int, season: int | None = None) -> int:
        """End the asked upgrades of a title (or one season), and stop the donors working for them (removed, not
        blocklisted: nothing was learnt about them)."""
        sql, args = "UPDATE schedule SET upgrade_at=NULL WHERE title_id=? AND upgrade_at IS NOT NULL", (title_id,)
        if season is not None:
            sql, args = sql + " AND season=?", (title_id, season)
        n = self.store.x(sql, args)
        for d in self._active_downloads(title_id, season, purpose="donor"):
            if self.dubber is not None:
                self.dubber.cancel(d["id"])
            self.downloads.remove(d["id"], blocklist=False, reason="the upgrade was cancelled")
        return n

    def _active_downloads(self, title_id: int, season: int | None, purpose: str | None = None) -> list[dict]:
        """The title's running downloads (of one season: those bringing one of its episodes)."""
        ids = None if season is None else {r["id"] for r in self.store.q(
            "SELECT id FROM episodes WHERE title_id=? AND season=?", (title_id, season))}
        rows = self.store.q(f"SELECT id, episode_ids, purpose FROM downloads WHERE title_id=? AND state IN ({_in(ACTIVE)})",
                            (title_id,))
        return [d for d in rows if (purpose is None or d["purpose"] == purpose)
                and (ids is None or set(d["episode_ids"] or []) & ids)]

    def stop(self, title_id: int, season: int | None = None, downloads: bool = True) -> list[int]:
        """Stop working on a title (or one season): nothing more is wanted, followed, searched or upgraded, and its
        running downloads are cancelled (not blocklisted) unless `downloads` is false. Files in the library stay.
        Returns the cancelled download ids."""
        t = self.store.get("titles", title_id)
        if not t:
            raise LookupError(f"no title {title_id}")
        if season is None:
            self.store.update("titles", title_id, {"wanted": 0})  # a series: no longer follows new episodes
            self.store.x("UPDATE episodes SET wanted=0 WHERE title_id=?", (title_id,))
            self.store.x("DELETE FROM schedule WHERE title_id=?", (title_id,))
        else:
            self.store.x("UPDATE episodes SET wanted=0 WHERE title_id=? AND season=?", (title_id, season))
            self.store.x("DELETE FROM schedule WHERE title_id=? AND season=?", (title_id, season))
        cancelled = []
        if downloads:
            for d in self._active_downloads(title_id, season):
                self.downloads.remove(d["id"], blocklist=False, reason="stopped from the dashboard")
                cancelled.append(d["id"])
        self.store.event("stopped", title_id, season=season, cancelled=cancelled)
        return cancelled

    # ---- requests
    def request(self, kind: str, tmdb_id: int, seasons: list[int] | None = None, requested_by: str | None = None) -> dict:
        """Create or update a title from TMDB, mark it (and the asked seasons, None = all) wanted, and
        schedule a search now."""
        if self.tmdb is None:
            raise RuntimeError("no TMDB client")
        kind = {"tv": "series", "show": "series"}.get(kind, kind)
        if kind not in ("movie", "series"):
            raise ValueError(f"unknown kind {kind!r}")
        data = self.tmdb.movie(tmdb_id) if kind == "movie" else self.tmdb.tv(tmdb_id)
        now = self._now()
        row = {"kind": kind, "tmdb_id": tmdb_id, "imdb_id": data.get("imdb_id"), "name": data["name"],
               "original_name": data.get("original_name"), "original_language": data.get("original_language"),
               "year": data.get("year"), "names": data.get("names") or [data["name"]],
               "local_names": data.get("local_names") or {}, "status": data.get("status"),
               "release_date": data.get("release_date") if kind == "movie" else None, "runtime": data.get("runtime"), "wanted": 1,
               "refreshed_at": self._iso(now)}
        old = self.store.title_by_tmdb(kind, tmdb_id)
        if requested_by:
            row["requested_by"] = requested_by
        if old is None:
            row["source"] = "request"
        title_id = self.store.upsert_title(row)
        wanted_seasons = None if seasons is None else {int(s) for s in seasons}
        if kind == "movie":
            self._set(title_id, MOVIE, MOVIE, now, 0, "requested")
        else:
            for sea in data.get("seasons") or []:
                asked = wanted_seasons is None or sea["season"] in wanted_seasons
                for ep in sea.get("episodes") or []:
                    fields = {"name": ep.get("name"), "air_date": ep.get("air_date")}
                    if asked:
                        fields["wanted"] = 1
                    self.store.upsert_episode(title_id, sea["season"], ep["episode"], fields)
                    if asked:
                        self._set(title_id, sea["season"], ep["episode"], now, 0, "requested")
        self.store.event("requested", title_id, type=kind, tmdbId=tmdb_id, seasons=seasons, requestedBy=requested_by)
        return self.store.get("titles", title_id)


def _stand_in(scene: str | None) -> bool:
    """A file taken in 720p because no 1080p release was found (choose.hold_fallback)."""
    return choose.sharper(choose.RESOLUTION, scene)


def _in(values) -> str:
    return ",".join("?" if isinstance(v, int) else f"'{v}'" for v in values)
