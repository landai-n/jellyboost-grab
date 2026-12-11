"""TMDB v3 client: movie and series details in the shape the store wants."""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from . import tiers

log = logging.getLogger("jbg.tmdb")
BASE = "https://api.themoviedb.org/3"


class TmdbError(Exception):
    def __init__(self, message: str, status: int = 0, retry_after: float = 2.0):
        super().__init__(message)
        self.status, self.retry_after = status, retry_after


def _fetch(url: str):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            wait = float(e.headers.get("Retry-After") or 2)
        except ValueError:
            wait = 2.0
        raise TmdbError(f"TMDB HTTP {e.code}", e.code, wait) from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise TmdbError(f"TMDB unreachable: {e}") from None


class Tmdb:
    def __init__(self, key: str | Callable[[], str], fetch: Callable[[str], dict] | None = None, base: str = BASE,
                 gap: float = 0.1, sleep: Callable[[float], None] = time.sleep, clock=time.monotonic,
                 invalidate: Callable[[], None] | None = None):
        """`key` is the API key or a function giving the current one; `invalidate` is called on a 401."""
        self._key = key if callable(key) else (lambda: key)
        self._invalidate, self.base, self.gap = invalidate or getattr(key, "invalidate", None), base.rstrip("/"), gap
        self._fetch, self._sleep, self._clock, self._last = fetch or _fetch, sleep, clock, 0.0

    def _get(self, path: str, **params) -> dict:
        for attempt in (0, 1):
            url = f"{self.base}{path}?" + urllib.parse.urlencode({"api_key": self._key(), **params})
            wait = self._last + self.gap - self._clock()
            if wait > 0:
                self._sleep(wait)
            self._last = self._clock()
            try:
                return self._fetch(url)
            except TmdbError as e:
                if e.status == 401 and attempt == 0 and self._invalidate:
                    log.warning("TMDB refused the key, fetching it again")
                    self._invalidate()
                    continue
                if e.status == 429 and attempt == 0:
                    log.warning("TMDB rate limit, waiting %.1fs", e.retry_after)
                    self._sleep(e.retry_after)
                    continue
                raise
        raise TmdbError("unreachable")

    # ---- shared
    @staticmethod
    def _year(date: str | None) -> int | None:
        return int(date[:4]) if date and date[:4].isdigit() else None

    @staticmethod
    def _names(d: dict, *own: str) -> list[str]:
        out: list[str] = []
        for n in own:
            out.append(d.get(n))
        alt = d.get("alternative_titles") or {}
        for a in (alt.get("titles") or alt.get("results") or []):
            out.append(a.get("title"))
        for t in (d.get("translations") or {}).get("translations") or []:
            if t.get("iso_639_1") == "fr":
                data = t.get("data") or {}
                out.append(data.get("title") or data.get("name"))
        seen, res = set(), []
        for n in out:
            if n and n.strip() and n.lower() not in seen:
                seen.add(n.lower())
                res.append(n.strip())
        return res

    @staticmethod
    def _local_names(d: dict) -> dict[str, list[str]]:
        """The title in each language TMDB translates it to, {language: [titles]} (tiers.lang_key), the language's
        home region first (fr-FR before fr-CA). A translation without a title of its own is left out."""
        rows = (d.get("translations") or {}).get("translations") or []
        rows = sorted(rows, key=lambda t: (t.get("iso_3166_1") or "") != (t.get("iso_639_1") or "").upper())
        out: dict[str, list[str]] = {}
        for t in rows:
            data = t.get("data") or {}
            title = (data.get("title") or data.get("name") or "").strip()
            if title and t.get("iso_639_1"):
                titles = out.setdefault(tiers.lang_key(t["iso_639_1"]), [])
                if title.lower() not in (x.lower() for x in titles):
                    titles.append(title)
        return out

    @staticmethod
    def _release(d: dict) -> str | None:
        """Digital release (type 4), else theatrical (3, then 2), else the plain release date."""
        by_type: dict[int, list[str]] = {}
        for c in (d.get("release_dates") or {}).get("results") or []:
            for r in c.get("release_dates") or []:
                if r.get("release_date") and r.get("type") in (2, 3, 4):
                    by_type.setdefault(r["type"], []).append(r["release_date"][:10])
        for t in (4, 3, 2):
            if by_type.get(t):
                return min(by_type[t])
        return (d.get("release_date") or "")[:10] or None

    def _base(self, d: dict, kind: str) -> dict:
        title, orig = ("title", "original_title") if kind == "movie" else ("name", "original_name")
        date = d.get("release_date") if kind == "movie" else d.get("first_air_date")
        ext = d.get("external_ids") or {}
        return {"tmdb_id": d["id"], "imdb_id": d.get("imdb_id") or ext.get("imdb_id") or None,
                "name": d.get(title) or d.get(orig) or "", "original_name": d.get(orig),
                "original_language": tiers.lang_key(d.get("original_language")) if d.get("original_language") else None,
                "year": self._year(date), "names": self._names(d, title, orig),
                "local_names": self._local_names(d), "status": d.get("status"),
                "release_date": self._release(d) if kind == "movie" else (date or None),
                "runtime": d.get("runtime") if kind == "movie" else next(iter(d.get("episode_run_time") or []), None)}

    # ---- public
    def movie(self, tmdb_id: int) -> dict:
        d = self._get(f"/movie/{tmdb_id}", append_to_response="alternative_titles,translations,release_dates,external_ids")
        return self._base(d, "movie")

    def tv(self, tmdb_id: int) -> dict:
        d = self._get(f"/tv/{tmdb_id}", append_to_response="alternative_titles,translations,external_ids")
        out = self._base(d, "tv")
        seasons = []
        for s in d.get("seasons") or []:
            n = s.get("season_number")
            if not n:  # 0 = specials, ignored
                continue
            sd = self._get(f"/tv/{tmdb_id}/season/{n}")
            eps = [{"episode": e["episode_number"], "name": e.get("name"), "air_date": e.get("air_date") or None}
                   for e in sd.get("episodes") or [] if e.get("episode_number") is not None]
            seasons.append({"season": n, "episodes": eps})
        out["seasons"] = seasons
        return out

    def find_tmdb(self, imdb_id: str | None = None, tvdb_id: int | str | None = None, kind: str | None = None) -> int | None:
        """TMDB id for an IMDb or TVDB id. kind 'movie' or 'series' picks the result list (tvdb implies series)."""
        if imdb_id:
            ext, ident = "imdb_id", str(imdb_id)
        elif tvdb_id:
            ext, ident, kind = "tvdb_id", str(tvdb_id), kind or "series"
        else:
            return None
        d = self._get(f"/find/{urllib.parse.quote(ident)}", external_source=ext)
        order = {"movie": ["movie_results"], "series": ["tv_results"]}.get(kind or "", ["movie_results", "tv_results"])
        for k in order:
            if d.get(k):
                return d[k][0]["id"]
        return None
