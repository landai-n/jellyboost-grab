"""Jellyboost's service endpoints (CONTRACT.md section 3): library, scan, languages, TMDB key, ping.

Every call carries X-Jellyboost-Service and X-Jellyboost-Token; the token is the one in our service.json.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

log = logging.getLogger("jbg.jellyboost")
NAME = "jellyboost-grab"
BASE = "/Jellyboost/Services"
PAGE = 500


class JellyboostError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def _transport(method: str, url: str, headers: dict, body: bytes | None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read()).get("error") or ""
        except (ValueError, AttributeError, OSError):
            pass
        raise JellyboostError(f"Jellyboost HTTP {e.code}: {detail}".rstrip(": "), e.code) from None
    except (urllib.error.URLError, OSError) as e:
        raise JellyboostError(f"Jellyboost: {e}") from None
    return json.loads(raw) if raw.strip() else None


class Jellyboost:
    def __init__(self, url: str, token: str, transport: Callable | None = None):
        self.url, self.token, self._t = url.rstrip("/"), token, transport or _transport
        self.version: str | None = None  # Jellyboost's own, from the last Ping

    def _call(self, method: str, path: str, params: dict | None = None, body: dict | None = None):
        url = self.url + BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
        headers = {"X-Jellyboost-Service": NAME, "X-Jellyboost-Token": self.token, "Accept": "application/json"}
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        return self._t(method, url, headers, data)

    def _items(self, kind: str, **extra) -> list[dict]:
        out, start = [], 0
        while True:
            d = self._call("GET", "/Library", {"kind": kind, "startIndex": start, "limit": PAGE,
                                               **{k: v for k, v in extra.items() if v}}) or {}
            items = d.get("items") or []
            out += [self._norm(i) for i in items]
            start += len(items)
            if not items or start >= (d.get("total") or 0):
                return out

    @staticmethod
    def _norm(i: dict) -> dict:
        tmdb = i.get("tmdbId")
        return {"id": i.get("id"), "name": i.get("name"), "original_title": i.get("originalTitle"),
                "year": i.get("year"), "path": i.get("path"),
                "tmdb_id": int(tmdb) if str(tmdb or "").isdigit() else None,
                "imdb_id": i.get("imdbId") or None, "tvdb_id": str(i["tvdbId"]) if i.get("tvdbId") else None,
                "series_id": i.get("seriesId"), "season": i.get("season"), "episode": i.get("episode")}

    def movies(self) -> list[dict]:
        return self._items("movie")

    def series(self) -> list[dict]:
        return self._items("series")

    def episodes(self, series_id: str) -> list[dict]:
        return self._items("episode", seriesId=series_id)

    def refresh(self, paths: list[str]) -> None:
        """Ask Jellyboost to scan these folders (Jellyfin paths)."""
        if paths:
            self._call("POST", "/Scan", body={"paths": list(paths)})

    def languages(self) -> dict:
        return self._call("GET", "/Languages") or {}

    def tmdb_key(self) -> str:
        return str((self._call("GET", "/Tmdb") or {}).get("apiKey") or "")

    def ping(self) -> bool:
        """True when Jellyboost answers with our token."""
        try:
            d = self._call("GET", "/Ping") or {}
        except Exception as e:  # noqa: BLE001
            log.debug("jellyboost ping failed: %s", e)
            return False
        self.version = d.get("jellyboostVersion")
        return d.get("name") == NAME


class TmdbKey:
    """The TMDB key, fetched from Jellyboost and cached for `ttl` seconds; `override` (JBG_TMDB_KEY) wins."""

    def __init__(self, client: Jellyboost | None, override: str = "", ttl: float = 24 * 3600, clock=time.monotonic):
        self.client, self.override, self.ttl, self._clock = client, override, ttl, clock
        self._key, self._at = "", 0.0

    def __call__(self) -> str:
        if self.override:
            return self.override
        if self.client is not None and (not self._key or self._clock() - self._at >= self.ttl):
            try:
                self._key, self._at = self.client.tmdb_key(), self._clock()
            except JellyboostError as e:
                log.warning("TMDB key from Jellyboost: %s", e)  # keep the old key, if any
        return self._key

    def invalidate(self) -> None:
        self._at = float("-inf")


class Link:
    """Whether Jellyboost answers our token: "waiting" until the first answer, then "ok" or "down"."""

    def __init__(self, client: Jellyboost):
        self.client, self.seen = client, False
        self._ok: bool | None = None

    def check(self) -> bool:
        self._ok = self.client.ping()
        self.seen = self.seen or self._ok
        return self._ok

    def status(self) -> str:
        self.check()
        return "ok" if self._ok else ("down" if self.seen else "waiting")
