"""Subtitles from subtitle sites, for a subtitle language of the ladder the file in the library lacks: OpenSubtitles
(api.opensubtitles.com, REST v1, ported from arr-releases) and Subdl (api.subdl.com, as Bazarr's provider reads it).
Candidates of every site set up are ranked together: a match of this exact file's hash first (OpenSubtitles; timed for
it), then by how close their release names are to the file's, never a machine translation. The one picked is downloaded
as a donor (purpose 'donor', track 'subs'): the align worker lines it up and checks it like a release's subtitle
(dubbing.py), and it is kept only if the file's tier goes down.

The keys and OpenSubtitles' account are set on the dashboard (settings.py). Podnapisi was looked at too: its domain no
longer resolves (2026-11-07)."""
from __future__ import annotations

import io
import json
import logging
import os
import re
import struct
import zipfile
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from . import __version__, tiers
from .deluge import ClientError

log = logging.getLogger("jellyboost-grab.subtitles")

API = "https://api.opensubtitles.com/api/v1"
USER_AGENT = f"jellyboost-grab v{__version__}"


def lang2(language: str) -> str | None:
    """grab's language name ('indonesian') as the 2-letter code OpenSubtitles takes ('id')."""
    return next((c for c in sorted(tiers.LANG_CODES.get(tiers.lang_key(language), ())) if len(c) == 2), None)


def file_hash(path: str) -> str | None:
    """The OpenSubtitles hash of a file: its size plus the 64-bit sums of its first and last 64 KiB; None when the
    file is too small or cannot be read."""
    try:
        size = os.path.getsize(path)
        if size < 131072:
            return None
        h = size
        with open(path, "rb") as f:
            for off in (0, size - 65536):
                f.seek(off)
                for (x,) in struct.iter_unpack("<Q", f.read(65536)):
                    h = (h + x) & 0xFFFFFFFFFFFFFFFF
        return f"{h:016x}"
    except OSError:
        return None


def _tokens(s: str | None) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if t and t not in ("mkv", "mp4", "srt")}


def similarity(a: str | None, b: str | None) -> float:
    x, y = _tokens(a), _tokens(b)
    return len(x & y) / len(x | y) if x and y else 0.0


def rank(cands: list[dict], release: str | None, skip: set[str]) -> list[dict]:
    """Hash matches first, then by the closest of their release names, then the most downloaded; never a machine
    translation or one tried."""
    ok = [c for c in cands if not c.get("machine") and c["key"] not in skip]
    close = lambda c: max([similarity(r, release) for r in (c.get("releases") or [c.get("release")])] or [0.0])  # noqa: E731
    ok.sort(key=lambda c: (not c.get("hashMatch"), -close(c), -(c.get("downloads") or 0)))
    return ok


SUB_EXTS = (".srt", ".ass", ".ssa", ".vtt")


def unpack(data: bytes) -> tuple[bytes, str]:
    """A subtitle and its extension from what a site hands out: the file itself, or a zip holding it (its SRT first)."""
    if not zipfile.is_zipfile(io.BytesIO(data)):
        return data, "srt"
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/") and "__MACOSX/" not in n
                 and not os.path.basename(n).startswith("._") and n.lower().endswith(SUB_EXTS)]
        if not names:
            raise ValueError("no subtitle in the archive")
        name = next((n for n in names if n.lower().endswith(".srt")), names[0])
        return zf.read(name), name.rsplit(".", 1)[-1].lower()


def _http(method: str, url: str, headers: dict, body: dict | None = None, timeout: int = 60) -> bytes:
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        headers = {**headers, "Content-Type": "application/json"}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:  # never the headers: they hold the key and the token
        raise ClientError(f"{urllib.parse.urlsplit(url).netloc} {url.split('?')[0].rsplit('/', 1)[-1]}: HTTP {e.code}: "
                          f"{e.read()[:200]!r}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ClientError(f"{urllib.parse.urlsplit(url).netloc} {url.split('?')[0].rsplit('/', 1)[-1]}: {e}") from e


class Provider:
    name = ""

    def search(self, ids: dict, language: str, moviehash: str | None) -> list[dict]:
        """Candidates in `language` (2-letter) for {tmdb_id, kind, season, episode}: {key, provider, language,
        release(s), hashMatch, machine, downloads, ...}."""
        raise NotImplementedError

    def fetch(self, cand: dict) -> tuple[bytes, str]:
        """The subtitle and its extension."""
        raise NotImplementedError


class OpenSubtitles(Provider):
    name = "OpenSubtitles"

    def __init__(self, key: str, user: str = "", password: str = "", http: Callable = _http):
        self.key, self.user, self.password, self.http = key, user, password, http
        self._token: str | None = None
        self._base = API

    def _headers(self) -> dict:
        h = {"Api-Key": self.key, "User-Agent": USER_AGENT, "Accept": "application/json"}
        if self._token:
            h["Authorization"] = f"Bearer {self._token}"
        return h

    def _login(self) -> None:
        if self._token or not (self.user and self.password):
            return
        res = json.loads(self.http("POST", f"{API}/login", self._headers(), {"username": self.user, "password": self.password}))
        self._token = res.get("token")
        if res.get("base_url"):
            self._base = "https://" + res["base_url"].removeprefix("https://").rstrip("/") + "/api/v1"

    def search(self, ids: dict, language: str, moviehash: str | None) -> list[dict]:
        q = {"languages": language}
        if ids.get("kind") == "movie":
            q["tmdb_id"] = ids.get("tmdb_id")
        else:
            q.update(parent_tmdb_id=ids.get("tmdb_id"), season_number=ids.get("season"), episode_number=ids.get("episode"))
        q = {k: v for k, v in q.items() if v is not None}
        if moviehash:
            q["moviehash"] = moviehash
        url = f"{API}/subtitles?" + urllib.parse.urlencode(sorted(q.items()))
        data = json.loads(self.http("GET", url, self._headers())).get("data") or []
        out = []
        for d in data:
            a = d.get("attributes") or {}
            files = a.get("files") or []
            if not files or a.get("foreign_parts_only") or (a.get("language") or "").lower()[:2] != language:
                continue
            fid = files[0].get("file_id")
            out.append({"key": f"opensubtitles:{fid}", "provider": self.name, "fileId": fid, "language": language,
                        "release": a.get("release") or files[0].get("file_name"),
                        "hashMatch": bool(a.get("moviehash_match")),
                        "machine": bool(a.get("machine_translated") or a.get("ai_translated")),
                        "downloads": a.get("download_count") or 0})
        return out

    def fetch(self, cand: dict) -> tuple[bytes, str]:
        """The subtitle as SRT (one download of the account's quota)."""
        self._login()
        res = json.loads(self.http("POST", f"{self._base}/download", self._headers(),
                                   {"file_id": cand["fileId"], "sub_format": "srt"}))
        if not res.get("link"):
            raise ClientError(f"opensubtitles download: {res.get('message') or 'no link'}")
        return unpack(self.http("GET", res["link"], {"User-Agent": USER_AGENT}))


class Subdl(Provider):
    """api.subdl.com (the key as a query parameter), as Bazarr's provider reads it: language codes are upper-case
    2-letter ones (ID, EN, FR), downloads are zips from dl.subdl.com. A season pack is left out: its episode would have
    to be found in the archive."""
    name = "Subdl"
    API = "https://api.subdl.com/api/v1/subtitles"
    DL = "https://dl.subdl.com"

    def __init__(self, key: str, http: Callable = _http):
        self.key, self.http = key, http

    def search(self, ids: dict, language: str, moviehash: str | None) -> list[dict]:
        q = {"api_key": self.key, "languages": language.upper(), "subs_per_page": 30, "releases": 1,
             "tmdb_id": ids.get("tmdb_id"), "type": "movie" if ids.get("kind") == "movie" else "tv"}
        if ids.get("kind") != "movie":
            q.update(season_number=ids.get("season"), episode_number=ids.get("episode"))
        try:
            res = json.loads(self.http("GET", self.API + "?" + urllib.parse.urlencode(
                {k: v for k, v in q.items() if v is not None}), {"User-Agent": USER_AGENT, "Accept": "application/json"}))
        except ClientError as e:
            raise ClientError(str(e).replace(self.key, "…")) from None  # the key is in the URL
        if not (res.get("success") or res.get("status")):
            if "can't find" in str(res.get("error") or "").lower():
                return []
            raise ClientError(f"subdl: {res.get('error') or res.get('message') or 'refused'}")
        out = []
        for x in res.get("subtitles") or []:
            if not x.get("url") or x.get("full_season") or (x.get("language") or "").upper() != language.upper():
                continue
            releases = [r for r in (x.get("releases") or []) if r] or [x.get("release_name") or x.get("name")]
            # the link carries the account's key in its query string: never in the key, which is stored and logged
            out.append({"key": "subdl:" + x["url"].split("?", 1)[0], "provider": self.name, "url": x["url"], "language": language,
                        "release": releases[0], "releases": releases, "hashMatch": False,
                        "machine": bool(x.get("ai_translated")), "downloads": 0, "hi": bool(x.get("hi"))})
        return out

    def fetch(self, cand: dict) -> tuple[bytes, str]:
        try:
            return unpack(self.http("GET", urllib.parse.urljoin(self.DL, cand["url"]), {"User-Agent": USER_AGENT}))
        except ClientError as e:
            raise ClientError(re.sub(r"api_key=[^&\s'\"]+", "api_key=…", str(e).replace(self.key, "…"))) from None


def providers(conf) -> list[Provider]:
    """The subtitle sites set up on the dashboard (a key each), OpenSubtitles first: it can match the file's hash."""
    out: list[Provider] = []
    key = (conf.opensubtitles_api_key or "").strip()
    if key:
        out.append(OpenSubtitles(key, conf.opensubtitles_username.strip(), conf.opensubtitles_password))
    if (conf.subdl_api_key or "").strip():
        out.append(Subdl(conf.subdl_api_key.strip()))
    return out
