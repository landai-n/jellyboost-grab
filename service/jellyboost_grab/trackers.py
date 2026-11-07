"""Tracker connectors: what a public tracker's release page says that the Prowlarr result does not (DESIGN.md, "Release
pages"). A page can name the release as its group put it out, list the torrent's files (a magnet has none until its
metadata is fetched), and describe the tracks (a MediaInfo pasted in the description). One connector per tracker,
picked by the Prowlarr indexer name, else by the host of the result's page. Pages are read with a plain request, as
any client would: a tracker that answers it with a challenge or an empty page gets no connector.
"""
from __future__ import annotations

import html
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable

from .deluge import ClientError

log = logging.getLogger("jellyboost-grab.trackers")

USER_AGENT = "jellyboost-grab"
MAX_BYTES = 2 * 1024 * 1024
Fetch = Callable[[str], bytes]


@dataclass
class Page:
    """What a release page says. Every part may be missing."""
    scene_name: str | None = None
    text: str = ""                                          # the description, read like an NFO (meta.parse_nfo)
    files: list[dict] | None = None                         # [{path, size}], as meta.torrent_files gives them

    def to_dict(self) -> dict:
        return {"sceneName": self.scene_name, "text": self.text, "files": self.files}

    @staticmethod
    def from_dict(d: dict) -> "Page":
        return Page(d.get("sceneName"), d.get("text") or "", d.get("files"))


def http_get(url: str, timeout: float = 20) -> bytes:
    """GET a page; ClientError on any failure. The body is capped at MAX_BYTES."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(MAX_BYTES)
    except urllib.error.HTTPError as e:
        raise ClientError(f"{urllib.parse.urlsplit(url).netloc}: HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise ClientError(f"{urllib.parse.urlsplit(url).netloc}: {e}") from e


def _text(fragment: str) -> str:
    """Visible text of an HTML fragment, one line per block."""
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", fragment)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|h\d|span)>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return "\n".join(line.strip() for line in s.replace("\r", "").split("\n") if line.strip())


def _bbcode_text(text: str) -> str:
    """Visible text of a BBCode (or HTML) presentation: images, videos and tags dropped, lines kept."""
    s = re.sub(r"(?is)\[(img|video)[^\]]*\].*?\[/\1\]", "", text or "")
    s = re.sub(r"(?i)\[/?[a-z*]+(?:=[^\]]*)?\]", "", s)
    return _text(s)


_SCENE = re.compile(r"^[\w.\-()\[\]+]+-?[\w]*$")


def _scene_name(line: str) -> str | None:
    """A release name as its group writes it: no spaces, words joined by dots."""
    line = line.strip()
    return line if 10 <= len(line) <= 200 and " " not in line and line.count(".") >= 3 and _SCENE.match(line) else None


_SIZE = re.compile(r"(?i)([\d.]+)\s*([KMGT]i?B|bytes)")
_UNITS = {"b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}


def _size(text: str) -> int:
    m = _SIZE.search(text or "")
    if not m:
        return 0
    unit = m.group(2).lower()
    return int(float(m.group(1)) * _UNITS.get(unit[0] if unit != "bytes" else "b", 1))


def _first(v):
    """The API gives a file's name and size as ["x"] or as {"0": "x"}."""
    if isinstance(v, list):
        return v[0] if v else None
    if isinstance(v, dict):
        return next(iter(v.values()), None)
    return v


def _int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


class Connector:
    name = ""
    indexers: tuple[str, ...] = ()      # Prowlarr indexer names, lower-case
    hosts: tuple[str, ...] = ()         # hosts of the release pages (any subdomain)
    max_reads = 40                      # pages read from the tracker in one search (cached ones do not count)

    def handles(self, result: dict) -> bool:
        if (result.get("indexer") or "").strip().lower() in self.indexers:
            return True
        host = urllib.parse.urlsplit(result.get("infoUrl") or "").netloc.lower()
        return any(host == h or host.endswith("." + h) for h in self.hosts)

    def page(self, result: dict, fetch: Fetch) -> Page | None:
        raise NotImplementedError


class JsonApi(Connector):
    """PublicTracker's own API (api.public-tracker.example, which Prowlarr's definition reads too): the description, which uploaders
    often fill with a MediaInfo summary, and the file list, which its magnets otherwise lack."""
    name = "PublicTracker"
    indexers = ("publictracker",)
    hosts = ("public-tracker.example", "api.public-tracker.example")
    max_reads = 80                      # a small JSON API
    api = "https://api.public-tracker.example"

    def page(self, result: dict, fetch: Fetch) -> Page | None:
        m = re.search(r"[?&]id=(\d+)", result.get("infoUrl") or "")
        if not m:
            return None
        tid = m.group(1)
        t = json.loads(fetch(f"{self.api}/t.php?id={tid}"))
        if not isinstance(t, dict) or not t.get("name"):
            return None
        files = None
        try:
            f = json.loads(fetch(f"{self.api}/f.php?id={tid}"))
            files = [{"path": str(_first(x.get("name")) or ""), "size": _int(_first(x.get("size")))}
                     for x in f if isinstance(x, dict)] if isinstance(f, list) else None
            files = [x for x in files or [] if x["path"]] or None
        except (ClientError, ValueError) as e:
            log.debug("PUB files %s: %s", tid, e)
        descr = t.get("descr") or ""
        first = descr.strip().split("\n", 1)[0].strip()
        name = first if first.startswith(t["name"]) else t["name"]  # the site cuts names; the description may not
        return Page(_scene_name(name), descr if descr.strip() != name else "", files or None)


class FileListPage(Connector):
    """PublicTracker2's release page: the description (Markdown, often with the subtitle languages) and the file list."""
    name = "PublicTracker2"
    indexers = ("publictracker2",)
    hosts = ("public-tracker2.example",)

    def page(self, result: dict, fetch: Fetch) -> Page | None:
        url = result.get("infoUrl") or ""
        if not re.search(r"/view/\d+", url):
            return None
        s = fetch(url).decode("utf-8", "replace")
        m = re.search(r'(?s)id="torrent-description"[^>]*>(.*?)</div>', s)
        text = html.unescape(m.group(1)).strip() if m else ""
        if text.startswith("#### No description"):
            text = ""
        text = text.replace("**", "").replace("__", "")
        files = []
        lst = re.search(r'(?s)<div class="torrent-file-list[^"]*">(.*?)</div>', s)
        if lst:
            for item in re.findall(r"(?s)<li>\s*<i class=\"fa fa-file\"></i>(.*?)</li>", lst.group(1)):
                name = _text(re.sub(r'(?s)<span class="file-size">.*?</span>', "", item))
                size = re.search(r'<span class="file-size">\((.*?)\)</span>', item)
                if name:
                    files.append({"path": name, "size": _size(size.group(1) if size else "")})
        title = re.search(r'(?s)<h3 class="panel-title">\s*(.*?)\s*</h3>', s)
        name = _scene_name(_text(title.group(1))) if title else None
        return Page(name, text, files or None)


class DescriptionPage(Connector):
    """PublicTracker3: the description starts with the release name as its group put it out (the result's
    title is the site's own, without the group), then a synopsis."""
    name = "PublicTracker3"
    indexers = ("publictracker3",)
    hosts = ("public-tracker3.example",)

    def page(self, result: dict, fetch: Fetch) -> Page | None:
        url = result.get("infoUrl") or ""
        if not re.search(r"/detail/\d+", url):
            return None
        s = fetch(url).decode("utf-8", "replace")
        text = _text(s)
        m = re.search(r"(?s)\nDescription\n(.*?)(?:\nInformation\n|$)", text)
        if not m:
            return None
        lines = m.group(1).strip().split("\n")
        name = _scene_name(lines[0]) if lines else None
        return Page(name, "\n".join(lines[1:] if name else lines), None)


class KeyedApi(Connector):
    """PrivateTracker (semi-private): its API, with the account's API key (the one Prowlarr searches with), gives a release's
    presentation, where uploaders list the audio and subtitle tracks ("Langues", "Sous-titres", "AUDIO 1...: Anglais"),
    and its NFO and files when it has them. Without a key there is nothing to read: the website needs a login. Its
    Prowlarr definition asks for at most one request a second."""
    name = "PrivateTracker"
    indexers = ("privatetracker",)
    hosts = ("private-tracker.example",)
    max_reads = 30                      # one request a second
    api = "https://private-tracker.example/api/torrents/"

    def __init__(self, key: Callable[[], str], gap: float = 1.0, sleep=time.sleep, clock=time.monotonic):
        self._key, self.gap, self._sleep, self._clock = key, gap, sleep, clock
        self._lock = threading.Lock()
        self._last: float | None = None

    def page(self, result: dict, fetch: Fetch) -> Page | None:
        m = re.search(r"/torrents?/([\w-]+)", result.get("infoUrl") or "")
        key = self._key()
        if not m or not key:
            return None
        with self._lock:
            if self._last is not None:
                wait = self.gap - (self._clock() - self._last)
                if wait > 0:
                    self._sleep(wait)
            try:
                d = json.loads(fetch(self.api + m.group(1) + "?" + urllib.parse.urlencode({"apikey": key})))
            finally:
                self._last = self._clock()
        if not isinstance(d, dict):
            return None
        parts = [d.get("nfo") or "", _bbcode_text(d.get("classic_description") or ""), d.get("extra_info") or ""]
        files = []
        for f in d.get("files") or []:
            if isinstance(f, dict) and (f.get("path") or f.get("name")):
                files.append({"path": f.get("path") or f.get("name"), "size": int(f.get("size") or f.get("length") or 0)})
        return Page(None, "\n".join(p for p in parts if p.strip()), files or None)


# PublicTracker4 answers a plain request for its release pages with an empty page: no connector
CONNECTORS: tuple[Connector, ...] = (JsonApi(), FileListPage(), DescriptionPage())


def connectors(private_key: Callable[[], str] | None = None) -> tuple[Connector, ...]:
    """The public trackers' connectors, and PrivateTracker's when its API key is given."""
    return CONNECTORS + ((KeyedApi(private_key),) if private_key is not None else ())


def connector_for(result: dict, connectors: tuple[Connector, ...] = CONNECTORS) -> Connector | None:
    return next((c for c in connectors if c.handles(result)), None)
