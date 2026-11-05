"""Read a release's .nfo through Deluge: add the torrent with only the NFO selected,
wait for it, read it, and remove the torrent with its data. Only used when JBG_NFO_READS=1."""
from __future__ import annotations

import base64
import logging
import os
import threading
import time

from .deluge import ClientError, Deluge

from . import meta
from .config import Conf, read_secret

log = logging.getLogger("jellyboost-grab.nfo")

LABEL = "jellyboost-grab"
TIMEOUT = 120
MAX_NFO = 512 * 1024


class NfoReader:
    def __init__(self, deluge: Deluge | None, nfo_dir: str, local_dir: str, timeout: float = TIMEOUT,
                 poll: float = 2, sleep=time.sleep, clock=time.monotonic):
        self.deluge, self.nfo_dir, self.local_dir = deluge, nfo_dir, local_dir
        self.timeout, self.poll, self._sleep, self._clock = timeout, poll, sleep, clock
        self._lock = threading.Lock()
        self._warned = False

    @classmethod
    def from_conf(cls, conf: Conf) -> "NfoReader":
        password = read_secret(conf.deluge_password_file) if conf.deluge_password_file else ""
        deluge = Deluge(conf.deluge_url, password) if conf.deluge_url and password else None
        return cls(deluge, conf.downloads_deluge.rstrip("/") + "/nfo", conf.downloads_local.rstrip("/") + "/nfo")

    def read(self, torrent: bytes, files: list[dict]) -> str | None:
        """The text of the torrent's NFO, or None (no NFO, no Deluge, timeout, error)."""
        d = self.deluge
        if d is None:
            if not self._warned:
                log.warning("NFO reads are on but Deluge is not configured")
                self._warned = True
            return None
        nfos = meta.nfo_files(files)
        if not nfos:
            return None
        idx = files.index(nfos[0])
        with self._lock:
            tid = None
            try:
                opts = {"download_location": self.nfo_dir, "add_paused": False,
                        "file_priorities": [1 if i == idx else 0 for i in range(len(files))]}
                got = d.call("core.add_torrent_file", "nfo.torrent", base64.b64encode(torrent).decode(), opts)
                if not got:
                    raise ClientError("deluge refused the torrent (already added?)")
                tid = str(got).lower()  # only a torrent we added is ever removed
                d.ensure_label(LABEL)
                try:
                    d.call("label.set_torrent", tid, LABEL)
                except ClientError:
                    pass
                deadline = self._clock() + self.timeout
                while True:
                    st = d.call("web.get_torrent_status", tid, ["file_progress", "files"]) or {}
                    progress = st.get("file_progress") or []
                    if idx < len(progress) and progress[idx] >= 1.0:
                        path = st["files"][idx]["path"]
                        break
                    if self._clock() > deadline:
                        log.info("NFO not downloaded in %ds", self.timeout)
                        return None
                    self._sleep(self.poll)
                with open(os.path.join(self.local_dir, path), "rb") as f:
                    return f.read(MAX_NFO).decode("utf-8", "replace")
            except (ClientError, OSError, KeyError, IndexError) as e:
                log.info("NFO read failed: %s", e)
                return None
            finally:
                if tid:
                    try:
                        d.remove(tid, True)
                    except ClientError as e:
                        log.warning("cannot remove NFO torrent %s: %s", tid, e)
