"""Library sync: Jellyfin's view of the library (through Jellyboost's service endpoints) into the store, with every file measured once.

Never deletes or moves anything on disk. Resumable: a file already measured with the same
size and mtime is skipped, so an interrupted first sync picks up where it stopped."""
from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

from . import tiers

from . import probe as probe_mod
from .store import now

log = logging.getLogger("jbg.library")
FOLLOW_GRACE = timedelta(days=14)  # an episode aired this long before a series is followed still comes


def _followed_since(title: dict) -> str:
    """The air date (YYYY-MM-DD) from which a followed series' episodes are wanted."""
    try:
        added = datetime.fromisoformat(title["added_at"])
    except (KeyError, TypeError, ValueError):
        added = datetime.now(timezone.utc)
    return (added - FOLLOW_GRACE).date().isoformat()


SEASON_DIR = re.compile(r"^(season\s*\d+|specials)$", re.IGNORECASE)


def _stale(refreshed_at: str | None, hours: float) -> bool:
    if not refreshed_at:
        return True
    try:
        t = datetime.fromisoformat(refreshed_at)
    except ValueError:
        return True
    return datetime.now(timezone.utc) - t > timedelta(hours=hours)


class Library:
    def __init__(self, conf, store, jellyboost, tmdb, pause: float = 0.0, sleep: Callable[[float], None] = time.sleep,
                 prober=probe_mod):
        self.conf, self.store, self.jf, self.tmdb = conf, store, jellyboost, tmdb
        self.pause, self._sleep, self._probe = pause, sleep, prober
        self._warned: set[str] = set()

    # ---- measuring
    def normalize_languages(self) -> int:
        """Files measured before tiers.lang_key knew a language variant (French_Canadian…): their stream languages
        named again and their tier recomputed, without probing. Returns the files changed."""
        n = 0
        for f in self.store.q("SELECT f.id, f.streams, f.tier, t.original_language ol FROM files f"
                              " JOIN titles t ON t.id=f.title_id WHERE f.streams IS NOT NULL"):
            st = f["streams"] or {}
            fixed = {k: [tiers.lang_key(x) for x in st.get(k) or []] for k in ("audio", "subs")}
            if fixed == {k: list(st.get(k) or []) for k in ("audio", "subs")}:
                continue
            streams = tiers.Streams(**fixed)
            tier = tiers.measure(streams, f["ol"]).tier
            self.store.update("files", f["id"], {"streams": fixed, "tier": tier,
                                                 "covers": tiers.covers(streams, f["ol"])})
            n += 1
        return n

    def measure_file(self, path: str, title: dict, episode_id: int | None = None) -> dict:
        """Measure a local file for a title row. Returns row fields for `files` (no database write)."""
        st = os.stat(path)
        m = self._probe.measure(path, title.get("original_language"))
        return {"path": path, "size": st.st_size, "mtime": st.st_mtime,
                "scene_name": os.path.splitext(os.path.basename(path))[0],
                "streams": m["streams"].to_dict(), "tier": m["tier"], "covers": m["covers"],
                "duration": m["duration"], "measured_at": now(), "video": m["video"], "label": m["label"]}

    def record_file(self, title: dict, episode_id: int | None, path: str, origin: str = "library",
                    counts: dict | None = None) -> dict | None:
        """Make `path` the current file of the item, measuring it unless it is already known and unchanged."""
        counts = counts if counts is not None else {}
        try:
            st = os.stat(path)
        except OSError:
            return None
        s = self.store
        cur = s.current_file(title["id"], episode_id)
        if cur and cur["path"] != path:
            s.update("files", cur["id"], {"state": "deleted"})
            cur = None
        row = s.one("SELECT * FROM files WHERE path=? AND state='current'", (path,))
        if row is None:
            # A file that came back (restored from the archive, undeleted): reactivate its old row rather than
            # inserting a new one, so its history stays on one row; the size/mtime check below re-measures if it changed.
            gone = s.one("SELECT * FROM files WHERE path=? AND title_id=? AND state IN ('deleted','archived')"
                         " ORDER BY id DESC LIMIT 1", (path, title["id"]))
            if gone:
                s.update("files", gone["id"], {"state": "current", "episode_id": episode_id})
                s.event("restored", title["id"], episode_id, path=path, by="sync")
                counts["restored"] = counts.get("restored", 0) + 1
                row = {**gone, "state": "current", "episode_id": episode_id}
        if row and (row["title_id"], row["episode_id"]) != (title["id"], episode_id):
            s.update("files", row["id"], {"title_id": title["id"], "episode_id": episode_id})
            row.update(title_id=title["id"], episode_id=episode_id)
        if row and row["streams"] is not None and row["size"] == st.st_size and abs((row["mtime"] or 0) - st.st_mtime) < 1:
            counts["skipped"] = counts.get("skipped", 0) + 1
            return row
        fields = {"size": st.st_size, "mtime": st.st_mtime, "scene_name": os.path.splitext(os.path.basename(path))[0]}
        try:
            m = self.measure_file(path, title, episode_id)
            fields.update({k: m[k] for k in ("streams", "tier", "covers", "duration", "measured_at")})
            counts["measured"] = counts.get("measured", 0) + 1
            if self.pause:
                self._sleep(self.pause)
        except (probe_mod.ProbeError, OSError) as e:
            log.warning("could not measure %s: %s", path, e)
            counts["errors"] = counts.get("errors", 0) + 1
        if row:
            s.update("files", row["id"], fields)
            return {**row, **fields}
        fid = s.insert("files", {"title_id": title["id"], "episode_id": episode_id, "path": path, "origin": origin, **fields})
        return s.get("files", fid)

    # ---- titles
    def _unmatched(self, it: dict, counts: dict) -> None:
        counts["unmatched"] += 1
        key = it.get("path") or it.get("id") or ""
        if key not in self._warned:
            self._warned.add(key)
            log.warning("no TMDB id for %s (%s); skipped", it.get("name"), key)

    def _tmdb_id(self, it: dict, kind: str) -> int | None:
        if it["tmdb_id"]:
            return it["tmdb_id"]
        try:
            if it["imdb_id"]:
                found = self.tmdb.find_tmdb(imdb_id=it["imdb_id"], kind=kind)
                if found:
                    return found
            if it["tvdb_id"] and kind == "series":
                return self.tmdb.find_tmdb(tvdb_id=it["tvdb_id"])
        except Exception as e:  # noqa: BLE001
            log.warning("TMDB lookup failed for %s: %s", it.get("name"), e)
        return None

    def _upsert_title(self, kind: str, tmdb_id: int, it: dict, folder: str | None, counts: dict) -> tuple[dict, dict | None] | None:
        """(title row, fresh TMDB data or None). None when a new title cannot be fetched."""
        s = self.store
        old = s.title_by_tmdb(kind, tmdb_id)
        data = None
        if old is None or _stale(old.get("refreshed_at"), self.conf.tmdb_hours):
            try:
                data = self.tmdb.movie(tmdb_id) if kind == "movie" else self.tmdb.tv(tmdb_id)
            except Exception as e:  # noqa: BLE001
                log.warning("TMDB failed for %s %s: %s", kind, tmdb_id, e)
                counts["errors"] += 1
                if old is None:
                    return None
        row: dict = {"kind": kind, "tmdb_id": tmdb_id, "jellyfin_id": it["id"]}
        if folder:
            row["folder"] = folder
        if data:
            row.update({k: data[k] for k in ("imdb_id", "name", "original_name", "original_language", "year", "names",
                                            "local_names", "status", "release_date", "runtime") if k in data})
            row["imdb_id"] = data["imdb_id"] or it["imdb_id"]
            row["refreshed_at"] = now()
        if old is None:
            row["source"] = "library"
            row["wanted"] = int(kind == "series" and self.conf.follow_returning and data.get("status") == "Returning Series")
            counts["new_titles"] += 1
        tid = s.upsert_title(row)
        return s.get("titles", tid), data

    def _counts(self) -> dict:
        return dict.fromkeys(("movies", "series", "episodes", "new_titles", "measured", "skipped", "deleted",
                              "outside", "archived", "restored", "unmatched", "errors"), 0)

    def _inside(self, local: str) -> bool:
        """Is this local path a library file? Items elsewhere (/archives) are never touched, and neither are the
        .strm placeholders that stand in for archived files (/media/archived/…): the file is on the archive disk."""
        root = os.path.normpath(self.conf.library)
        p = os.path.normpath(local)
        if p.lower().endswith(".strm"):
            return False
        return p == root or p.startswith(root.rstrip("/") + "/")

    def _archive(self, title: dict, episode_id: int | None, counts: dict, path: str | None = None) -> None:
        """The item now lives outside the library (Jellyboost's archive, /archives): its current row, whose file is gone
        from here, becomes 'archived' (not 'deleted') so that a later restore finds it. An item first seen archived gets
        an 'archived' row at `path`, unmeasured: the archive disk is never read. Either way the item is had, not
        missing: grab never downloads it again (restoring is Jellyboost's job). Only the library disk is looked at."""
        s = self.store
        cur = s.current_file(title["id"], episode_id)
        # the current file is the one that moved when it is gone from here, or when the archive serves a file of the same
        # name: the library copy may still be there for a while (the mover drains it once no one reads it), and grab must
        # not upgrade it meanwhile. Another current file (a newer copy next to the archived one) stays current.
        moved = cur and (not os.path.exists(cur["path"])
                         or (path is not None and os.path.basename(cur["path"]) == os.path.basename(path)))
        if moved and os.path.isdir(self.conf.library):
            s.update("files", cur["id"], {"state": "archived"})
            s.event("archived", title["id"], episode_id, path=cur["path"], by="sync")
            counts["archived"] += 1
            return
        if path and not s.archived_file(title["id"], episode_id):
            s.insert("files", {"title_id": title["id"], "episode_id": episode_id, "path": path, "origin": "library",
                               "state": "archived", "scene_name": os.path.splitext(os.path.basename(path))[0]})
            counts["archived"] += 1

    def archived_now(self, title_id: int, episode_ids: list[int] | None = None) -> bool:
        """Whether Jellyboost has archived the item since the last sync (its archiving runs at night): the title is synced
        again from Jellyboost first. A movie, or any of the episodes, with an archived file and no current one."""
        try:
            self.sync_title(title_id)
        except Exception as e:  # noqa: BLE001 - Jellyboost down: what the last sync knew
            log.warning("sync of title %s before a download: %s", title_id, e)
        s = self.store
        return any(s.current_file(title_id, e) is None and s.archived_file(title_id, e) is not None
                   for e in (episode_ids or [None]))

    def sync_title(self, title_id: int) -> dict:
        """Sync one title from Jellyboost's Library: a movie by its item (jellyfin id, else TMDB id), a series with
        its episodes (seriesId). Same record logic as sync()."""
        counts = self._counts()
        t = self.store.get("titles", title_id)
        if not t:
            return counts
        movie = t["kind"] == "movie"
        for it in (self.jf.movies() if movie else self.jf.series()):
            if (t.get("jellyfin_id") and it["id"] == t["jellyfin_id"]) or it["tmdb_id"] == t["tmdb_id"]:
                (self._movie if movie else self._series)(it, counts)
                break
        else:
            log.info("title %s is not in Jellyboost's library", title_id)
        return counts

    def sync(self) -> dict:
        counts = self._counts()
        movies, series = self.jf.movies(), self.jf.series()  # a Jellyfin failure aborts before anything is touched
        for it in movies:
            try:
                self._movie(it, counts)
            except Exception:  # noqa: BLE001
                log.exception("movie sync failed: %s", it.get("name"))
                counts["errors"] += 1
        for it in series:
            try:
                self._series(it, counts)
            except Exception:  # noqa: BLE001
                log.exception("series sync failed: %s", it.get("name"))
                counts["errors"] += 1
        self._vanished(counts)
        log.info("library sync: %s", counts)
        self.store.event("scanned", **counts)
        return counts

    def _movie(self, it: dict, counts: dict) -> None:
        if not it["path"]:
            return
        tmdb_id = self._tmdb_id(it, "movie")
        if not tmdb_id:
            return self._unmatched(it, counts)
        local = self.conf.library_path(it["path"])
        outside = not self._inside(local)
        res = self._upsert_title("movie", tmdb_id, it, None if outside else os.path.dirname(local), counts)
        if not res:
            return
        counts["movies"] += 1
        if outside:
            counts["outside"] += 1
            return self._archive(res[0], None, counts, local)
        self.record_file(res[0], None, local, "library", counts)

    def _series(self, it: dict, counts: dict) -> None:
        tmdb_id = self._tmdb_id(it, "series")
        if not tmdb_id:
            return self._unmatched(it, counts)
        res = self._upsert_title("series", tmdb_id, it, None, counts)
        if not res:
            return
        title, data = res
        counts["series"] += 1
        s = self.store
        new_ids: set[int] = set()

        def ensure(season: int, ep: int, fields: dict) -> int:
            old = s.one("SELECT id FROM episodes WHERE title_id=? AND season=? AND episode=?", (title["id"], season, ep))
            if old:
                s.update("episodes", old["id"], fields)
                return old["id"]
            eid = s.upsert_episode(title["id"], season, ep, fields)
            new_ids.add(eid)
            return eid

        for sn in (data or {}).get("seasons", []):
            for e in sn["episodes"]:
                ensure(sn["season"], e["episode"], {"name": e["name"], "air_date": e["air_date"]})
        folder, files = None, []
        for e in self.jf.episodes(it["id"]):
            if not e["season"] or e["episode"] is None or not e["path"]:  # season 0 and unnumbered are ignored
                continue
            known = s.one("SELECT 1 FROM episodes WHERE title_id=? AND season=? AND episode=?",
                          (title["id"], e["season"], e["episode"]))
            eid = ensure(e["season"], e["episode"], {"jellyfin_id": e["id"], **({} if known else {"name": e["name"]})})
            local = self.conf.library_path(e["path"])
            if not self._inside(local):
                counts["outside"] += 1
                self._archive(title, eid, counts, local)
                continue
            f = self.record_file(title, eid, local, "library", counts)
            if f:
                files.append((e["season"], e["episode"]))
                if folder is None:
                    d = os.path.dirname(local)
                    folder = os.path.dirname(d) if SEASON_DIR.match(os.path.basename(d)) else d
        counts["episodes"] += len(files)
        if not folder and it["path"] and self._inside(self.conf.library_path(it["path"])):
            folder = self.conf.library_path(it["path"])
        if folder:
            s.update("titles", title["id"], {"folder": folder})
        if files and title["wanted"]:
            # following means the episodes from now on, not the back catalogue after the newest file on disk
            # (PAW Patrol: 173 old episodes); older ones come only when asked for (POST /titles with seasons)
            newest, since = max(files), _followed_since(title)
            for eid in new_ids:
                ep = s.get("episodes", eid)
                if ((ep["season"], ep["episode"]) > newest and ep["season"] > 0 and (ep["air_date"] or "9999") >= since
                        and not s.current_file(title["id"], eid) and not s.archived_file(title["id"], eid)):
                    s.update("episodes", eid, {"wanted": 1})

    def _vanished(self, counts: dict) -> None:
        """Current files whose path is gone from disk become 'deleted' (only when the library is mounted)."""
        if not os.path.isdir(self.conf.library):
            return
        for f in self.store.q("SELECT id, title_id, episode_id, path FROM files WHERE state='current'"):
            if not os.path.exists(f["path"]):
                self.store.update("files", f["id"], {"state": "deleted"})
                self.store.event("deleted", f["title_id"], f["episode_id"], path=f["path"], by="sync")
                counts["deleted"] += 1
