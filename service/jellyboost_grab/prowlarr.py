"""Prowlarr search (API v1): one query per distinct title, results deduplicated."""
from __future__ import annotations

import json
import logging
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from .deluge import ClientError, fetch_release, read_api_key

from .choose import Target
from .release import norm

log = logging.getLogger("jellyboost-grab.prowlarr")

MOVIES, TV = 2000, 5000
MAX_QUERIES = 3
# Latin letters that do not decompose into a plain letter and a mark
_FOLD = {"œ": "oe", "Œ": "Oe", "æ": "ae", "Æ": "Ae", "ø": "o", "Ø": "O", "ß": "ss", "ł": "l", "Ł": "L",
         "đ": "d", "Đ": "D", "ı": "i"}


def query_text(name: str) -> str:
    """A title as indexers match it: Latin letters without accents ("90 Day Fiancé" -> "90 Day Fiance").
    Indexers match letters as typed: most release names carry no accents, so the plain query finds them (PublicTracker5
    answers "90 Day Fiancé" with 7 results, "90 Day Fiance" with 95); search_target also sends the name as written.
    Only a character that folds to plain ASCII changes, so a Japanese or Cyrillic title keeps its own script."""
    out = []
    for ch in name:
        base = "".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c))
        out.append(base if base and base.isascii() else _FOLD.get(ch, ch))
    return "".join(out)


class Prowlarr:
    def __init__(self, url: str, config_xml: str, gap: float = 15, timeout: int = 90,
                 sleep=time.sleep, clock=time.monotonic):
        self.url, self.config_xml, self.gap, self.timeout = url.rstrip("/"), config_xml, gap, timeout
        self._sleep, self._clock = sleep, clock
        self._key: str | None = None
        self._lock = threading.Lock()
        self._last: float | None = None
        self._indexers: tuple[float, list] | None = None

    @property
    def key(self) -> str:
        if self._key is None:
            self._key = read_api_key(self.config_xml)
        return self._key

    def _get(self, path: str) -> object:
        req = urllib.request.Request(f"{self.url}/api/v1/{path}", headers={"X-Api-Key": self.key})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 401:
                self._key = None
            raise ClientError(f"prowlarr {path.split('?')[0]}: HTTP {e.code}") from e
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            raise ClientError(f"prowlarr {path.split('?')[0]}: {e}") from e

    def _indexer(self, indexer: str, ttl: float) -> list[dict]:
        """Prowlarr's indexers named `indexer` (by definition or name), from its indexer list read at most every `ttl`
        seconds; none when Prowlarr cannot be reached."""
        now = self._clock()
        if self._indexers is None or now - self._indexers[0] > ttl:
            try:
                got = self._get("indexer")
            except ClientError as e:
                log.info("indexer list: %s", e)
                got = None
            self._indexers = (now, got if isinstance(got, list) else [])
        want = indexer.strip().lower()
        return [x for x in self._indexers[1] if isinstance(x, dict)
                and want in ((x.get("definitionName") or "").lower(), (x.get("name") or "").lower())]

    def indexer_hosts(self, indexer: str, ttl: float = 600) -> tuple[str, ...]:
        """The hosts of a Prowlarr indexer's site addresses (`indexerUrls`), without "www."."""
        hosts: list[str] = []
        for x in self._indexer(indexer, ttl):
            for url in x.get("indexerUrls") or []:
                host = urllib.parse.urlsplit(str(url)).netloc.lower().removeprefix("www.")
                if host and host not in hosts:
                    hosts.append(host)
        return tuple(hosts)

    def indexer_field(self, indexer: str, field: str, ttl: float = 600) -> str | None:
        """A setting of a Prowlarr indexer (by definition or name, e.g. a private tracker's "apikey"), read like
        `_indexer`; None when Prowlarr has none, hides it, or cannot be reached."""
        for x in self._indexer(indexer, ttl):
            for f in x.get("fields") or []:
                name = (f.get("name") or "").lower()
                value = f.get("value")
                if (name == field.lower() or name.endswith("." + field.lower())) and isinstance(value, str) \
                        and value.strip() and set(value.strip()) != {"*"}:
                    return value.strip()
        return None

    def ping(self) -> bool:
        try:
            self._get("system/status")
            return True
        except ClientError:
            return False

    def search(self, query: str, categories: list[int]) -> list[dict]:
        cats = "&".join(f"categories={c}" for c in categories)
        path = f"search?query={urllib.parse.quote(query)}&type=search&{cats}&limit=200"
        with self._lock:  # searches are spaced out, whoever asks
            if self._last is not None:
                wait = self.gap - (self._clock() - self._last)
                if wait > 0:
                    self._sleep(wait)
            try:
                out = self._get(path)
            finally:
                self._last = self._clock()
        return out if isinstance(out, list) else []

    def search_target(self, target: Target) -> list[dict]:
        names: dict[str, str] = {}
        for name in target.names:
            names.setdefault(norm(name), name)
        names.pop("", None)
        # each name without accents, and also as written when it has some: PublicTracker matches only the exact
        # letters (its "90 Day Fiancé 2014 S06" pack is missing from the 100 results "90 Day Fiance" gets)
        # the title in each ladder language is always searched (target.local_names); other names fill up to MAX_QUERIES
        local = {norm(n) for n in target.local_names}
        picked: list[str] = []
        for i, (key, name) in enumerate(names.items()):
            if i >= MAX_QUERIES and key not in local:
                continue
            for q in (query_text(name), name):
                if q not in picked:
                    picked.append(q)
        cats = [MOVIES if target.kind == "movie" else TV]
        seen: set[str] = set()
        out: list[dict] = []
        failed = 0
        for q in picked:
            try:
                results = self.search(q, cats)
            except ClientError as e:
                failed += 1
                log.warning("search %r: %s", q, e)
                continue
            for r in results:
                key = r.get("infoHash") or r.get("guid") or r.get("title")
                if key and key not in seen:
                    seen.add(key)
                    out.append(r)
        if picked and failed == len(picked):
            raise ClientError("every Prowlarr search failed")
        return out


def torrent_bytes(result: dict) -> bytes | None:
    """The .torrent of a result; None for magnets and failures."""
    url = result.get("downloadUrl")
    if not url:
        return None
    try:
        got = fetch_release(url)
    except ClientError as e:
        log.debug("torrent %s: %s", result.get("title"), e)
        return None
    return got if isinstance(got, bytes) and got[:1] == b"d" else None
