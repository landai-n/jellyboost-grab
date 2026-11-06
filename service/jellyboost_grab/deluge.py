"""Deluge Web JSON-RPC client, release fetching and Prowlarr key reading.

Copied from arr-releases (clients.py) on 2026-11-05; only the parts grab uses.
"""
from __future__ import annotations

import base64
import http.cookiejar
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class ClientError(Exception):
    pass


def read_api_key(config_xml: str) -> str:
    try:
        with open(config_xml, encoding="utf-8") as f:
            m = re.search(r"<ApiKey>([^<]+)</ApiKey>", f.read())
    except OSError as e:
        raise ClientError(f"cannot read {config_xml}: {e}") from e
    if not m:
        raise ClientError(f"no ApiKey in {config_xml}")
    return m.group(1).strip()


class Deluge:
    """Deluge Web UI JSON-RPC (/json), with cookie session and transparent re-login."""

    def __init__(self, url: str, password: str, timeout: int = 30):
        self.url = url.rstrip("/") + "/json"
        self.password = password
        self.timeout = timeout
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self._jar))
        self._id = 0
        self._logged = False

    def _rpc(self, method: str, params: list) -> Any:
        self._id += 1
        body = json.dumps({"method": method, "params": params, "id": self._id}).encode()
        req = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
        try:
            with self._opener.open(req, timeout=self.timeout) as r:
                res = json.loads(r.read())
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            raise ClientError(f"deluge {method}: {e}") from e
        err = res.get("error")
        if err:
            raise ClientError(f"deluge {method}: {err.get('message', err)} (code {err.get('code')})")
        return res.get("result")

    def login(self) -> None:
        if not self._rpc("auth.login", [self.password]):
            raise ClientError("deluge: login refused")
        if not self._rpc("web.connected", []):
            hosts = self._rpc("web.get_hosts", []) or []
            if not hosts:
                raise ClientError("deluge: web UI has no daemon host")
            self._rpc("web.connect", [hosts[0][0]])
        self._logged = True

    def call(self, method: str, *params: Any) -> Any:
        if not self._logged:
            self.login()
        try:
            return self._rpc(method, list(params))
        except ClientError as e:
            if "code 1" in str(e) or "Not authenticated" in str(e):  # session expired
                self.login()
                return self._rpc(method, list(params))
            raise

    def connected(self) -> bool:
        try:
            return bool(self.call("web.connected"))
        except ClientError:
            return False

    FIELDS = ["name", "state", "total_done", "total_wanted", "total_uploaded", "download_payload_rate",
              "upload_payload_rate", "time_added", "progress", "label", "save_path", "is_finished", "eta",
              "tracker_status", "ratio", "seeding_time"]

    def torrents(self) -> dict[str, dict]:
        res = self.call("web.update_ui", self.FIELDS, {}) or {}
        return {k.lower(): v for k, v in (res.get("torrents") or {}).items()}

    def ensure_label(self, label: str) -> None:
        try:
            if label not in (self.call("label.get_labels") or []):
                self.call("label.add", label)
        except ClientError:
            pass  # label plugin disabled: torrents are still tracked by hash

    def add(self, source: str | bytes, save_path: str, label: str | None = None) -> str:
        """Add a magnet URI or .torrent bytes; returns the info-hash (lowercase)."""
        opts = {"download_location": save_path, "add_paused": False}
        if isinstance(source, bytes):
            tid = self.call("core.add_torrent_file", "release.torrent", base64.b64encode(source).decode(), opts)
        else:
            tid = self.call("core.add_torrent_magnet", source, opts)
        if not tid:
            raise ClientError("deluge refused the torrent (already added?)")
        tid = str(tid).lower()
        if label:
            try:
                self.call("label.set_torrent", tid, label)
            except ClientError:
                pass
        return tid

    def remove(self, tid: str, with_data: bool) -> None:
        try:
            self.call("core.remove_torrent", tid, with_data)
        except ClientError as e:
            if not any(m in str(e).lower() for m in ("not found", "not in session")):  # gone already: removed
                raise

    def queue(self) -> dict:
        """Deluge's queue settings and the free space where it downloads."""
        cfg = self.call("core.get_config_values", ["max_active_seeding", "max_active_limit", "download_location"]) or {}
        return cfg

    def free_space(self, path: str) -> int:
        return int(self.call("core.get_free_space", path) or 0)

    def files(self, tid: str) -> list[dict]:
        st = self.call("web.get_torrent_status", tid, ["files", "save_path", "name"]) or {}
        return [{"path": f"{st.get('save_path', '').rstrip('/')}/{f['path']}", "size": f.get("size", 0)}
                for f in st.get("files") or []]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def fetch_release(url: str, timeout: int = 60) -> str | bytes:
    """Resolve an indexer download URL: a magnet URI (redirect) or .torrent bytes."""
    if url.startswith("magnet:"):
        return url
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(url, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location", "")
        if e.code in (301, 302, 303, 307, 308) and loc:
            if loc.startswith("magnet:"):
                return loc
            return fetch_release(urllib.parse.urljoin(url, loc), timeout)
        raise ClientError(f"download {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ClientError(f"download: {e}") from e
