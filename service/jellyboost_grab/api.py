"""The HTTP API: JSON over ThreadingHTTPServer with a bearer token. Camel-case keys, `{error}` on failure.

`Api.handle()` is the whole router and takes plain values, so tests call it without a socket. The
builders (title_summary, file_summary, download_json…) are pure functions of store rows."""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qs, urlsplit

from . import __version__, tiers

from . import store as st
from .align import AlignJobs
from .search import site_problems
from .config import Conf
from . import settings as st_settings
from .settings import Settings

log = logging.getLogger("jellyboost-grab.api")

ACTIVE = ("queued", "downloading", "completed", "importing")
DONE = ("imported", "rejected", "failed", "removed")
MAX_BODY = 1 << 20


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


# ---------------------------------------------------------------- pure builders
def _dict(v) -> dict | None:
    return v.to_dict() if hasattr(v, "to_dict") else v


def file_summary(f: dict, conf: Conf) -> dict:
    return {"id": f["id"], "path": conf.jellyfin_path(f["path"]), "size": f.get("size"),
            "sceneName": f.get("scene_name"), "streams": _dict(f.get("streams")), "tier": f.get("tier"),
            "tierLabel": tiers.label(f.get("tier")), "covers": f.get("covers"), "state": f["state"],
            "measuredAt": f.get("measured_at"), "episodeId": f.get("episode_id"), "origin": f.get("origin"),
            "replacedAt": f.get("replaced_at")}


def is_aired(air_date: str | None, today: str) -> bool:
    return bool(air_date) and air_date[:10] <= today


def title_summary(t: dict, agg: dict, today: str) -> dict:
    """agg: {eps: {total, aired, wanted}, files: {n, onDisk, worst}, downloads: int, searching: bool}."""
    eps, files = agg.get("eps") or {}, agg.get("files") or {}
    if t["kind"] == "movie":
        counts = {"total": 1, "aired": int(is_aired(t.get("release_date"), today)),
                  "onDisk": int(bool(files.get("n"))), "wanted": int(bool(t.get("wanted")))}
        available = bool(counts["aired"])
    else:
        counts = {"total": eps.get("total") or 0, "aired": eps.get("aired") or 0,
                  "onDisk": files.get("onDisk") or 0, "wanted": eps.get("wanted") or 0}
        available = counts["aired"] > 0
    tier = files.get("worst")  # series: the worst tier among its files
    return {"id": t["id"], "kind": t["kind"], "tmdbId": t["tmdb_id"], "imdbId": t.get("imdb_id"), "name": t["name"],
            "year": t.get("year"), "originalLanguage": t.get("original_language"), "status": t.get("status"),
            "releaseDate": t.get("release_date"), "available": available, "wanted": bool(t.get("wanted")),
            "source": t["source"], "addedAt": t.get("added_at"), "requestedBy": t.get("requested_by"), "hasFile": bool(files.get("n")), "tier": tier,
            "tierLabel": tiers.label(tier) if files.get("n") else None, "episodes": counts,
            "searching": bool(agg.get("searching")), "downloading": bool(agg.get("downloads")),
            "upgradeRequested": agg.get("upgrades") or 0,
            # relative to what exists: a dub language without any dub counts as met (tiers.effective_of)
            "effectiveTier": tiers.effective_of(tier, t) if files.get("n") else None,
            "dubs": tiers.dubs_json(t)}


def episodes_label(eps: list[dict]) -> str | None:
    """What a download covers, for people: S01E02, S01 (10 episodes), S01-S02 (20 episodes); None for a movie."""
    if not eps:
        return None
    if len(eps) == 1:
        return f"S{eps[0]['season']:02d}E{eps[0]['episode']:02d}"
    seasons = sorted({e["season"] for e in eps})
    span = f"S{seasons[0]:02d}" + (f"-S{seasons[-1]:02d}" if len(seasons) > 1 else "")
    return f"{span} ({len(eps)} episodes)"


def seasons_json(episodes: list[dict], on_disk: set[int], today: str) -> list[dict]:
    """episodes: rows with id, season, air_date, wanted. `wanted` is true when any episode of the season is."""
    by: dict[int, dict] = {}
    for e in episodes:
        s = by.setdefault(e["season"], {"season": e["season"], "wanted": False, "episodes": 0, "aired": 0, "onDisk": 0})
        s["episodes"] += 1
        s["aired"] += int(is_aired(e.get("air_date"), today))
        s["onDisk"] += int(e["id"] in on_disk)
        s["wanted"] = s["wanted"] or bool(e.get("wanted"))
    return [by[k] for k in sorted(by)]


def episode_json(e: dict, file: dict | None) -> dict:
    return {"id": e["id"], "season": e["season"], "episode": e["episode"], "name": e.get("name"),
            "airDate": e.get("air_date"), "wanted": bool(e.get("wanted")), "file": file}


def _progress(d: dict) -> float:
    """Percentage 0-100. The store keeps the ratio 0-1 (downloads.poll divides Deluge's 0-100 by 100)."""
    if d["state"] in ("completed", "importing", "imported"):
        return 100.0
    return round(min(max(float(d.get("progress") or 0), 0.0), 1.0) * 100, 2)


def download_json(d: dict) -> dict:
    rel = d.get("release") if isinstance(d.get("release"), dict) else {}
    exp = d.get("expected") if isinstance(d.get("expected"), dict) else {}
    progress, size = _progress(d), d.get("size")
    return {"id": d["id"], "titleId": d["title_id"], "episodeIds": d.get("episode_ids") or [], "purpose": d["purpose"],
            "title": rel.get("title"), "indexer": d.get("indexer"), "state": d["state"], "progress": progress,
            "size": size, "sizeLeft": None if size is None else max(size - int(size * progress / 100), 0), "rate": d.get("rate"),
            "eta": d.get("eta"), "expectedTier": exp.get("likelyTier"), "expectedTierLabel": exp.get("likelyLabel"),
            "searchId": d.get("search_id"), "addedAt": d.get("added_at"), "error": d.get("error")}


def search_summary(s: dict) -> dict:
    dec = s.get("decision") if isinstance(s.get("decision"), dict) else {}
    pick = dec.get("pick") if isinstance(dec.get("pick"), dict) else None
    return {"id": s["id"], "titleId": s["title_id"], "season": s.get("season"), "episode": s.get("episode"),
            "at": s["at"], "reason": s.get("reason"), "outcome": s.get("outcome"),
            "candidates": len(dec.get("candidates") or []), "pick": pick.get("title") if pick else None,
            "plan": plan_summary(dec.get("plan"))}


def plan_summary(plan) -> dict | None:
    """A combination plan in a line: the tier it would reach and the tracks each donor gives."""
    if not isinstance(plan, dict):
        return None
    return {"likelyLabel": plan.get("likelyLabel"), "gain": plan.get("gain"), "carriedOut": plan.get("carriedOut"),
            "base": (plan.get("base") or {}).get("title"),
            "donors": [{"title": d.get("title"), "tracks": d.get("tracks")} for d in plan.get("donors") or []]}


def search_json(s: dict, download_id: int | None = None) -> dict:
    """The summary plus the stored decision (target, candidates, counts, pick, plan…) and the download started from it (or null)."""
    dec = s.get("decision") if isinstance(s.get("decision"), dict) else {}
    return {**search_summary(s), **dec} | {"id": s["id"], "downloadId": download_id}


def event_json(e: dict) -> dict:
    return {"id": e["id"], "at": e["at"], "kind": e["kind"], "titleId": e.get("title_id"),
            "episodeId": e.get("episode_id"), "downloadId": e.get("download_id"), "data": e.get("data")}


def prior_rates(priors: list, group: str | None = None) -> list[dict]:
    """Per group and class: n files and the share of them holding each feature."""
    acc: dict[tuple, dict] = {}
    for p in priors:
        g = (p.group or "").lower()
        if group and g != group.lower():
            continue
        a = acc.setdefault((g, p.lang_class), {"group": p.group, "class": p.lang_class, "n": 0, "sums": {}})
        a["n"] += 1
        for k, v in p.feats.items():
            a["sums"][k] = a["sums"].get(k, 0) + int(bool(v))
    return [{"group": a["group"], "class": a["class"], "n": a["n"],
             "rates": {k: round(v / a["n"], 3) for k, v in sorted(a["sums"].items())}}
            for _, a in sorted(acc.items(), key=lambda kv: (kv[0][0], str(kv[0][1])))]


def sidecars(path: str) -> list[str]:
    """Subtitle files next to a video that carry its name: `<name>.en.srt`, `<name>.srt`."""
    folder, name = os.path.split(path)
    stem = name.rsplit(".", 1)[0] + "."
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return [os.path.join(folder, n) for n in sorted(names)
            if n.startswith(stem) and n.rsplit(".", 1)[-1].lower() in tiers.SUB_EXT]


# ---------------------------------------------------------------- the service
def _flag(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _int(v, what: str) -> int:
    try:
        if isinstance(v, bool):
            raise ValueError
        return int(v)
    except (TypeError, ValueError):
        raise ApiError(400, f"{what} must be an integer") from None


class Api:
    def __init__(self, conf: Conf, store: st.Store, scheduler, searcher, downloads, importer, library,
                 jellyboost=None, prowlarr=None, deluge=None, health_ttl: float = 10, degraded: list[str] | None = None,
                 settings: Settings | None = None):
        self.conf, self.store = conf, store
        self.settings = settings or Settings(conf, store)
        self.scheduler, self.searcher, self.downloads = scheduler, searcher, downloads
        self.importer, self.library = importer, library
        self.degraded = list(degraded or [])  # reasons the service runs with less than all its parts
        self.pings = {"jellyboost": jellyboost and jellyboost.status, "prowlarr": prowlarr and prowlarr.ping,
                      "deluge": deluge and deluge.connected}
        self._health_ttl, self._pinged, self._ping_at = health_ttl, {}, 0.0
        self.routes: list[tuple[str, re.Pattern, Callable]] = []
        for method, pattern, fn in [
            ("GET", r"/health", self.health),
            ("GET", r"/titles", self.titles),
            ("POST", r"/titles", self.title_request),
            ("GET", r"/titles/(\d+)", self.title),
            ("PATCH", r"/titles/(\d+)", self.title_patch),
            ("POST", r"/titles/(\d+)/search", self.title_search),
            ("GET", r"/titles/(\d+)/files", self.title_files),
            ("POST", r"/titles/(\d+)/rescan", self.title_rescan),
            ("GET", r"/searches", self.searches),
            ("GET", r"/searches/(\d+)", self.search),
            ("DELETE", r"/files/(\d+)", self.file_delete),
            ("POST", r"/files/(\d+)/restore", self.file_restore),
            ("POST", r"/lookup", self.lookup),
            ("GET", r"/downloads", self.download_list),
            ("DELETE", r"/downloads/(\d+)", self.download_delete),
            ("GET", r"/events", self.events),
            ("GET", r"/settings", self.settings_get),
            ("PATCH", r"/settings", self.settings_patch),
            ("POST", r"/settings/preview", self.settings_preview),
            ("GET", r"/seeding", self.seeding),
            ("DELETE", r"/seeding/(\d+)", self.seeding_stop),
            ("GET", r"/wanted", self.wanted),
            ("POST", r"/titles/(\d+)/stop", self.title_stop),
            ("POST", r"/titles/(\d+)/dub", self.title_dub),
            ("POST", r"/titles/(\d+)/french-dub", self.title_french_dub),  # 1.5.5
            ("POST", r"/titles/(\d+)/upgrade", self.title_upgrade),
            ("DELETE", r"/titles/(\d+)/upgrade", self.title_upgrade_cancel),
            ("GET", r"/reliability", self.reliability),
            ("GET", r"/priors", self.priors),
        ]:
            self.routes.append((method, re.compile(pattern + "$"), fn))

    # ---- routing
    def authorized(self, header: str | None) -> bool:
        prefix = "Bearer "
        if not header or not header.startswith(prefix) or not self.conf.token:
            return False
        return hmac.compare_digest(header[len(prefix):].strip().encode(), self.conf.token.encode())

    def handle(self, method: str, target: str, body: bytes = b"", auth: str | None = None) -> tuple[int, object]:
        url = urlsplit(target)
        path = url.path.rstrip("/") or "/"
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            if path != "/health" and not self.authorized(auth):
                raise ApiError(401, "missing or wrong bearer token")
            matched = False
            for m, pattern, fn in self.routes:
                hit = pattern.match(path)
                if not hit:
                    continue
                matched = True
                if m == method:
                    data = self._json(body) if method in ("POST", "PATCH") else {}
                    return 200, fn(*[int(g) for g in hit.groups()], q=query, b=data)
            raise ApiError(405 if matched else 404, "method not allowed" if matched else f"no such call: {path}")
        except ApiError as e:
            return e.status, {"error": e.message}
        except LookupError as e:
            return 404, {"error": str(e).strip("'\"") or "not found"}
        except ValueError as e:
            return 400, {"error": str(e)}
        except Exception as e:  # noqa: BLE001 - one bad request must not kill the server
            log.exception("%s %s failed", method, target)
            return 500, {"error": f"{type(e).__name__}: {e}"}

    @staticmethod
    def _json(body: bytes) -> dict:
        if not body.strip():
            return {}
        try:
            data = json.loads(body)
        except ValueError:
            raise ApiError(400, "body is not valid JSON") from None
        if not isinstance(data, dict):
            raise ApiError(400, "body must be a JSON object")
        return data

    # ---- helpers
    def _today(self) -> str:
        return st.now()[:10]

    def _title_row(self, title_id: int) -> dict:
        t = self.store.get("titles", title_id)
        if not t:
            raise ApiError(404, f"no title {title_id}")
        return t

    def _aggregates(self, only: int | None = None) -> dict[int, dict]:
        s, today, now = self.store, self._today(), st.now()
        cond, arg = ("WHERE title_id=?", (only,)) if only else ("", ())
        join = (" AND " if cond else " WHERE ")
        out: dict[int, dict] = {}
        for r in s.q("SELECT title_id, COUNT(*) total, SUM(air_date IS NOT NULL AND substr(air_date,1,10)<=?) aired,"
                     f" SUM(wanted) wanted FROM episodes {cond} GROUP BY title_id", (today, *arg)):
            out.setdefault(r["title_id"], {})["eps"] = r
        for r in s.q("SELECT title_id, COUNT(*) n, COUNT(episode_id) onDisk, MAX(tier) worst FROM files"
                     f" {cond}{join}state='current' GROUP BY title_id", arg):
            out.setdefault(r["title_id"], {})["files"] = r
        for r in s.q(f"SELECT title_id, COUNT(*) n FROM downloads {cond}{join}state IN ({','.join('?' * len(ACTIVE))})"
                     " GROUP BY title_id", (*arg, *ACTIVE)):
            out.setdefault(r["title_id"], {})["downloads"] = r["n"]
        for r in s.q(f"SELECT DISTINCT title_id FROM schedule {cond}{join}next_at<=?", (*arg, now)):
            out.setdefault(r["title_id"], {})["searching"] = True
        for r in s.q(f"SELECT title_id, COUNT(*) n FROM schedule {cond}{join}upgrade_at IS NOT NULL GROUP BY title_id", arg):
            out.setdefault(r["title_id"], {})["upgrades"] = r["n"]
        return out

    def _downloads_json(self, rows: list[dict]) -> list[dict]:
        """download_json plus the title's name, the episodes in a line and whether the indexer is a private tracker."""
        names = {t["id"]: t["name"] for t in self.store.q(
            f"SELECT id, name FROM titles WHERE id IN ({','.join('?' * len(rows))})", tuple(d["title_id"] for d in rows))} \
            if rows else {}
        ids = sorted({i for d in rows for i in (d.get("episode_ids") or [])})
        eps = {e["id"]: e for e in self.store.q(
            f"SELECT id, season, episode FROM episodes WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))} if ids else {}
        return [download_json(d) | {"titleName": names.get(d["title_id"]), "private": self.conf.private(d.get("indexer")),
                                    "episodes": episodes_label(sorted((eps[i] for i in d.get("episode_ids") or [] if i in eps),
                                                                      key=lambda e: (e["season"], e["episode"])))}
                for d in rows]

    def _summary(self, t: dict, aggs: dict[int, dict]) -> dict:
        return title_summary(t, aggs.get(t["id"], {}), self._today())

    def _title_json(self, title_id: int) -> dict:
        t = self._title_row(title_id)
        today = self._today()
        out = self._summary(t, self._aggregates(title_id))
        eps = self.store.q("SELECT * FROM episodes WHERE title_id=? ORDER BY season, episode", (title_id,))
        files = {f["episode_id"]: f for f in self.store.q(
            "SELECT * FROM files WHERE title_id=? AND state='current' AND episode_id IS NOT NULL", (title_id,))}
        out["episodes"] = [episode_json(e, file_summary(files[e["id"]], self.conf) if e["id"] in files else None)
                           for e in eps]
        out["seasons"] = seasons_json(eps, set(files), today)
        out["downloads"] = self._downloads_json(self.store.q(
            f"SELECT * FROM downloads WHERE title_id=? AND state IN ({','.join('?' * len(ACTIVE))}) ORDER BY id",
            (title_id, *ACTIVE)))
        out["schedule"] = [{"season": r["season"], "episode": r["episode"], "nextAt": r["next_at"],
                            "attempts": r["attempts"], "lastAt": r["last_at"], "lastOutcome": r["last_outcome"],
                            "upgradeRequestedAt": r["upgrade_at"]}
                           for r in self.store.q("SELECT * FROM schedule WHERE title_id=? ORDER BY season, episode",
                                                 (title_id,))]
        return out

    def _schedule_now(self, title_id: int, season: int, episode: int) -> None:
        now = st.now()
        self.store.x("INSERT INTO schedule(title_id,season,episode,next_at) VALUES(?,?,?,?)"
                     " ON CONFLICT(title_id,season,episode) DO UPDATE SET next_at=excluded.next_at",
                     (title_id, season, episode, now))

    def _under_roots(self, path: str) -> bool:
        roots = [self.conf.library, self.conf.import_root, self.conf.undo_dir]
        real = os.path.realpath(path)
        return any(r and real.startswith(os.path.realpath(r).rstrip("/") + "/") for r in roots)

    # ---- calls
    def _ping(self) -> dict:
        if time.monotonic() - self._ping_at > self._health_ttl:
            for name, fn in self.pings.items():
                try:
                    self._pinged[name] = (fn() if name == "jellyboost" else bool(fn())) if fn else None
                except Exception:  # noqa: BLE001
                    self._pinged[name] = "down" if name == "jellyboost" else False
            self._ping_at = time.monotonic()
        return self._pinged

    def health(self, q, b) -> dict:
        s = self.store
        return {"ok": True, **self._ping(), "titles": s.one("SELECT COUNT(*) n FROM titles")["n"],
                "files": s.one("SELECT COUNT(*) n FROM files WHERE state='current'")["n"],
                "downloadsActive": s.one(f"SELECT COUNT(*) n FROM downloads WHERE state IN "
                                         f"({','.join('?' * len(ACTIVE))})", ACTIVE)["n"],
                "dryRun": self.conf.dry_run, "degraded": self.degraded + site_problems(s), "version": __version__,
                "align": AlignJobs(os.path.join(self.conf.combine_dir, "jobs")).worker()}

    def titles(self, q, b) -> list[dict]:
        where, args = [], []
        if q.get("kind"):
            if q["kind"] not in ("movie", "series"):
                raise ApiError(400, "kind must be movie or series")
            where.append("kind=?")
            args.append(q["kind"])
        if q.get("tmdb"):
            where.append("tmdb_id=?")
            args.append(_int(q["tmdb"], "tmdb"))
        if q.get("wanted") is not None:
            where.append("wanted=?")
            args.append(int(_flag(q["wanted"])))
        rows = self.store.q("SELECT * FROM titles" + (" WHERE " + " AND ".join(where) if where else "")
                            + " ORDER BY name COLLATE NOCASE, year", tuple(args))
        aggs = self._aggregates()
        return [self._summary(t, aggs) for t in rows]

    def title(self, title_id, q, b) -> dict:
        return self._title_json(title_id)

    def title_request(self, q, b) -> dict:
        kind = b.get("kind")
        if kind not in ("movie", "series"):
            raise ApiError(400, "kind must be movie or series")
        tmdb_id = _int(b.get("tmdbId"), "tmdbId")
        seasons = [_int(x, "seasons") for x in (b.get("seasons") or [])]
        follow = b.get("follow")
        t = self.scheduler.request(kind, tmdb_id, seasons, b.get("requestedBy"))
        title_id = t["id"] if isinstance(t, dict) else int(t)
        if follow is not None and kind == "series":
            self.store.update("titles", title_id, {"wanted": int(bool(follow))})
        return self._title_json(title_id)

    def title_patch(self, title_id, q, b) -> dict:
        t = self._title_row(title_id)
        s = self.store
        for k in b:
            if k not in ("wanted", "follow", "seasons", "episodes"):
                raise ApiError(400, f"unknown field {k}")
        eps = {e["id"]: e for e in s.q("SELECT id, season, episode FROM episodes WHERE title_id=?", (title_id,))}

        def want(ids: list[int], on: bool) -> None:
            for i in ids:
                s.update("episodes", i, {"wanted": int(on)})
                if on:
                    self._schedule_now(title_id, eps[i]["season"], eps[i]["episode"])

        if "wanted" in b:
            on = bool(b["wanted"])
            s.update("titles", title_id, {"wanted": int(on)})
            if t["kind"] == "movie":
                if on:
                    self._schedule_now(title_id, st.MOVIE, st.MOVIE)
            else:
                want(list(eps), on)
        if "follow" in b and t["kind"] == "series":
            s.update("titles", title_id, {"wanted": int(bool(b["follow"]))})
        for key, flag in (b.get("seasons") or {}).items():
            want([i for i, e in eps.items() if e["season"] == _int(key, "season")], bool(flag))
        for key, flag in (b.get("episodes") or {}).items():
            i = _int(key, "episode id")
            if i not in eps:
                raise ApiError(404, f"episode {i} is not an episode of title {title_id}")
            want([i], bool(flag))
        return self._title_json(title_id)

    def title_search(self, title_id, q, b) -> dict:
        self._title_row(title_id)
        season = _int(b["season"], "season") if b.get("season") is not None else None
        episode = _int(b["episode"], "episode") if b.get("episode") is not None else None
        if episode is not None and season is None:
            raise ApiError(400, "episode needs a season")
        found = self.searcher.decide(title_id, season=season, episode=episode, reason="manual")
        out = search_json(found, self._search_download(found["id"]))
        if b.get("download"):
            if self.conf.dry_run:
                out["dryRun"] = True
            elif out.get("pick"):
                started = self.searcher.grab(found["id"])
                out["downloadId"] = started["downloadId"] if started else None
        return out

    def _search_download(self, search_id: int) -> int | None:
        """The newest download started from this search."""
        row = self.store.one("SELECT id FROM downloads WHERE search_id=? ORDER BY id DESC LIMIT 1", (search_id,))
        return row["id"] if row else None

    def title_files(self, title_id, q, b) -> list[dict]:
        self._title_row(title_id)
        return [file_summary(f, self.conf) for f in self.store.q(
            "SELECT * FROM files WHERE title_id=? AND state IN ('current','replaced','archived')"
            " ORDER BY episode_id, state, id", (title_id,))]

    def title_rescan(self, title_id, q, b) -> dict:
        t = self._title_row(title_id)
        done = gone = 0
        try:  # files that came back (restored from the archive) are picked up first, from Jellyboost's view
            self.library.sync_title(title_id)
        except Exception as e:  # noqa: BLE001
            log.warning("rescan of title %s: Jellyboost sync failed: %s", title_id, e)
        for f in self.store.q("SELECT * FROM files WHERE title_id=? AND state='current'", (title_id,)):
            if not os.path.exists(f["path"]):
                self.store.update("files", f["id"], {"state": "deleted"})
                gone += 1
                continue
            m = self.library.measure_file(f["path"], t, f["episode_id"]) or {}
            streams = _dict(m.get("streams"))
            stat = os.stat(f["path"])
            self.store.update("files", f["id"], {
                "streams": streams, "tier": m.get("tier"), "covers": m.get("covers"), "duration": m.get("duration"),
                "size": stat.st_size, "mtime": stat.st_mtime, "measured_at": st.now()})
            done += 1
        self.store.event("scanned", title_id, rescanned=done, gone=gone)
        return {"measured": done, "missing": gone, "files": self.title_files(title_id, q, b)}

    def searches(self, q, b) -> list[dict]:
        limit = min(_int(q.get("limit", 50), "limit"), 500)
        where, args = [], []
        if q.get("titleId"):
            where.append("title_id=?")
            args.append(_int(q["titleId"], "titleId"))
        if _flag(q.get("plans", "0")):  # only the searches that recorded a combination plan
            where.append("json_extract(decision, '$.plan') IS NOT NULL")
        sql = "SELECT * FROM searches" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
        return [search_summary(r) for r in self.store.q(sql, (*args, limit))]

    def search(self, search_id, q, b) -> dict:
        s = self.store.get("searches", search_id)
        if not s:
            raise ApiError(404, f"no search {search_id}")
        return search_json(s, self._search_download(search_id))

    def file_delete(self, file_id, q, b) -> dict:
        f = self.store.get("files", file_id)
        if not f:
            raise ApiError(404, f"no file {file_id}")
        if f["state"] == "deleted":
            raise ApiError(409, "file is already deleted")
        keep = _flag(q.get("keep", "0"))
        removed: list[str] = []
        if not keep:
            if self.conf.dry_run:
                raise ApiError(409, "dry run: nothing is deleted from disk (use ?keep=1 to only forget the file)")
            main = f["undo_path"] if f["state"] == "replaced" else f["path"]
            if not main:
                raise ApiError(409, "the file has no path on disk (use ?keep=1)")
            doomed = [main, *sidecars(main)]
            for p in doomed:
                if not self._under_roots(p):
                    raise ApiError(409, f"refusing to delete outside the library: {p}")
            for p in doomed:
                try:
                    os.remove(p)
                    removed.append(p)
                except FileNotFoundError:
                    pass
        self.store.update("files", file_id, {"state": "deleted"})
        if f["state"] == "current":  # the item no longer wants a file
            if f["episode_id"] is None:
                self.store.update("titles", f["title_id"], {"wanted": 0})
            else:
                self.store.update("episodes", f["episode_id"], {"wanted": 0})
        self.store.event("deleted", f["title_id"], f["episode_id"], f["download_id"], file_id=file_id,
                         path=f["path"], kept=keep, removed=len(removed))
        return {"id": file_id, "state": "deleted", "removed": [self.conf.jellyfin_path(p) for p in removed]}

    def file_restore(self, file_id, q, b) -> dict:
        f = self.store.get("files", file_id)
        if not f:
            raise ApiError(404, f"no file {file_id}")
        if f["state"] != "replaced":
            raise ApiError(409, "only a replaced file can be restored")
        if not f.get("undo_path") or not os.path.exists(f["undo_path"]):
            raise ApiError(409, "the replaced file is no longer in the undo folder")
        if self.conf.dry_run:
            raise ApiError(409, "dry run: nothing is moved in the library")
        self.importer.restore(file_id)
        return file_summary(self.store.get("files", file_id), self.conf)

    def lookup(self, q, b) -> list[dict]:
        paths = b.get("paths")
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise ApiError(400, "paths must be a list of strings")
        out = []
        for p in paths:
            f = self.store.one("SELECT * FROM files WHERE path=? AND state='current'", (self.conf.library_path(p),))
            row = {"path": p, "titleId": None, "episodeId": None, "fileId": None, "tier": None, "tierLabel": None,
                   "streams": None, "covers": None, "effectiveTier": None}
            if f:
                t = self.store.get("titles", f["title_id"]) or {}
                row.update(titleId=f["title_id"], episodeId=f["episode_id"], fileId=f["id"], tier=f["tier"],
                           tierLabel=tiers.label(f["tier"]), streams=_dict(f["streams"]), covers=f["covers"],
                           effectiveTier=tiers.effective_of(f["tier"], t))
            out.append(row)
        return out

    def download_list(self, q, b) -> list[dict]:
        state = q.get("state", "active")
        if state not in ("active", "all"):
            raise ApiError(400, "state must be active or all")
        where, args = [], []
        if state == "active":
            where.append(f"state IN ({','.join('?' * len(ACTIVE))})")
            args += ACTIVE
        if q.get("titleId"):
            where.append("title_id=?")
            args.append(_int(q["titleId"], "titleId"))
        rows = self.store.q("SELECT * FROM downloads" + (" WHERE " + " AND ".join(where) if where else "")
                            + " ORDER BY id DESC LIMIT 500", tuple(args))
        return self._downloads_json(rows)

    def download_delete(self, download_id, q, b) -> dict:
        d = self.store.get("downloads", download_id)
        if not d:
            raise ApiError(404, f"no download {download_id}")
        if d["state"] in DONE:
            raise ApiError(409, f"download is already {d['state']}")
        self.downloads.remove(download_id, blocklist=_flag(q.get("blocklist", "0")), reason="removed through the API")
        return self._downloads_json([self.store.get("downloads", download_id)])[0]

    def events(self, q, b) -> list[dict]:
        if q.get("latest"):  # the newest n, oldest first (the dashboard)
            n = max(1, min(_int(q["latest"], "latest"), 1000))
            return [event_json(e) for e in reversed(self.store.q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (n,)))]
        limit = max(1, min(_int(q.get("limit", 200), "limit"), 1000))
        return [event_json(e) for e in self.store.events(_int(q.get("after", 0), "after"), limit)]

    def reliability(self, q, b) -> dict:
        kind = q.get("kind")
        if kind not in (None, "group", "indexer"):
            raise ApiError(400, "kind must be group or indexer")
        return self.store.reliability(kind)

    def priors(self, q, b) -> list[dict]:
        return prior_rates(self.store.priors_list(), q.get("group"))

    # ---- the dashboard
    def settings_get(self, q, b) -> dict:
        return {**self.settings.get(), "ladder": tiers.describe()}

    def settings_patch(self, q, b) -> dict:
        return {**self.settings.patch(b), "ladder": tiers.describe()}

    def settings_preview(self, q, b) -> dict:
        """What the tier lists {dubLanguages, subLanguages} would move, without saving: {files, titles (whose tier
        changes), floor, belowBest (then), floorNow, belowBestNow, ladder}. 400 for lists that cannot make a ladder."""
        lad = tiers.make_ladder(b.get("dubLanguages", self.conf.dub_languages),
                                b.get("subLanguages", self.conf.sub_languages))
        now = st_settings.rank_again(self.store, dry=True)
        then = st_settings.rank_again(self.store, lad, dry=True)
        return {**then, "floorNow": now["floor"], "belowBestNow": now["belowBest"], "ladder": tiers.describe(lad)}

    def seeding(self, q, b) -> dict:
        """Finished downloads whose torrent is still in Deluge (a private one seeding), and Deluge's queue."""
        deluge, conf = getattr(self.downloads, "deluge", None), self.conf
        torrents, info = {}, None
        try:
            torrents = deluge.torrents()
            cfg = deluge.queue() or {}
            states = [t.get("state") for t in torrents.values()]
            info = {"connected": True, "maxActiveSeeding": cfg.get("max_active_seeding"),
                    "seeding": states.count("Seeding"), "queued": states.count("Queued"),
                    "freeGb": round(deluge.free_space(conf.downloads_deluge) / 1e9, 1), "minFreeGb": conf.seed_min_free_gb}
        except Exception as e:  # noqa: BLE001 - Deluge down: the page still shows
            log.info("seeding: Deluge: %s", e)
        rows = self.store.q(
            f"SELECT * FROM downloads d WHERE state IN ({','.join('?' * len(DONE))}) AND info_hash IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM kv WHERE key='dl:'||d.id||':cleaned') ORDER BY id DESC", DONE)
        rows = [r for r in rows if r["info_hash"].lower() in torrents]
        out = []
        for d, j in zip(rows, self._downloads_json(rows)):
            t = torrents[d["info_hash"].lower()]
            met = self.downloads.minimum_met(t) if j["private"] else True
            if not j["private"]:
                status = "Removed at the next check"
            elif not met:
                status = f"Seeds at least until {conf.private_seed_hours:g} h or ratio {conf.private_seed_ratio:.1f}"
            elif t.get("state") in self.downloads.SEEDING_STATES:
                status = "Minimum met: seeds until Deluge queues it or the disk runs low"
            else:
                status = "Minimum met, no longer seeding: removed at the next check"
            out.append({"downloadId": d["id"], "titleId": d["title_id"], "titleName": j["titleName"],
                        "episodes": j["episodes"], "release": j["title"], "indexer": d.get("indexer"),
                        "private": j["private"], "state": t.get("state"), "ratio": round(float(t.get("ratio") or 0), 2),
                        "seedingHours": round(float(t.get("seeding_time") or 0) / 3600, 1),
                        "size": t.get("total_wanted"), "uploaded": t.get("total_uploaded"), "addedAt": d.get("added_at"),
                        "minimumMet": met, "status": status})
        return {"deluge": info, "torrents": out}

    def seeding_stop(self, download_id, q, b) -> dict:
        d = self.store.get("downloads", download_id)
        if not d:
            raise ApiError(404, f"no download {download_id}")
        if d["state"] not in DONE:
            raise ApiError(409, "the download is not finished: cancel it instead")
        self.downloads.stop_seeding(download_id)
        return {"removed": True}

    def wanted(self, q, b) -> list[dict]:
        """Titles grab works on: something wanted and missing, an upgrade asked for, or a download running."""
        s, today = self.store, self._today()
        per: dict[int, dict] = {}

        def season(tid: int, n: int) -> dict:
            row = per.setdefault(tid, {"missing": 0, "upgrades": 0, "seasons": {}})
            return row["seasons"].setdefault(n, {"season": n, "missing": 0, "upgrades": 0})

        for r in s.q("SELECT t.id FROM titles t WHERE t.kind='movie' AND t.wanted=1"
                     " AND (t.release_date IS NULL OR substr(t.release_date,1,10)<=?)"
                     " AND NOT EXISTS (SELECT 1 FROM files f WHERE f.title_id=t.id AND f.state IN ('current','archived'))",
                     (today,)):
            per.setdefault(r["id"], {"missing": 0, "upgrades": 0, "seasons": {}})["missing"] = 1
        for r in s.q("SELECT e.title_id, e.season, COUNT(*) n FROM episodes e JOIN titles t ON t.id=e.title_id"
                     " WHERE t.kind='series' AND e.wanted=1 AND e.air_date IS NOT NULL AND substr(e.air_date,1,10)<=?"
                     " AND NOT EXISTS (SELECT 1 FROM files f WHERE f.episode_id=e.id AND f.state IN ('current','archived'))"
                     " GROUP BY e.title_id, e.season", (today,)):
            season(r["title_id"], r["season"])["missing"] += r["n"]
            per[r["title_id"]]["missing"] += r["n"]
        for r in s.q("SELECT title_id, season, COUNT(*) n FROM schedule WHERE upgrade_at IS NOT NULL GROUP BY title_id, season"):
            if r["season"] != st.MOVIE:
                season(r["title_id"], r["season"])["upgrades"] += r["n"]
            per.setdefault(r["title_id"], {"missing": 0, "upgrades": 0, "seasons": {}})["upgrades"] += r["n"]
        running = {r["title_id"]: r["n"] for r in s.q(
            f"SELECT title_id, COUNT(*) n FROM downloads WHERE state IN ({','.join('?' * len(ACTIVE))}) GROUP BY title_id",
            ACTIVE)}
        for tid in running:
            per.setdefault(tid, {"missing": 0, "upgrades": 0, "seasons": {}})
        if not per:
            return []
        ids = tuple(per)
        marks = ",".join("?" * len(ids))
        titles = {t["id"]: t for t in s.q(f"SELECT * FROM titles WHERE id IN ({marks})", ids)}
        nxt = {r["title_id"]: r for r in s.q(f"SELECT title_id, MIN(next_at) next_at FROM schedule WHERE title_id IN ({marks})"
                                              " GROUP BY title_id", ids)}
        last = {r["title_id"]: r for r in s.q(
            f"SELECT title_id, last_at, last_outcome FROM schedule s WHERE title_id IN ({marks}) AND last_at IS NOT NULL"
            " AND last_at=(SELECT MAX(last_at) FROM schedule o WHERE o.title_id=s.title_id)", ids)}
        out = []
        for tid, row in per.items():
            t = titles.get(tid)
            if not t:
                continue
            out.append({"titleId": tid, "kind": t["kind"], "name": t["name"], "year": t.get("year"), "tmdbId": t["tmdb_id"],
                        "requestedBy": t.get("requested_by"), "source": t["source"],
                        "follow": t["kind"] == "series" and bool(t["wanted"]), "missing": row["missing"],
                        "upgrades": row["upgrades"], "downloads": running.get(tid, 0),
                        "nextAt": (nxt.get(tid) or {}).get("next_at"), "lastAt": (last.get(tid) or {}).get("last_at"),
                        "lastOutcome": (last.get(tid) or {}).get("last_outcome"),
                        "seasons": [row["seasons"][k] for k in sorted(row["seasons"])]})
        return sorted(out, key=lambda r: (r["name"] or "").lower())

    def title_stop(self, title_id, q, b) -> dict:
        self._title_row(title_id)
        season = _int(b["season"], "season") if b.get("season") is not None else None
        cancelled = self.scheduler.stop(title_id, season=season, downloads=bool(b.get("downloads", True)))
        return self._title_json(title_id) | {"cancelledDownloads": cancelled}

    def title_upgrade(self, title_id, q, b) -> dict:
        self._title_row(title_id)
        season = _int(b["season"], "season") if b.get("season") is not None else None
        episode = _int(b["episode"], "episode") if b.get("episode") is not None else None
        if episode is not None and season is None:
            raise ApiError(400, "episode needs a season")
        n = self.scheduler.ask_upgrade(title_id, season, episode, by=b.get("requestedBy"))
        if not n:
            raise ApiError(409, "nothing below tier 1")
        return {"items": n}

    def title_dub(self, title_id, q, b) -> dict:
        """An administrator's mark, over what the searches saw (tiers.dub_state): {"language": "french", "mark":
        "none"} no dub exists in it, "exists", or null to let the searches decide. Answers the title."""
        t = self._title_row(title_id)
        lang = tiers.lang_key(b.get("language"))
        if lang not in tiers.DUBS:
            raise ApiError(400, f"language must be a dub language ({', '.join(tiers.DUBS)})")
        mark = b.get("mark")
        if mark not in ("none", "exists", None):
            raise ApiError(400, "mark must be none, exists or null")
        dubs = dict(t.get("dubs") or {})
        dubs[lang] = {**(dubs.get(lang) or {}), "mark": mark}
        self.store.update("titles", title_id, {"dubs": dubs})
        self.store.event("dub-mark", title_id, language=lang, mark=mark)
        self.scheduler.drop_reached(title_id)  # upgrades asked for what does not exist
        return self._title_json(title_id)

    def title_french_dub(self, title_id, q, b) -> dict:
        return self.title_dub(title_id, q, {"language": "french", "mark": b.get("mark")})

    def title_upgrade_cancel(self, title_id, q, b) -> dict:
        self._title_row(title_id)
        season = _int(q["season"], "season") if q.get("season") is not None else None
        return {"items": self.scheduler.cancel_upgrade(title_id, season)}


# ---------------------------------------------------------------- HTTP
def serve(api: Api, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "jellyboost-grab"

        def _do(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                status, data = 400, {"error": "body too large"}
            else:
                status, data = api.handle(method, self.path, self.rfile.read(length) if length else b"",
                                          self.headers.get("Authorization"))
            raw = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self): self._do("GET")  # noqa: E704
        def do_POST(self): self._do("POST")  # noqa: E704
        def do_PATCH(self): self._do("PATCH")  # noqa: E704
        def do_DELETE(self): self._do("DELETE")  # noqa: E704

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="api", daemon=True).start()
    return server
