"""Import a completed download into the library: measure, accept or reject, copy through a
temporary name, move the replaced file to undo, ask Jellyboost to scan the folders."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable

from . import choose, combine, tiers

from . import downloads as dl
from .config import Conf
from .release import file_is_episode, parse
from .search import season_key
from .store import Store, now

log = logging.getLogger("jellyboost-grab.importer")

DURATION_TOLERANCE = 0.10
MIN_DURATION = 60.0
# A series' TMDB runtime is a typical episode, and TMDB lists double-length episodes (premieres, finales, reunions) at
# that length too (90 Day Fiancé S06: 86-min files, 43 min on TMDB): against it a longer file is fine up to this much.
EPISODE_STRETCH = 2.5
SPACE_MARGIN = 1.1
BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class ImportFailed(Exception):
    pass


class RestoreError(ValueError):
    pass


def clean(name: str) -> str:
    return BAD_CHARS.sub("", name).strip().rstrip(".").strip()


def lang2(lang: str) -> str:
    """'english' -> 'en'."""
    codes = sorted(tiers.LANG_CODES.get(lang, ()), key=lambda c: (len(c) != 2, len(c), c))
    return codes[0] if codes else lang[:2]


def streams_of(m: dict) -> tiers.Streams:
    s = m.get("streams")
    if isinstance(s, tiers.Streams):
        return s
    s = s or {}
    return tiers.Streams(audio=list(s.get("audio", [])), subs=list(s.get("subs", [])))


def judge(current: dict | None, new: tiers.Streams, new_tier: int, original_language: str | None,
          sharper: bool = False) -> str | None:
    """None to accept the file, else the reason to reject it (rules of BUILD.md). `sharper`: the file is 1080p and
    the current one a 720p stand-in, so as good a tier is enough."""
    if not current:
        return None
    cur_tier = current.get("tier") or tiers.FLOOR
    cs = current.get("streams") or {}
    cur = tiers.Streams(audio=list(cs.get("audio", [])), subs=list(cs.get("subs", [])))
    if new_tier > cur_tier or (new_tier == cur_tier and not sharper):
        return f"not better: {tiers.label(new_tier)} against {tiers.label(cur_tier)}"
    lost = tiers.lost(cur, new, original_language)
    if lost and cur_tier < tiers.FLOOR:
        return "would lose " + ", ".join(lost)
    return None


class Importer:
    def __init__(self, conf: Conf, store: Store, library, jellyboost, measure: Callable | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.conf, self.store, self.library, self.jellyboost = conf, store, library, jellyboost
        self._measure = measure or getattr(library, "measure_file", None)
        self._clock = clock
        self._lock = threading.Lock()

    # ---- run
    def run(self, download_id: int) -> dict:
        row = self.store.get("downloads", download_id)
        if not row or row["state"] != "completed":
            raise ImportFailed(f"download {download_id} is not completed")
        with self._lock:
            title = self.store.get("titles", row["title_id"])
            if self.conf.dry_run:
                return {"state": row["state"], "dryRun": True}
            check = getattr(self.library, "archived_now", None)
            if check is not None and check(title["id"], row.get("episode_ids") or None):
                # archived by Jellyboost while it downloaded: the archive keeps the title, the download goes
                why = "archived meanwhile: the title is on Jellyboost's archive"
                self.store.update("downloads", download_id, {"state": "rejected", "error": why, "updated_at": now()})
                self.store.event("rejected", title["id"], None, download_id, reason=why)
                return {"state": "rejected", "reason": why}
            self.store.update("downloads", download_id, {"state": "importing", "updated_at": now()})
            try:
                return self._run(row, title)
            except Exception as e:  # noqa: BLE001 - any failure leaves the download 'failed' with its reason
                log.exception("import of download %s failed", download_id)
                self.store.update("downloads", download_id, {"state": "failed", "error": str(e), "updated_at": now()})
                self.store.event("failed", title["id"], None, download_id, error=str(e))
                self._bump(row, failed=1)
                return {"state": "failed", "error": str(e)}

    def _bump(self, row: dict, **counts: int) -> None:
        if row.get("grp"):
            self.store.bump(f"group:{row['grp']}", **counts)
        if row.get("indexer"):
            self.store.bump(f"indexer:{row['indexer']}", **counts)

    def _run(self, row: dict, title: dict) -> dict:
        saved = dl.saved_files(self.store, row["id"])
        if not saved:
            raise ImportFailed("the download left no file list")
        videos = [f for f in saved if f["kind"] == "video"]
        subs = [f for f in saved if f["kind"] == "sub"]
        episodes = [e for e in (self.store.get("episodes", i) for i in row.get("episode_ids") or []) if e]
        measured, imported, dirs, ready = [], [], [], []
        for v in videos:
            ep = self._episode_for(v["path"], episodes, title)
            mine = [s for s in subs if dl.sub_belongs(s["path"], v["path"], len(videos))]
            entry = {"path": v["path"], "episodeId": ep["id"] if ep else None}
            measured.append(entry)
            if title["kind"] == "series" and not ep:
                entry.update(accepted=False, reason="no wanted episode matches the file name")
                continue
            if not os.path.exists(v["path"]):
                raise ImportFailed(f"{v['path']} is missing")
            m = self._measure(v["path"], title, ep["id"] if ep else None)
            side = self._sidecars(mine)
            streams = streams_of(m)
            for _, lang, _ in side:
                if lang not in streams.subs:
                    streams.subs.append(lang)
            tier = tiers.measure(streams, title.get("original_language")).tier
            entry.update(streams=streams.to_dict(), tier=tier, covers=tiers.covers(streams, title.get("original_language")))
            current = self.store.current_file(title["id"], ep["id"] if ep else None)
            hard = self._duration_problem(m, title, current)
            res = (parse(os.path.splitext(os.path.basename(v["path"]))[0]).resolution
                   or parse((row.get("release") or {}).get("title") or "").resolution)
            sharp = bool(current) and choose.sharper(res, current.get("scene_name"))
            reason = hard or judge(current, streams, tier, title.get("original_language"), sharper=sharp)
            if reason and not hard and self._follows_season(row, title, ep, current, streams, tier):
                reason = None  # as good, and it brings the episode in line with its season's release
            ready.append((entry, ep, v, side, m, streams, tier, current, reason, hard))
        if self._season_upgrade(row, title, episodes):
            ready = self._season_verdict(ready, title)
        for entry, ep, v, side, m, streams, tier, current, reason, _hard in ready:
            if reason:
                entry.update(accepted=False, reason=reason)
                continue
            entry["accepted"] = True
            dest = self._place(row, title, ep, v, side, m, streams, tier, current)
            dirs.append(os.path.dirname(dest))
            imported.append(entry)
            entry["dest"] = dest
        self.store.update("downloads", row["id"], {"measured": measured, "updated_at": now()})
        if imported:
            self._season_moved(row, title, [e for e in episodes if any(i["episodeId"] == e["id"] for i in imported)])
            self.store.update("downloads", row["id"], {"state": "imported", "finished_at": now()})
            self._refresh(dirs)
            return {"state": "imported", "imported": len(imported), "rejected": len(measured) - len(imported)}
        reason = next((m.get("reason") for m in measured if m.get("reason")), "nothing to import")
        donor = self._as_donor(row, title, ready)
        first = next((m["streams"] for m in measured if m.get("streams")), None)
        rel = row.get("release") or {}
        for key in dl.block_keys(row):
            self.store.block(title["id"], key, rel.get("title"), reason, first)
        self._bump(row, blocklisted=1)
        self.store.event("rejected", title["id"], measured[0]["episodeId"] if measured else None, row["id"],
                         reason=reason, streams=first)
        if donor:
            # not better as a whole, but it carries audio the file lacks: the dubber takes that track (dubbing.py)
            self.store.update("downloads", row["id"], {"state": "completed", "purpose": "donor", "error": None})
            self.store.kv_put(f"dub:{row['id']}", json.dumps(donor))
            self.store.event("donor", title["id"], measured[0]["episodeId"], row["id"], **donor)
            log.info("%s: rejected as an upgrade, kept as a donor of %s %s", title.get("name"), donor["language"],
                     donor["track"])
            return {"state": "completed", "donor": donor}
        self.store.update("downloads", row["id"], {"state": "rejected", "error": reason, "finished_at": now()})
        return {"state": "rejected", "reason": reason}

    def _as_donor(self, row: dict, title: dict, ready: list[tuple]) -> dict | None:
        """A rejected upgrade of one file that has an audio or subtitle language the current file lacks, whose addition
        would lower its tier: {track, language, fileId, reachesTier} when that kind of donor is on, else None. The track
        that reaches the lowest tier wins, audio first."""
        kinds = self.conf.donor_tracks()
        if not kinds or row.get("purpose") != "upgrade" or len(ready) != 1:
            return None
        if self.conf.private(row.get("indexer")):
            return None  # a private tracker's release is never a mere donor
        _entry, _ep, _v, _side, _m, streams, _tier, current, _reason, hard = ready[0]
        if hard or not current:
            return None  # a wrong length or no video: not the same film
        has = [(reaches, kind != combine.AUDIO, kind, lang)
               for kind, lang, reaches in combine.useful_tracks(current, title.get("original_language"), kinds)
               if lang in (streams.audio if kind == combine.AUDIO else streams.subs)]
        if not has:
            return None
        reaches, _, kind, lang = min(has)
        return {"track": kind, "language": lang, "fileId": current["id"], "reachesTier": reaches}

    def _follows_season(self, row: dict, title: dict, ep: dict | None, current: dict | None, streams, tier: int) -> bool:
        """An episode of the season's target release (set when an upgrade moved the season) as good as the current
        file of another release, losing nothing: imported so that the season is one release."""
        if not (ep and current and row.get("grp")):
            return False
        target = self.store.kv_get(season_key(title["id"], ep["season"]))
        cur_group = (parse(current.get("scene_name") or "").group or "").lower()
        if not target or row["grp"].lower() != target or cur_group == target:
            return False
        cs = current.get("streams") or {}
        lost = tiers.lost(tiers.Streams(audio=list(cs.get("audio", [])), subs=list(cs.get("subs", []))), streams,
                          title.get("original_language"))
        return tier <= (current.get("tier") or tiers.FLOOR) and not lost

    def _season_moved(self, row: dict, title: dict, imported: list[dict]) -> None:
        """An upgrade from another group than the rest of the season moved it: that group becomes the season's target,
        and its other episodes are searched again now, to follow (search.py accepts the target's release at an equal tier)."""
        if title["kind"] != "series" or row.get("purpose") != "upgrade" or not row.get("grp") or not imported:
            return
        group = row["grp"].lower()
        for season in {e["season"] for e in imported}:
            key = season_key(title["id"], season)
            if self.store.kv_get(key) == group:
                continue
            others = self.store.q(
                "SELECT e.id, e.episode, f.scene_name FROM episodes e JOIN files f ON f.episode_id=e.id AND f.state='current'"
                " WHERE e.title_id=? AND e.season=?", (title["id"], season))
            behind = [o for o in others if (parse(o["scene_name"] or "").group or "").lower() != group
                      and o["id"] not in {e["id"] for e in imported}]
            if not behind:
                if self.store.kv_get(key) is not None:
                    self.store.kv_put(key, group)  # the whole season is this release now (a pack): it is the target
                continue
            self.store.kv_put(key, group)
            self.store.event("season-target", title["id"], None, row["id"], season=season, group=group,
                             behind=[o["episode"] for o in behind])
            log.info("%s season %s moves to %s: %d other episode(s) to follow", title.get("name"), season, group, len(behind))
            # the upgrade was asked for (or upgrades are automatic): the rest of the season follows it now
            stamp = self._clock().isoformat(timespec="seconds")
            for o in behind:
                self.store.x(
                    "INSERT INTO schedule(title_id,season,episode,next_at,attempts,upgrade_at) VALUES(?,?,?,?,0,?)"
                    " ON CONFLICT(title_id,season,episode) DO UPDATE SET next_at=excluded.next_at,"
                    " upgrade_at=excluded.upgrade_at", (title["id"], season, o["episode"], stamp, stamp))

    @staticmethod
    def _season_upgrade(row: dict, title: dict, episodes: list[dict]) -> bool:
        """A pack that upgrades a season (search.py covers the whole season with it): imported whole or not at all."""
        return title["kind"] == "series" and row.get("purpose") == "upgrade" and len(episodes) > 1

    def _season_verdict(self, ready: list[tuple], title: dict) -> list[tuple]:
        """A season stays one release: the pack's episodes are imported together when none gets worse and the season
        gains (an episode better, or the season one release again); an episode as good as its current file comes along.
        Otherwise none is, with the reason of the first that blocks."""
        lang = title.get("original_language")
        blocking, gain = None, False
        for entry, ep, v, side, m, streams, tier, current, reason, hard in ready:
            if hard:
                blocking = blocking or f"S{ep['season']:02d}E{ep['episode']:02d}: {hard}"
                continue
            if reason is None:
                gain = True
                continue
            cur_tier = (current or {}).get("tier") or tiers.FLOOR
            cs = (current or {}).get("streams") or {}
            lost = tiers.lost(tiers.Streams(audio=list(cs.get("audio", [])), subs=list(cs.get("subs", []))), streams, lang)
            if tier > cur_tier or (lost and cur_tier < tiers.FLOOR):
                blocking = blocking or f"S{ep['season']:02d}E{ep['episode']:02d}: {reason}"
        groups = {parse(c[7]["scene_name"] or "").group for c in ready if c[7] and c[7].get("scene_name")}
        known = groups - {None}
        gain = gain or len(known) > 1 or bool(known and None in groups)  # the season is mixed today: one release is a gain
        why = (f"the season would not stay one release: {blocking}" if blocking
               else None if gain else "not better: as good as the season's current files")
        out = []
        for entry, ep, v, side, m, streams, tier, current, reason, hard in ready:
            out.append((entry, ep, v, side, m, streams, tier, current, why, hard))
        return out

    def _episode_for(self, path: str, episodes: list[dict], title: dict) -> dict | None:
        if title["kind"] == "movie":
            return None
        for ep in episodes:
            if file_is_episode(path, ep["season"], ep["episode"]):
                return ep
        return episodes[0] if len(episodes) == 1 else None

    def _duration_problem(self, m: dict, title: dict, current: dict | None) -> str | None:
        if not m.get("video", True):
            return "no video stream"
        d = m.get("duration")
        if not d or d < MIN_DURATION:
            return f"duration {d} is too short"
        longest = 1 + DURATION_TOLERANCE
        ref = (current or {}).get("duration")  # the file it replaces: measured, the same cut
        if not ref and title.get("runtime"):
            ref = float(title["runtime"]) * 60
            if title["kind"] != "movie":
                longest = EPISODE_STRETCH
        if ref and not ref * (1 - DURATION_TOLERANCE) <= d <= ref * longest:
            return f"duration {d / 60:.0f} min against {ref / 60:.0f} min expected"
        return None

    # ---- sidecars
    @staticmethod
    def _sidecars(subs: list[dict]) -> list[tuple[dict, str, str]]:
        """[(file, language key, flag suffix)] with one file per language and flag."""
        from . import meta
        out, seen = [], set()
        for s in subs:
            langs = meta.sidecar_subs([{"path": s["path"], "size": s.get("size", 0)}])
            if not langs or os.path.splitext(s["path"])[1].lower() not in (".srt", ".ass", ".ssa", ".vtt"):
                continue
            name = os.path.basename(s["path"]).lower()
            flag = ".forced" if "forced" in name else ".sdh" if re.search(r"sdh|\bhi\b|\bcc\b", name) else ""
            if (langs[0], flag) not in seen:
                seen.add((langs[0], flag))
                out.append((s, langs[0], flag))
        return out

    # ---- layout
    def _root(self) -> str:
        return self.conf.import_root or self.conf.library

    def _mapped(self, local: str) -> str:
        """A path under conf.library as it is under the import root, when one is set."""
        if self.conf.import_root and (local == self.conf.library or local.startswith(self.conf.library.rstrip("/") + "/")):
            return os.path.join(self.conf.import_root, os.path.relpath(local, self.conf.library))
        return local

    def dest_dir(self, title: dict, ep: dict | None, current: dict | None) -> str:
        if current and not self.conf.import_root:
            return os.path.dirname(current["path"])
        if title["kind"] == "movie":
            folder = title.get("folder")
            if folder:
                return self._mapped(folder)
            return self.new_folder(os.path.join(self._root(), self.conf.movies_dir), title)
        base = self._mapped(title["folder"]) if title.get("folder") else self.new_folder(os.path.join(self._root(), self.conf.series_dir), title)
        season = ep["season"]
        if os.path.isdir(base):
            for d in sorted(os.listdir(base)):
                if re.fullmatch(rf"(?i)season 0*{season}", d) and os.path.isdir(os.path.join(base, d)):
                    return os.path.join(base, d)
        return os.path.join(base, f"Season {season}")

    @staticmethod
    def new_folder(parent: str, title: dict) -> str:
        """The folder of a title that has none yet: `<Name> (<year>) [tmdbid-<id>]`, so that Jellyfin looks the title up by
        its TMDB id instead of guessing from the name (it once matched "100 Days of Deception" to Highlander). A folder
        already there under the untagged name (`<Name> (<year>)`, or `<Name>` for a series, the layout before 1.14.0)
        is kept, never doubled."""
        name = clean(title["name"])
        dated = name + (f" ({title['year']})" if title.get("year") else "")
        legacy = [dated] + ([name] if title["kind"] == "series" and dated != name else [])
        for n in legacy:
            if os.path.isdir(os.path.join(parent, n)):
                return os.path.join(parent, n)
        return os.path.join(parent, dated + (f" [tmdbid-{title['tmdb_id']}]" if title.get("tmdb_id") else ""))

    @staticmethod
    def scene_name(path: str, row: dict) -> str:
        stem = os.path.splitext(os.path.basename(path))[0]
        r = parse(stem)
        if r.resolution or r.year:
            return clean(stem)
        title = (row.get("release") or {}).get("title")
        return clean(title) if title else clean(stem)

    def _place(self, row, title, ep, video, side, m, streams, tier, current) -> str:
        dest_dir = self.dest_dir(title, ep, current)
        stem = self.scene_name(video["path"], row) if title["kind"] == "movie" else clean(os.path.splitext(os.path.basename(video["path"]))[0])
        ext = os.path.splitext(video["path"])[1]
        final = os.path.join(dest_dir, stem + ext)
        total = video["size"] + sum(s["size"] for s, _, _ in side)
        self._check_space(dest_dir, total)
        os.makedirs(dest_dir, exist_ok=True)
        if os.path.exists(final) and not (current and current["path"] == final):
            raise ImportFailed(f"{final} already exists")
        copies = [(video["path"], final)]
        for s, lang, flag in side:
            copies.append((s["path"], os.path.join(dest_dir, f"{stem}.{lang2(lang)}{flag}{os.path.splitext(s['path'])[1].lower()}")))
        staged = [(os.path.join(os.path.dirname(dst), f".{os.path.basename(dst)}.jbg-tmp"), dst) for _, dst in copies]
        try:
            for (src, _), (tmp, _) in zip(copies, staged):
                shutil.copyfile(src, tmp)
        except OSError:
            for tmp, _ in staged:
                _rm(tmp)
            raise
        old_moved = False
        if current and current["path"] == final:
            self._to_undo(current)
            old_moved = True
        for tmp, dst in staged:
            os.replace(tmp, dst)
        if current and not old_moved:
            self._to_undo(current)
        st = os.stat(final)
        eid = ep["id"] if ep else None
        file_id = self.store.insert("files", {
            "title_id": title["id"], "episode_id": eid, "path": final, "size": st.st_size, "mtime": st.st_mtime,
            "scene_name": stem, "streams": streams.to_dict(), "tier": tier,
            "covers": tiers.covers(streams, title.get("original_language")), "duration": m.get("duration"),
            "measured_at": now(), "origin": "grab", "download_id": row["id"], "state": "current"})
        likely = (row.get("expected") or {}).get("likelyTier")
        self._bump(row, imported=1, **({} if likely is None else {"honest": 1} if tier <= likely else {"overpromised": 1}))
        self.store.event("upgraded" if current else "imported", title["id"], eid, row["id"], fileId=file_id, path=final,
                         tier=tier, label=tiers.label(tier), replaced=current["id"] if current else None)
        return final

    def swap_in(self, row, title, ep, current, merged: str, streams, tier: int, m: dict) -> int:
        """A merged file (dubbing.py: the current file plus a track) replaces the current one at the same name (.mkv).
        The old file and its subtitle files go to undo as usual; the subtitle files are copied back next to the new
        one. Returns the new file id."""
        with self._lock:
            folder = os.path.dirname(current["path"])
            stem = os.path.splitext(os.path.basename(current["path"]))[0]
            final = os.path.join(folder, stem + ".mkv")
            self._check_space(folder, os.path.getsize(merged))
            if os.path.exists(final) and final != current["path"]:
                raise ImportFailed(f"{final} already exists")
            tmp = os.path.join(folder, f".{stem}.mkv.jbg-tmp")
            try:
                shutil.copyfile(merged, tmp)
            except OSError:
                _rm(tmp)
                raise
            side = self._sidecars_on_disk(current["path"])
            self._to_undo(current)
            udir = os.path.join(self.conf.undo_dir, str(current["id"]))
            for p in side:
                shutil.copyfile(os.path.join(udir, os.path.basename(p)), p)
            os.replace(tmp, final)
            st = os.stat(final)
            eid = ep["id"] if ep else None
            file_id = self.store.insert("files", {
                "title_id": title["id"], "episode_id": eid, "path": final, "size": st.st_size, "mtime": st.st_mtime,
                "scene_name": current.get("scene_name") or stem, "streams": streams.to_dict(), "tier": tier,
                "covers": tiers.covers(streams, title.get("original_language")), "duration": m.get("duration"),
                "measured_at": now(), "origin": "combined", "download_id": row["id"], "state": "current"})
            self._refresh([folder])
            return file_id

    def add_sidecar(self, current: dict, src: str, lang: str) -> str:
        """A lined-up subtitle (dubbing.py) saved next to the current file as <name>.<code>.srt, where Jellyfin and
        the measures find it; it moves with the file (undo, merges). Returns its path."""
        with self._lock:
            folder = os.path.dirname(current["path"])
            stem = os.path.splitext(os.path.basename(current["path"]))[0]
            final = os.path.join(folder, f"{stem}.{tiers.file_code(lang)}.srt")
            if os.path.exists(final):
                raise ImportFailed(f"{final} already exists")
            tmp = os.path.join(folder, f".{stem}.srt.jbg-tmp")
            try:
                shutil.copyfile(src, tmp)
                os.replace(tmp, final)
            except OSError:
                _rm(tmp)
                raise
            self._refresh([folder])
            return final

    def _check_space(self, dest_dir: str, size: int) -> None:
        probe = dest_dir
        while not os.path.exists(probe) and os.path.dirname(probe) != probe:
            probe = os.path.dirname(probe)
        free = shutil.disk_usage(probe).free
        if free < size * SPACE_MARGIN:
            raise ImportFailed(f"not enough space in {probe}: {free // 2**20} MiB free, {int(size * SPACE_MARGIN) // 2**20} MiB needed")

    def _sidecars_on_disk(self, video_path: str) -> list[str]:
        folder, name = os.path.split(video_path)
        stem = os.path.splitext(name)[0].lower()
        try:
            names = os.listdir(folder)
        except OSError:
            return []
        return [os.path.join(folder, n) for n in names
                if n.lower().startswith(stem + ".") and n.rsplit(".", 1)[-1].lower() in dl.SUB_EXT]

    def _to_undo(self, f: dict) -> None:
        """Move a file row's video and sidecars to undo/<file id>/ and mark it 'replaced'."""
        udir = os.path.join(self.conf.undo_dir, str(f["id"]))
        os.makedirs(udir, exist_ok=True)
        for p in [f["path"], *self._sidecars_on_disk(f["path"])]:
            if os.path.exists(p):
                shutil.move(p, os.path.join(udir, os.path.basename(p)))
        self.store.update("files", f["id"], {"state": "replaced", "undo_path": udir, "replaced_at": now()})

    def _refresh(self, dirs: list[str]) -> None:
        if self.conf.import_root or not self.jellyboost:
            return
        try:
            self.jellyboost.refresh(sorted({self.conf.jellyfin_path(d) for d in dirs}))
        except Exception as e:  # noqa: BLE001 - Jellyfin picks the files up on its own scan anyway
            log.warning("scan request failed: %s", e)

    # ---- undo
    def restore(self, file_id: int) -> dict:
        f = self.store.get("files", file_id)
        if not f or f["state"] != "replaced" or not f.get("undo_path") or not os.path.isdir(f["undo_path"]):
            raise RestoreError("nothing to restore: the file is not in undo any more")
        with self._lock:
            names = os.listdir(f["undo_path"])
            if os.path.basename(f["path"]) not in names:
                raise RestoreError("the replaced video is not in undo")
            current = self.store.current_file(f["title_id"], f["episode_id"])
            if current:
                self._to_undo(current)
            folder = os.path.dirname(f["path"])
            os.makedirs(folder, exist_ok=True)
            for n in names:
                shutil.move(os.path.join(f["undo_path"], n), os.path.join(folder, n))
            shutil.rmtree(f["undo_path"], ignore_errors=True)
            self.store.update("files", file_id, {"state": "current", "undo_path": None, "replaced_at": None})
            self.store.event("restored", f["title_id"], f["episode_id"], f.get("download_id"), fileId=file_id, path=f["path"])
            self._refresh([folder])
            return self.store.get("files", file_id)

    def purge_undo(self) -> int:
        """Delete undo files older than conf.undo_days; returns how many files were purged."""
        if self.conf.dry_run:
            return 0
        cutoff = self._clock() - timedelta(days=self.conf.undo_days)
        n = 0
        for f in self.store.q("SELECT * FROM files WHERE state='replaced' AND undo_path IS NOT NULL"):
            at = datetime.fromisoformat(f["replaced_at"]) if f.get("replaced_at") else None
            if at and at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            if at is None or at > cutoff:
                continue
            shutil.rmtree(f["undo_path"], ignore_errors=True)
            self.store.update("files", f["id"], {"state": "deleted", "undo_path": None})
            n += 1
        return n


def _rm(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass
