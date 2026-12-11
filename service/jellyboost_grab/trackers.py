"""Tracker connectors: what a public tracker's release page says that the Prowlarr result does not (DESIGN.md, "Release
pages"). A page can name the release as its group put it out, list the torrent's files (a magnet has none until its
metadata is fetched), and describe the tracks (a MediaInfo pasted in the description). A connector reads one kind of
site (KINDS); which Prowlarr indexer is read with which kind, and at what address its API answers, is set by
JBG_PAGE_TRACKERS (`connectors`). Pages are read with a plain request, as any client would: a tracker that answers it
with a challenge or an empty page gets no connector.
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
        return Page(d.get("sceneName"), d.get("text") or "", real_files(d.get("files")))


# What a JSON API's f.php gives for a torrent whose file list it does not have: one entry that is no file.
NO_FILE_LIST = "filelist not found"


def real_files(files: list[dict] | None) -> list[dict] | None:
    """A file list without the API's "Filelist not found" entry; None when nothing is left, so the list counts as
    unknown (as a magnet's) and not as a torrent without a video. Pages cached before 1.15.1 still hold that entry."""
    if not files:
        return None
    kept = [f for f in files if str(f.get("path") or "").strip().lower() != NO_FILE_LIST]
    return kept or None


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


def _presentation_text(fragment: str) -> str:
    """Visible text of an HTML presentation whose tracks are in tables: one row a line, its cells apart, without the
    row's number or a heading's pictogram ("Langue(s)", then "Français | 5.1 | EAC3"). A table's header row stands
    for its heading, which may be a picture: "Langue | Canaux | Codec" reads "Langues", "Langue | Format | Type"
    reads "Sous-titres"."""
    s = re.sub(r"(?is)</t[dh]>\s*<t[dh]\b[^>]*>", " | ", fragment or "")
    lines = []
    for line in _text(s).split("\n"):
        line = re.sub(r"^(?:\d+ \|\s+|[^\w(\[]+)|[^\w)\].%]+$", "", line)
        if re.match(r"(?i)langue \| ", line):
            line = "Sous-titres" if re.search(r"(?i)\| (?:format|type)\b", line) else "Langues"
        if line:
            lines.append(line)
    return "\n".join(lines)


def _nfo_text(text: str) -> str:
    """An NFO the API gives with its frame's characters lost (U+FFFD): the words they are stuck to are dropped."""
    return "\n".join(" ".join(w for w in line.split() if "\ufffd" not in w) for line in (text or "").split("\n"))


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
    """The release pages of the results of one Prowlarr indexer. `api`: the address of the tracker's API, for the kinds
    that read one (`needs_api`)."""
    name = ""
    indexers: tuple[str, ...] = ()      # Prowlarr indexer names, lower-case
    max_reads = 40                      # pages read from the tracker in one search (cached ones do not count)
    needs_api = False
    site_hosts: Callable[[], tuple[str, ...]] | None = None  # the hosts of the tracker's site; __main__ gives Prowlarr's

    def __init__(self, indexer: str, api: str = ""):
        self.name, self.api = indexer, api.rstrip("/")
        self.indexers = (indexer.strip().lower(),)

    def handles(self, result: dict) -> bool:
        """A result of this indexer, or one whose page is on the tracker's site (an aggregator found it there)."""
        if (result.get("indexer") or "").strip().lower() in self.indexers:
            return True
        host = urllib.parse.urlsplit(result.get("infoUrl") or "").netloc.lower()
        hosts = self.site_hosts() if self.site_hosts and host else ()
        return any(host == h or host.endswith("." + h) for h in hosts)

    def page(self, result: dict, fetch: Fetch) -> Page | None:
        raise NotImplementedError


class JsonApi(Connector):
    """An open tracker's JSON API (`t.php` for a torrent, `f.php` for its files, the one Prowlarr's definition reads
    too): the description, which uploaders often fill with a MediaInfo summary, and the file list, which its magnets
    otherwise lack. The result's page gives the torrent's id (`?id=`)."""
    max_reads = 80                      # a small JSON API
    needs_api = True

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
            files = real_files([x for x in files or [] if x["path"]])
        except (ClientError, ValueError) as e:
            log.debug("%s files %s: %s", self.name, tid, e)
        descr = t.get("descr") or ""
        first = descr.strip().split("\n", 1)[0].strip()
        name = first if first.startswith(t["name"]) else t["name"]  # the site cuts names; the description may not
        return Page(_scene_name(name), descr if descr.strip() != name else "", files or None)


class FileListPage(Connector):
    """A release page (`/view/<id>`) with the description (Markdown, often with the subtitle languages) and the file
    list."""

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
    """A release page (`/detail/<id>`) whose description starts with the release name as its group put it out (the
    result's title is the site's own, without the group), then a synopsis."""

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


class C411(Connector):
    """C411's API (`<API>/<id>`, the id from the result's page: a release's info hash), with the account's API key
    (the one Prowlarr searches with): the release's name, its NFO, its presentation, whose tables list the audio and
    subtitle tracks ("Langue(s)", "Sous-titre(s)"), and its files. Without a key there is nothing to read: the website
    needs a login. At most one request a second. The API's address may be given, should the site move."""
    API = "https://c411.org/api/torrents"
    max_reads = 30                      # one request a second

    def __init__(self, indexer: str, api: str, key: Callable[[], str], gap: float = 1.0, sleep=time.sleep,
                 clock=time.monotonic):
        super().__init__(indexer, api or self.API)
        self.key, self.gap, self._sleep, self._clock = key, gap, sleep, clock
        self._lock = threading.Lock()
        self._last: float | None = None

    def page(self, result: dict, fetch: Fetch) -> Page | None:
        m = re.search(r"/torrents?/([\w-]+)", result.get("infoUrl") or "")
        key = self.key()
        if not m or not key:
            return None
        with self._lock:
            if self._last is not None:
                wait = self.gap - (self._clock() - self._last)
                if wait > 0:
                    self._sleep(wait)
            try:
                d = json.loads(fetch(f"{self.api}/{m.group(1)}?" + urllib.parse.urlencode({"apikey": key})))
            finally:
                self._last = self._clock()
        if not isinstance(d, dict):
            return None
        meta = d.get("metadata") if isinstance(d.get("metadata"), dict) else {}
        parts = [_nfo_text(str(meta.get("nfoContent") or "")), _presentation_text(str(d.get("description") or ""))]
        files = []
        for f in d.get("files") or []:
            path = f.get("path") if isinstance(f, dict) else None
            path = "/".join(str(p) for p in path) if isinstance(path, list) else str(path or "")
            if path:
                files.append({"path": path, "size": _int(f.get("length") or f.get("size"))})
        return Page(_scene_name(str(d.get("name") or "")), "\n".join(p for p in parts if p.strip()), files or None)


KINDS: dict[str, type[Connector]] = {"json-api": JsonApi, "file-list": FileListPage, "description": DescriptionPage,
                                    "c411": C411}


def connectors(spec: str, key: Callable[[str], str] | None = None) -> tuple[Connector, ...]:
    """The connectors `spec` (JBG_PAGE_TRACKERS) sets up: comma-separated `<Prowlarr indexer>=<kind>`, followed by the
    API's address for the kinds that read one (`My Tracker=json-api https://api.tracker.example, C411=c411`). C411
    needs `key`, which gives the API key of an indexer; without it that tracker has no connector. An entry that
    cannot be read is logged and left out."""
    out: list[Connector] = []
    for entry in (spec or "").split(","):
        if not entry.strip():
            continue
        indexer, _, rest = entry.partition("=")
        kind, _, api = rest.strip().partition(" ")
        indexer, api, cls = indexer.strip(), api.strip(), KINDS.get(kind.strip())
        if not indexer or cls is None or (cls.needs_api and not api):
            log.warning("JBG_PAGE_TRACKERS: %r is not <indexer>=<kind>[ <API address>], kind one of %s",
                        entry.strip(), ", ".join(KINDS))
        elif cls is C411:
            if key is not None:
                out.append(C411(indexer, api, lambda indexer=indexer: key(indexer)))
        else:
            out.append(cls(indexer, api))
    return tuple(out)


def connector_for(result: dict, connectors: tuple[Connector, ...]) -> Connector | None:
    return next((c for c in connectors if c.handles(result)), None)
