"""Downloads through Deluge: start, follow, judge (stall watchdog), remove, and read the first
bytes of a release (probe_header). The importer takes over a 'completed' download."""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
from datetime import datetime
from typing import Callable

from . import tiers
from .deluge import ClientError, Deluge, fetch_release

from . import meta
from .config import Conf
from .release import file_is_episode, norm, parse
from .store import Store, now

log = logging.getLogger("jellyboost-grab.downloads")

SUB_EXT = {"srt", "ass", "ssa", "vtt", "sup", "sub", "idx"}
ACTIVE = "Downloading"
METADATA = "Downloading Metadata"
FINAL = ("imported", "rejected", "failed", "removed")
HOLD = "dl:{}:holding"  # kv: a stalled download kept for want of another release (Downloads._hold)
ORPHAN_AGE = 3600  # s: a torrent with our label and no download is removed after this
MAX_RECHECKS = 3  # a finished torrent whose files aren't on disk
ALREADY_IN_SESSION = re.compile(r"already in session \(([0-9a-fA-F]{40})\)")
STALL_PREFIXES = ("dead:", "stalled:", "too slow:", "no metadata")
STATUS_KEYS = ["files", "file_progress", "save_path", "state", "total_done", "total_wanted", "progress",
               "download_payload_rate", "eta"]



HEAD = 64 * 1024


def _head_written(path: str) -> bool:
    """Whether the start of a file being downloaded is there: a torrent writes its pieces where they belong, so a file
    can have its 20 MB elsewhere while its first bytes are still zeros. A missing file is left to ffprobe."""
    try:
        with open(path, "rb") as f:
            head = f.read(HEAD)
    except OSError:
        return True
    return bool(head.strip(b"\0"))

class DryRun(Exception):
    """A full download was asked for in dry-run mode."""


class DownloadError(Exception):
    pass


# ---- file selection (pure)

def select_files(files: list[dict], episodes: list[dict], release) -> tuple[list[int], list[int]]:
    """Indexes of the video files to download (one movie file, or one per wanted episode of a pack)
    and of the sidecar subtitles that belong to them."""
    vids = meta.videos(files)
    vid_ids = {id(v) for v in vids}
    indexed = [(i, f) for i, f in enumerate(files) if id(f) in vid_ids]
    if not indexed:
        return [], []
    chosen: list[int] = []
    if not episodes or not release.pack:
        chosen = [max(indexed, key=lambda p: p[1]["size"])[0]]
    else:
        for ep in episodes:
            best = None
            for i, f in indexed:
                if file_is_episode(f["path"], ep["season"], ep["episode"]):
                    if best is None or f["size"] > files[best]["size"]:
                        best = i
            if best is not None and best not in chosen:
                chosen.append(best)
    subs = [i for i, f in enumerate(files)
            if meta.ext(f["path"]) in SUB_EXT and meta.sidecar_subs([f])
            and any(sub_belongs(f["path"], files[v]["path"], len(indexed)) for v in chosen)]
    return sorted(chosen), subs


def sub_belongs(sub: str, video: str, video_count: int) -> bool:
    """Does the subtitle file `sub` go with `video` (paths relative to the torrent)?"""
    if video_count == 1:
        return True
    stem = os.path.splitext(os.path.basename(video))[0].lower()
    if stem and stem in sub.lower():
        return True
    sp, vp = parse(os.path.basename(sub)), parse(os.path.basename(video))
    return bool(sp.episodes and sp.episodes == vp.episodes and sp.season in (None, vp.season))


def saved_files(store: Store, download_id: int) -> list[dict]:
    """The files a completed download left on disk: [{path (local), size, kind: video|sub}]."""
    raw = store.kv_get(f"dl:{download_id}:files")
    return json.loads(raw) if raw else []


def block_keys(row: dict) -> list[str]:
    rel = row.get("release") or {}
    keys = [rel.get("infoHash"), row.get("info_hash"), norm(rel.get("title") or "") or None]
    return list(dict.fromkeys(k for k in keys if k))


# ---- watchdog rules (ported from arr-releases)

def dead(conf: Conf, t: dict, now_ts: float, healthy: bool, network_ok: bool) -> str | None:
    """'dead ...' for a torrent that downloaded nothing in its first grace period."""
    if int(t.get("total_done") or 0) > 0:
        return None
    age = now_ts - float(t.get("time_added") or now_ts)
    if age + conf.tick <= conf.grace:
        return None
    if not network_ok or not (healthy or str(t.get("tracker_status") or "").startswith("Announce OK")):
        return None
    return f"dead: nothing downloaded in {max(int(age // 60), 1)} min"


def verdict(conf: Conf, row: dict, t: dict, now_ts: float) -> str | None:
    """'stalled ...' / 'too slow ...' when the torrent must go, else None."""
    if row["stalled_for"] >= conf.stall_min:
        return f"stalled: no progress for {int(row['stalled_for'] // 60)} min"
    old = [s for s in row["samples"] if now_ts - s[0] >= conf.slow_window]
    if not old:
        return None
    t0, d0 = old[-1]
    done = int(t.get("total_done") or 0)
    rate = (done - d0) / max(now_ts - t0, 1)
    left = max(int(t.get("total_wanted") or 0) - done, 0)
    eta = left / rate if rate > 0 else float("inf")
    if rate < conf.slow_rate:
        return f"too slow: {rate / 1024:.0f} KiB/s over {int((now_ts - t0) // 60)} min"
    if eta > conf.max_eta:
        return f"too slow: {eta / 3600:.0f} h left at {rate / 1024:.0f} KiB/s"
    return None


def default_fetch(raw: dict) -> bytes | str:
    """The .torrent bytes of a Prowlarr result, or a magnet URI. Prowlarr gives a magnet as a proxy URL in magnetUrl
    (it redirects to the magnet), and often the magnet itself as guid; the info hash is the last resort."""
    err = None
    for url in (raw.get("downloadUrl"), raw.get("magnetUrl")):
        if not url:
            continue
        try:
            got = fetch_release(url)
            if isinstance(got, str) or got[:1] == b"d":
                return got
            err = "not a torrent"
        except ClientError as e:
            err = str(e)
    guid = raw.get("guid") or ""
    if guid.startswith("magnet:"):
        return guid
    h = raw.get("infoHash") or ""
    if re.fullmatch(r"[0-9a-fA-F]{40}", h):
        return f"magnet:?xt=urn:btih:{h.lower()}"
    if err:
        raise DownloadError(f"cannot fetch the torrent: {err}")
    raise DownloadError("the result has no download link")


class Downloads:
    def __init__(self, conf: Conf, store: Store, deluge: Deluge, fetch: Callable[[dict], bytes | str] = default_fetch,
                 ffprobe: Callable[[str], dict] | None = None, wg_age: Callable[[float], float | None] | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time):
        self.conf, self.store, self.deluge = conf, store, deluge
        self._fetch, self._ffprobe, self._wg_age, self._sleep, self._clock = fetch, ffprobe, wg_age, sleep, clock
        self._probe_lock = threading.Lock()
        self._missing: dict[int, int] = {}
        self.probe_poll = 2.0
        # False when Deluge can't be used at all (no password: degraded mode); then nothing calls it
        self.enabled = True

    # ---- start

    def start(self, title: dict, episode_ids: list[int], candidate, purpose: str, search_id: int | None = None) -> int:
        if self.conf.dry_run:
            raise DryRun(candidate.raw.get("title"))
        raw = candidate.raw
        source = self._fetch(raw)
        episodes = [e for e in (self.store.get("episodes", i) for i in episode_ids) if e]
        opts: dict = {"download_location": self.conf.downloads_deluge, "add_paused": False}
        selected: list[int] | None = None
        size = raw.get("size") or 0
        if isinstance(source, bytes):
            try:
                files = meta.torrent_files(source)
            except meta.TorrentError as e:
                raise DownloadError(f"bad torrent: {e}") from e
            vids, subs = select_files(files, episodes, candidate.release)
            if not vids:
                raise DownloadError("no video file for the wanted episodes")
            selected = vids + subs
            opts["file_priorities"] = [1 if i in selected else 0 for i in range(len(files))]
            size = sum(files[i]["size"] for i in selected)
        try:
            self.deluge.ensure_label(self.conf.label)
            try:
                if isinstance(source, bytes):
                    tid = self.deluge.call("core.add_torrent_file", "release.torrent", base64.b64encode(source).decode(), opts)
                else:
                    tid = self.deluge.call("core.add_torrent_magnet", source, opts)
            except ClientError as e:
                tid = self._adopt(e, selected)
            if not tid:
                raise DownloadError("deluge refused the torrent (already added?)")
            tid = str(tid).lower()
            if self.store.q("SELECT id FROM downloads WHERE info_hash=? AND state IN ('queued','downloading','completed')", (tid,)):
                raise DownloadError("already downloading")
            try:
                self.deluge.call("label.set_torrent", tid, self.conf.label)
            except ClientError:
                pass
        except ClientError as e:
            raise DownloadError(str(e)) from e
        rel = candidate.release
        did = self.store.insert("downloads", {
            "title_id": title["id"], "episode_ids": list(episode_ids), "search_id": search_id, "purpose": purpose,
            "release": candidate.to_dict(), "info_hash": tid, "indexer": raw.get("indexer"), "grp": rel.group,
            "state": "downloading", "progress": 0, "size": size, "added_at": now(), "updated_at": now(),
            "expected": candidate.estimate.to_dict() if candidate.estimate else None})
        if selected is None:
            self.store.kv_put(f"dl:{did}:pending", "1")
        self._bump(rel.group, raw.get("indexer"), grabbed=1)
        self.store.event("grabbed", title["id"], episode_ids[0] if episode_ids else None, did,
                         release=raw.get("title"), purpose=purpose, indexer=raw.get("indexer"))
        return did

    def _adopt(self, error: ClientError, selected: list[int] | None) -> str:
        """Deluge already has the torrent (left by Sonarr or Radarr, or added by hand): take it over, with its data,
        instead of failing. Any other error is raised again."""
        m = ALREADY_IN_SESSION.search(str(error))
        if not m:
            raise error
        tid = m.group(1).lower()
        log.info("torrent %s is already in Deluge: taken over", tid)
        if selected is not None:
            st = self._status(tid)
            n = len(st.get("files") or [])
            if n:
                self.deluge.call("core.set_torrent_options", tid, {"file_priorities": [1 if i in selected else 0 for i in range(n)]})
        self.deluge.call("core.resume_torrents", [tid])
        return tid

    def _bump(self, group: str | None, indexer: str | None, **counts: int) -> None:
        if group:
            self.store.bump(f"group:{group}", **counts)
        if indexer:
            self.store.bump(f"indexer:{indexer}", **counts)

    # ---- follow
    def poll(self) -> dict:
        """Update the running downloads from Deluge; clean up the finished ones. Returns counts."""
        if not self.enabled:
            return {"connected": False, "disabled": True}
        try:
            torrents = self.deluge.torrents()
        except ClientError as e:
            log.warning("poll: %s", e)
            return {"connected": False}
        counts = {"connected": True, "running": 0, "completed": 0, "failed": 0}
        for row in self.store.q("SELECT * FROM downloads WHERE state IN ('queued','downloading')"):
            t = torrents.get((row["info_hash"] or "").lower())
            if t is None:
                n = self._missing[row["id"]] = self._missing.get(row["id"], 0) + 1
                if n >= 2:
                    self._fail(row, "torrent vanished from Deluge")
                    counts["failed"] += 1
                continue
            self._missing.pop(row["id"], None)
            try:
                done = self._follow(row, t)
            except ClientError as e:
                log.warning("download %s: %s", row["id"], e)
                continue
            counts["completed" if done else "running"] += 1
        removed = self._sweep(torrents)
        self._orphans({k: v for k, v in torrents.items() if k not in removed}, self._clock())
        return counts

    def _follow(self, row: dict, t: dict) -> bool:
        did = row["id"]
        if self.store.kv_get(f"dl:{did}:pending"):
            if t.get("state") == METADATA:
                return False
            if not self._resolve_pending(row):
                return False
            row = self.store.get("downloads", did)
        fields = {"progress": round(float(t.get("progress") or 0) / 100, 4), "rate": t.get("download_payload_rate"),
                  "eta": t.get("eta"), "size": t.get("total_wanted") or row.get("size"), "updated_at": now()}
        finished = (t.get("is_finished") or t.get("state") == "Seeding" or float(t.get("progress") or 0) >= 100)
        if finished and t.get("state") != METADATA:
            if self._complete(row, t, fields):
                return True
        self.store.update("downloads", did, fields)
        return False

    def _status(self, tid: str) -> dict:
        return self.deluge.call("web.get_torrent_status", tid, STATUS_KEYS) or {}

    def _episodes(self, row: dict) -> list[dict]:
        return [e for e in (self.store.get("episodes", i) for i in row.get("episode_ids") or []) if e]

    def _resolve_pending(self, row: dict) -> bool:
        """A magnet's metadata has arrived: pick the files now."""
        st = self._status(row["info_hash"])
        files = st.get("files") or []
        if not files:
            return False
        rel = parse((row["release"] or {}).get("title") or "")
        vids, subs = select_files(files, self._episodes(row), rel)
        if not vids:
            self.remove(row["id"], True, "no video file for the wanted episodes")
            return False
        sel = vids + subs
        self.deluge.call("core.set_torrent_options", row["info_hash"], {"file_priorities": [1 if i in sel else 0 for i in range(len(files))]})
        self.store.x("DELETE FROM kv WHERE key=?", (f"dl:{row['id']}:pending",))
        self.store.update("downloads", row["id"], {"size": sum(files[i]["size"] for i in sel)})
        return True

    def _complete(self, row: dict, t: dict, fields: dict) -> bool:
        st = self._status(row["info_hash"])
        files, progress = st.get("files") or [], st.get("file_progress") or []
        rel = parse((row["release"] or {}).get("title") or "")
        vids, subs = select_files(files, self._episodes(row), rel)
        if not vids:
            self._fail(row, "no video file in the finished torrent")
            return False
        base = self.conf.deluge_to_local(st.get("save_path") or t.get("save_path") or self.conf.downloads_deluge)
        out = []
        for i in vids + subs:
            if i < len(progress) and progress[i] < 1.0:
                return False  # priorities changed under us, or the last pieces are still checking
            out.append({"path": os.path.join(base, files[i]["path"]), "size": files[i]["size"],
                        "kind": "video" if i in vids else "sub"})
        missing = [f["path"] for f in out if not os.path.exists(f["path"])]
        if missing:
            return self._recheck(row, st, missing)
        self.store.x("DELETE FROM kv WHERE key=?", (f"dl:{row['id']}:rechecks",))
        self.store.kv_put(f"dl:{row['id']}:files", json.dumps(out))
        fields.update(state="completed", progress=1, rate=0, eta=0, finished_at=now())
        self.store.update("downloads", row["id"], fields)
        self.store.event("downloaded", row["title_id"], None, row["id"], files=len(out))
        return True

    def _recheck(self, row: dict, st: dict, missing: list[str]) -> bool:
        """Deluge says finished but a file isn't on disk: have Deluge check its data again (it then downloads what is
        missing), up to MAX_RECHECKS times before failing."""
        key = f"dl:{row['id']}:rechecks"
        n = int(self.store.kv_get(key) or 0)
        what = f"{missing[0]} is missing (Deluge: {st.get('state')}, save path {st.get('save_path')})"
        if n >= MAX_RECHECKS:
            self._fail(row, what)
            return False
        log.warning("%s; recheck %d/%d", what, n + 1, MAX_RECHECKS)
        self.store.kv_put(key, str(n + 1))
        try:
            self.deluge.call("core.force_recheck", [row["info_hash"]])
        except ClientError as e:
            log.warning("recheck of %s: %s", row["info_hash"], e)
        return False

    def _fail(self, row: dict, error: str) -> None:
        log.warning("download %s failed: %s", row["id"], error)
        self.store.update("downloads", row["id"], {"state": "failed", "error": error, "finished_at": now(), "updated_at": now()})
        self._bump(row.get("grp"), row.get("indexer"), failed=1)
        self.store.event("failed", row["title_id"], None, row["id"], error=error)

    def _orphans(self, torrents: dict[str, dict], now_ts: float) -> None:
        """Torrents with our label that no download tracks any more (left by a failed removal): removed with their data,
        once older than ORPHAN_AGE so that a probe or an NFO read in progress is never touched."""
        for tid, t in torrents.items():
            if t.get("label") != self.conf.label or now_ts - float(t.get("time_added") or now_ts) < ORPHAN_AGE:
                continue
            if self.store.q("SELECT 1 FROM downloads d WHERE info_hash=? AND (state IN ('queued','downloading','completed',"
                            "'importing') OR NOT EXISTS (SELECT 1 FROM kv WHERE key='dl:'||d.id||':cleaned'))", (tid,)):
                continue  # tracked: running, or finished and not yet removed (a private one seeding)
            try:
                self.deluge.remove(tid, True)
                log.info("removed %s: our label, no download tracks it", t.get("name"))
            except ClientError as e:
                log.warning("cannot remove orphan %s: %s", tid, e)

    # Deluge states in which a finished torrent is still seeding (or about to): kept. Queued (more torrents than
    # Deluge's max_active_seeding, the newest first) or Paused (Deluge's own ratio rule, or by hand) means it has
    # stopped seeding it.
    SEEDING_STATES = ("Seeding", "Checking", "Allocating", "Moving", "Downloading")

    def minimum_met(self, t: dict) -> bool:
        """A private download is never removed before it has seeded the minimum time or reached the minimum ratio."""
        return (float(t.get("ratio") or 0) >= self.conf.private_seed_ratio
                or float(t.get("seeding_time") or 0) >= self.conf.private_seed_hours * 3600)

    def seeding(self, row: dict, t: dict | None) -> bool:
        """A finished download from a private tracker keeps seeding (its file was copied into the library, so the
        downloads folder copy can stay): always until its minimum is met, then as long as Deluge seeds it."""
        if not t or not self.conf.private(row.get("indexer")) or row["state"] not in ("imported", "rejected"):
            return False
        return not self.minimum_met(t) or t.get("state") in self.SEEDING_STATES

    def _sweep(self, torrents: dict[str, dict] | None = None) -> set[str]:
        """Remove the data of downloads whose import is over (a private one once it has stopped seeding, or for
        free space). Returns the info hashes removed."""
        removed: set[str] = set()
        # a torrent another download still uses stays (a season pack taken over for another episode): removing it under
        # that download breaks Deluge 2.1 (a torrent left without its libtorrent handle, every status call failing)
        rows = self.store.q("SELECT * FROM downloads d WHERE state IN ('imported','rejected','failed') AND info_hash IS NOT NULL"
                            " AND NOT EXISTS (SELECT 1 FROM kv WHERE key='dl:'||d.id||':cleaned')"
                            " AND NOT EXISTS (SELECT 1 FROM downloads o WHERE o.info_hash=d.info_hash AND o.id != d.id"
                            " AND o.state IN ('queued','downloading','completed','importing'))")
        seeds = []
        for row in rows:
            t = torrents.get(row["info_hash"].lower()) if torrents is not None else None
            if torrents is not None and self.seeding(row, t):
                seeds.append((row, t))
                continue
            if self._clean(row, removed) and t and self.conf.private(row.get("indexer")):
                self.store.event("seeded", row["title_id"], None, row["id"], ratio=t.get("ratio"), state=t.get("state"),
                                 hours=round(float(t.get("seeding_time") or 0) / 3600, 1))
        self._make_room(seeds, removed)
        return removed

    def _clean(self, row: dict, removed: set[str]) -> bool:
        try:
            self.deluge.remove(row["info_hash"], True)
        except ClientError as e:
            log.warning("cannot remove torrent %s: %s", row["info_hash"], e)
            return False
        self.store.kv_put(f"dl:{row['id']}:cleaned", "1")
        removed.add(row["info_hash"].lower())
        return True

    def _make_room(self, seeds: list[tuple[dict, dict]], removed: set[str]) -> None:
        """Below Conf.seed_min_free_gb free on the downloads disk, the oldest seeds past their minimum are removed."""
        done = [(r, t) for r, t in seeds if self.minimum_met(t)]
        if not done:
            return
        try:
            short = self.conf.seed_min_free_gb * 1e9 - self.deluge.free_space(self.conf.downloads_deluge)
        except (ClientError, TypeError, ValueError) as e:
            log.debug("free space unknown: %s", e)
            return
        for row, t in sorted(done, key=lambda p: float(p[1].get("time_added") or 0)):
            if short <= 0:
                return
            if self._clean(row, removed):
                short -= int(t.get("total_wanted") or 0)
                log.info("stopped seeding %s for free space", t.get("name"))
                self.store.event("seeded", row["title_id"], None, row["id"], ratio=t.get("ratio"), freeSpace=True,
                                 hours=round(float(t.get("seeding_time") or 0) / 3600, 1))

    def stop_seeding(self, download_id: int) -> None:
        """Remove a finished download's torrent and data now (the library file stays)."""
        row = self.store.get("downloads", download_id)
        if not row or not row.get("info_hash"):
            raise KeyError(download_id)
        if row["state"] not in FINAL:
            raise ValueError("the download is not finished")
        self.deluge.remove(row["info_hash"], True)
        self.store.kv_put(f"dl:{download_id}:cleaned", "1")
        self.store.event("seeded", row["title_id"], None, download_id, by="dashboard")

    # ---- remove
    def remove(self, download_id: int, blocklist: bool, reason: str) -> None:
        row = self.store.get("downloads", download_id)
        if not row:
            raise KeyError(download_id)
        if row["info_hash"]:
            try:
                self.deluge.remove(row["info_hash"], True)
                self.store.kv_put(f"dl:{download_id}:cleaned", "1")
            except ClientError as e:
                log.warning("cannot remove torrent %s: %s", row["info_hash"], e)
        if row["state"] not in FINAL:
            self.store.update("downloads", download_id, {"state": "removed", "error": reason, "finished_at": now(), "updated_at": now()})
        if blocklist:
            rel = row.get("release") or {}
            for key in block_keys(row):
                self.store.block(row["title_id"], key, rel.get("title"), reason)
            self._bump(row.get("grp"), row.get("indexer"), blocklisted=1)
        self.store.event("deleted", row["title_id"], None, download_id, reason=reason, blocklisted=blocklist)

    # ---- stall watchdog
    def _network_down(self, now_ts: float) -> str | None:
        if not self.deluge.connected():
            return "Deluge is not connected"
        if self._wg_age:
            try:
                age = self._wg_age(now_ts)
            except ClientError as e:
                return f"cannot check the VPN tunnel: {e}"
            if age is not None and age > self.conf.wg_max_age:
                return f"VPN tunnel has no handshake for {age:.0f}s"
        return None

    def _stall_get(self, did: int) -> dict | None:
        raw = self.store.kv_get(f"stall:{did}")
        return json.loads(raw) if raw else None

    def _stall_put(self, did: int, row: dict) -> None:
        self.store.kv_put(f"stall:{did}", json.dumps(row))

    def watch(self) -> list[dict]:
        """One watchdog pass; returns the actions taken (or that would be, in dry run)."""
        if not self.enabled:
            return []
        now_ts = self._clock()
        down = self._network_down(now_ts)
        if down and "not connected" in down:
            log.info("watchdog skipped: %s", down)
            return []
        try:
            torrents = self.deluge.torrents()
        except ClientError as e:
            log.warning("watchdog: %s", e)
            return []
        rows = {r["id"]: r for r in self.store.q("SELECT * FROM downloads WHERE state='downloading'")}
        active: dict[int, tuple[dict, dict]] = {}
        for did, r in rows.items():
            t = torrents.get((r["info_hash"] or "").lower())
            if t and t.get("state") in (ACTIVE, METADATA) and not t.get("is_finished"):
                t.setdefault("time_added", datetime.fromisoformat(r["added_at"]).timestamp())
                active[did] = (r, t)
        moving = any((t.get("download_payload_rate") or 0) > 0 or (t.get("upload_payload_rate") or 0) > 0
                     for t in torrents.values())
        for did, (r, t) in active.items():
            prev = self._stall_get(did)
            if prev and int(t.get("total_done") or 0) > (prev["last_done"] or 0):
                moving = True
        # nothing moving is an outage only when no tracker answers either: dead downloads alone stop everything moving,
        # and then they must still be judged (they would block the queue for good)
        answered = any(str(t.get("tracker_status") or "").startswith("Announce OK") for t in torrents.values())
        healthy = down is None and (moving or answered or not active)
        if not healthy:
            log.info("clocks paused: %s", down or "nothing is moving in Deluge")
        actions = []
        for did, (r, t) in active.items():
            done = int(t.get("total_done") or 0)
            if t.get("state") == METADATA:
                age = now_ts - float(t["time_added"])
                if healthy and age > self.conf.grace:
                    act = self._act(r, t, f"no metadata after {int(age // 60)} min")
                    if act:
                        actions.append(act)
                continue
            row = self._stall_get(did) or {"last_done": done, "stalled_for": 0.0, "samples": [], "seen": now_ts}
            why = dead(self.conf, t, now_ts, healthy, down is None)
            if why:
                act = self._act(r, t, why)
                if act:
                    actions.append(act)
                continue
            if now_ts - float(t["time_added"]) < self.conf.grace:
                row.update(last_done=done, stalled_for=0.0, samples=[[now_ts, done]], seen=now_ts)
                self._stall_put(did, row)
                continue
            dt = max(now_ts - (row["seen"] or now_ts), 0)
            if healthy:
                row["stalled_for"] = 0.0 if done > (row["last_done"] or 0) else row["stalled_for"] + dt
                row["samples"].append([now_ts, done])
                keep_from = now_ts - self.conf.slow_window * 1.5
                old = [s for s in row["samples"] if s[0] < keep_from]
                row["samples"] = old[-1:] + [s for s in row["samples"] if s[0] >= keep_from]
            else:
                row["samples"] = [[now_ts, done]]  # restart the speed window after an outage
            row["last_done"], row["seen"] = done, now_ts
            self._stall_put(did, row)
            why = verdict(self.conf, row, t, now_ts) if healthy else None
            if healthy and not why:
                self._revived(did, t.get("name") or r["info_hash"])  # judged fine again: held no more
            if why:
                act = self._act(r, t, why)
                if act:
                    actions.append(act)
                    self._stall_put(did, {"last_done": done, "stalled_for": 0.0, "samples": [[now_ts, done]], "seen": now_ts})
        return actions

    def _act(self, row: dict, t: dict, why: str) -> dict | None:
        did, name = row["id"], t.get("name") or row["info_hash"]
        like = " OR ".join("error LIKE ?" for _ in STALL_PREFIXES)
        n = self.store.one(f"SELECT COUNT(*) AS n FROM downloads WHERE title_id=? AND episode_ids=? AND ({like})",
                           (row["title_id"], json.dumps(row["episode_ids"]), *(p + "%" for p in STALL_PREFIXES)))["n"]
        if n >= self.conf.max_replacements:
            flag = f"dl:{did}:stall-cap"
            if not self.store.kv_get(flag):
                log.warning("%s: %s, but %d releases were already replaced; leaving it", name, why, n)
                self.store.kv_put(flag, "1")
            return None
        if row.get("purpose") == "missing" and not self._alternative(row):
            self._hold(row, name, why)
            return None
        if self.conf.dry_run:
            log.info("[dry-run] %s: %s; would remove, blocklist and search again", name, why)
            return {"downloadId": did, "torrent": name, "reason": why, "dryRun": True}
        self.remove(did, True, why)
        self._bump(row.get("grp"), row.get("indexer"), stalled=1)
        self.store.event("stalled", row["title_id"], None, did, reason=why)
        self.store.x("DELETE FROM kv WHERE key=?", (f"stall:{did}",))
        log.info("%s: %s; removed, blocklisted (%d/%d)", name, why, n + 1, self.conf.max_replacements)
        return {"downloadId": did, "torrent": name, "reason": why}

    # ---- held: stalled with no other release to try
    def _alternative(self, row: dict) -> bool:
        """Whether the download's search has another release to start: untried, not blocklisted, within max_attempts."""
        s = self.store.get("searches", row["search_id"]) if row.get("search_id") else None
        d = (s or {}).get("decision") or {}
        tried = d.get("tried") or []
        if len(tried) >= self.conf.max_attempts:
            return False
        mine = {k.lower() for k in block_keys(row)}
        blocked = {k.lower() for k in self.store.blocked(row["title_id"])}
        return any(e["key"] not in tried and e["key"].lower() not in mine | blocked for e in d.get("queue") or [])

    def _hold(self, row: dict, name: str, why: str) -> None:
        """A missing item's only release, stalled: kept in Deluge (its seeders may come back, and the swarm's peers
        behind routers reach us only when they next ask their tracker), while the scheduler searches for another
        release every HUNT_EVERY (Scheduler._hunt). Held downloads do not count against max_downloads."""
        key = HOLD.format(row["id"])
        if self.store.kv_get(key):
            return
        self.store.kv_put(key, json.dumps({"since": now(), "reason": why}))
        self.store.event("holding", row["title_id"], None, row["id"], reason=why)
        log.info("%s: %s, but no other release: kept, searching again for one", name, why)

    def _revived(self, did: int, name: str) -> None:
        if self.store.kv_get(HOLD.format(did)):
            self.store.x("DELETE FROM kv WHERE key=?", (HOLD.format(did),))
            log.info("%s: downloading again: no longer held", name)

    def held(self) -> list[dict]:
        return self.store.q("SELECT d.* FROM downloads d JOIN kv ON kv.key='dl:' || d.id || ':holding'"
                            " WHERE d.state='downloading' ORDER BY d.id")

    # ---- probe the first bytes
    def probe_header(self, candidate, title: dict) -> tiers.Streams | None:
        """Streams read from the first conf.probe_bytes of the main video, or None."""
        key = candidate.key
        cached = self.store.torrent_get(key)
        if cached and cached.get("probe") is not None:
            p = cached["probe"]
            return None if p.get("unreadable") else tiers.Streams(audio=p.get("audio", []), subs=p.get("subs", []))
        with self._probe_lock:
            try:
                result = self._probe(candidate)
            except (ClientError, DownloadError, meta.TorrentError, OSError) as e:
                log.info("probe %s: %s", candidate.raw.get("title"), e)
                return None
        if result is False:  # timed out or could not start: try again another day
            return None
        self.store.torrent_put(key, probe=result.to_dict() if result else {"unreadable": True})
        self.store.event("probed", title["id"], None, None, release=candidate.raw.get("title"),
                         streams=result.to_dict() if result else None)
        return result

    def _probe(self, candidate) -> tiers.Streams | None | bool:
        """Streams, None (unreadable), or False (no verdict: timeout, refused)."""
        d, conf = self.deluge, self.conf
        deadline = self._clock() + conf.probe_timeout
        source = self._fetch(candidate.raw)
        opts: dict = {"download_location": conf.downloads_deluge.rstrip("/") + "/probe", "add_paused": False,
                      "prioritize_first_last_pieces": True, "sequential_download": True}
        idx = None
        if isinstance(source, bytes):
            files = meta.torrent_files(source)
            vids = meta.videos(files)
            if not vids:
                return None
            idx = files.index(max(vids, key=lambda f: f["size"]))
            opts["file_priorities"] = [1 if i == idx else 0 for i in range(len(files))]
        tid = None
        try:
            d.ensure_label(conf.label)
            try:
                if isinstance(source, bytes):
                    got = d.call("core.add_torrent_file", "probe.torrent", base64.b64encode(source).decode(), opts)
                else:
                    got = d.call("core.add_torrent_magnet", source, opts)
            except ClientError as e:
                m = ALREADY_IN_SESSION.search(str(e))
                if not m:
                    raise
                return self._probe_existing(m.group(1).lower())
            if not got:
                log.info("probe: deluge refused the torrent (already added?)")
                return False
            tid = str(got).lower()  # only a torrent we added is ever removed
            try:
                d.call("label.set_torrent", tid, conf.label)
            except ClientError:
                pass
            last_done, last_change = -1, self._clock()
            while True:
                st = d.call("web.get_torrent_status", tid, STATUS_KEYS) or {}
                files = st.get("files") or []
                done = int(st.get("total_done") or 0)
                if done > last_done:
                    last_done, last_change = done, self._clock()
                elif self._clock() - last_change > conf.probe_stall:
                    log.info("probe: nothing downloaded in %ds (%s)", conf.probe_stall, st.get("state"))
                    return False
                if idx is None and files and st.get("state") != METADATA:
                    vids = meta.videos(files)
                    if not vids:
                        return None
                    idx = files.index(max(vids, key=lambda f: f["size"]))
                    d.call("core.set_torrent_options", tid, {"file_priorities": [1 if i == idx else 0 for i in range(len(files))]})
                elif idx is not None:
                    progress = st.get("file_progress") or []
                    if done >= conf.probe_bytes or (idx < len(progress) and progress[idx] >= 1.0):
                        path = os.path.join(conf.deluge_to_local(st.get("save_path") or opts["download_location"]),
                                            files[idx]["path"])
                        if _head_written(path):  # the bytes may be elsewhere in the file: wait for its start
                            break
                if self._clock() > deadline:
                    log.info("probe: %d bytes not downloaded in %ds", conf.probe_bytes, conf.probe_timeout)
                    return False
                self._sleep(self.probe_poll)
            try:
                r = self._probe_file(path)
            except Exception as e:  # ffprobe cannot read it: an MP4 with its index at the end, say
                if not _head_written(path):  # its start is still missing: no verdict, try another day
                    log.info("probe: %s not readable yet: %s", path, e)
                    return False
                log.info("probe: %s unreadable: %s", path, e)
                return None
            streams = r["streams"]
            return streams if r.get("video") and streams.audio else None
        finally:
            if tid:
                try:
                    d.remove(tid, True)
                except ClientError as e:
                    log.warning("cannot remove probe torrent %s: %s", tid, e)

    def _probe_existing(self, tid: str) -> tiers.Streams | None | bool:
        """Deluge already has the torrent (a download of ours, or one left by Sonarr or Radarr): read its main video in
        place once it is complete, never changing or removing that torrent. Its pieces may have arrived in any order, so
        a partial file gives no verdict."""
        st = self._status(tid)
        files = st.get("files") or []
        vids = meta.videos(files)
        if not vids:
            return False if not files else None
        idx = files.index(max(vids, key=lambda f: f["size"]))
        progress = st.get("file_progress") or []
        if idx >= len(progress) or progress[idx] < 1.0:
            log.info("probe: torrent %s is already in Deluge, its video not complete yet", tid)
            return False
        path = os.path.join(self.conf.deluge_to_local(st.get("save_path") or self.conf.downloads_deluge), files[idx]["path"])
        try:
            r = self._probe_file(path)
        except Exception as e:
            log.info("probe: %s unreadable: %s", path, e)
            return None
        streams = r["streams"]
        return streams if r.get("video") and streams.audio else None

    def _probe_file(self, path: str) -> dict:
        if self._ffprobe is None:
            from . import probe
            return probe.ffprobe(path)
        return self._ffprobe(path)
