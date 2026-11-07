"""Dubs and subtitles carried out (DESIGN.md, "Combining releases"): a donor download (purpose 'donor', started from a
search's dub plan) has its audio track lined up with the file in the library by the align worker, merged into a copy of
it, and the merged file replaces the library file when it measures better and loses nothing. A subtitle donor (track
'subs') has its subtitle in the missing language lined up (subs-align: against the file's own subtitle, else its
speech) and saved next to the file, when every check holds.

A donor moves through the download states: completed -> importing (the align jobs run; kv `dubjob:<id>`) -> imported
(merged in) or rejected (blocklisted; the plan's next donor starts). One step per scheduler tick, never blocking."""
from __future__ import annotations

import json
import logging
import os
import shutil
import time

from . import meta, tiers
from . import downloads as dl
from .importer import judge, streams_of
from .store import MOVIE, now

log = logging.getLogger("jellyboost-grab.dubbing")


def lang3(lang: str) -> str:
    """The language as arr-align takes it: grab's name ('french', 'norwegian'), which align maps to the 3-letter
    code its streams carry ('fre', 'nor'), whatever variant the file uses (fra, nob…)."""
    return tiers.lang_key(lang).split(" (")[0]


class Dubber:
    def __init__(self, conf, store, jobs, importer, library, searcher, on_done=None, clock=time.time):
        self.conf, self.store, self.jobs = conf, store, jobs
        self.importer, self.library, self.searcher = importer, library, searcher
        self.on_done = on_done or (lambda title_id, episode_ids: None)  # the upgrade asked for is over
        self._clock = clock

    def step(self) -> None:
        for d in self.store.q("SELECT * FROM downloads WHERE purpose='donor' AND state IN ('completed','importing')"
                              " ORDER BY id"):
            try:
                self._step(d)
            except Exception as e:  # noqa: BLE001 - one donor's failure is its own
                log.exception("dub of download %s failed", d["id"])
                self._fail(d, f"{type(e).__name__}: {e}")

    # ---- the steps
    def _info(self, d: dict) -> dict:
        raw = self.store.kv_get(f"dub:{d['id']}")
        return json.loads(raw) if raw else {}

    def _job(self, d: dict) -> dict:
        raw = self.store.kv_get(f"dubjob:{d['id']}")
        return json.loads(raw) if raw else {}

    def _set_job(self, d: dict, job: dict) -> None:
        self.store.kv_put(f"dubjob:{d['id']}", json.dumps(job))

    def _work(self, d: dict) -> str:
        return os.path.join(self.conf.combine_dir, str(d["id"]))

    def _step(self, d: dict) -> None:
        if self.conf.dry_run:
            return
        info = self._info(d)
        current = self.store.get("files", info["fileId"]) if info.get("fileId") else None
        if not current or current["state"] != "current":
            return self._fail(d, "the file in the library changed meanwhile")
        if d["state"] == "completed":
            return self._check(d, info, current)
        job = self._job(d)
        answer = self.jobs.result(job.get("id", ""))
        if answer is None:
            if self._clock() - float(job.get("at") or 0) > self.conf.align_hours * 3600:
                self.jobs.cancel(job.get("id", ""))
                self._fail(d, f"the align worker did not answer in {self.conf.align_hours:g} h")
            return
        res = answer.get("result") or {}
        if answer.get("exit") != 0 or not res.get("ok"):
            return self._fail(d, f"{job.get('step')}: " + str(res.get("reason") or res.get("error") or "rejected"))
        if job["step"] == "check":
            return self._merge(d, info, current, res)
        if job["step"] == "subs":
            return self._sub_in(d, info, current, job, res)
        self._swap(d, info, current, job["out"])

    def _languages(self, info: dict, current: dict, title: dict) -> tuple[str, str]:
        audio = (current.get("streams") or {}).get("audio") or []
        orig = tiers.lang_key(title.get("original_language"))
        ref = orig if orig in audio else next((a for a in audio if a != "und"), audio[0] if audio else "")
        return lang3(ref), lang3(info["language"])

    def _check(self, d: dict, info: dict, current: dict) -> None:
        if info.get("track") == "subs":
            return self._sub_check(d, info, current)
        title = self.store.get("titles", d["title_id"])
        videos = [f for f in dl.saved_files(self.store, d["id"]) if f["kind"] == "video"]
        if not videos or not os.path.exists(videos[0]["path"]):
            return self._fail(d, "the donor's video file is missing")
        ref, dub = self._languages(info, current, title)
        jid = f"dl{d['id']}-check"
        self.jobs.submit(jid, ["dub-check", "--kept", current["path"], "--dub", videos[0]["path"],
                               "--ref-lang", ref, "--dub-lang", dub])
        self.store.update("downloads", d["id"], {"state": "importing", "updated_at": now()})
        self._set_job(d, {"id": jid, "step": "check", "at": self._clock(), "dub": videos[0]["path"]})
        log.info("dub check of %s: %s audio from %s", current["path"], info["language"], videos[0]["path"])

    def _merge(self, d: dict, info: dict, current: dict, check: dict) -> None:
        title = self.store.get("titles", d["title_id"])
        ref, dub = self._languages(info, current, title)
        work = self._work(d)
        os.makedirs(work, exist_ok=True)
        out = os.path.join(work, os.path.splitext(os.path.basename(current["path"]))[0] + ".mkv")
        args = ["dub-merge", "--kept", current["path"], "--dub", self._job(d)["dub"], "--out", out, "--ref-lang", ref,
                "--dub-lang", dub, "--offset", str(check["offset"]), "--ratio", str(check.get("ratio") or 1.0),
                "--track-name", f"{info['language'].capitalize()} (Jellyboost)"]
        if check.get("stretch"):
            args += ["--stretch", check["stretch"], "--sample-rate", str(check.get("sampleRate") or 48000)]
        jid = f"dl{d['id']}-merge"
        self.jobs.submit(jid, args)
        self._set_job(d, {"id": jid, "step": "merge", "at": self._clock(), "out": out, "dub": self._job(d)["dub"],
                          "check": {k: check.get(k) for k in ("decision", "offset", "ratio", "stretch")}})
        log.info("dub merge of %s: offset %.3f s, %s", current["path"], check["offset"], check.get("decision"))

    def _swap(self, d: dict, info: dict, current: dict, merged: str) -> None:
        title = self.store.get("titles", d["title_id"])
        ep_id = current.get("episode_id")
        m = self.library.measure_file(merged, title, ep_id)
        streams = streams_of(m)
        for s in (current.get("streams") or {}).get("subs") or []:  # its subtitle files stay next to it
            if s not in streams.subs:
                streams.subs.append(s)
        tier = tiers.measure(streams, title.get("original_language")).tier
        reason = judge(current, streams, tier, title.get("original_language"))
        if reason:
            return self._fail(d, "merged file: " + reason)
        ep = self.store.get("episodes", ep_id) if ep_id else None
        fid = self.importer.swap_in(d, title, ep, current, merged, streams, tier, m)
        self.store.update("downloads", d["id"], {"state": "imported", "finished_at": now(), "updated_at": now()})
        self.store.event("combined", title["id"], ep_id, d["id"], fileId=fid, track="audio", language=info["language"], tier=tier,
                         label=tiers.label(tier), replaced=current["id"], check=self._job(d).get("check"))
        log.info("%s: %s audio added, %s", current["path"], info["language"], tiers.label(tier))
        self._cleanup(d)
        self.on_done(d["title_id"], d.get("episode_ids") or [])

    # ---- subtitles
    def _sub_source(self, d: dict, lang: str) -> str | None:
        """Where the donor's subtitle in `lang` is: a text subtitle file of the torrent, else its video (align takes
        the stream in that language)."""
        files = [f for f in dl.saved_files(self.store, d["id"]) if os.path.exists(f["path"])]
        for f in files:
            if (f["kind"] == "sub" and os.path.splitext(f["path"])[1].lower() in (".srt", ".ass", ".ssa", ".vtt")
                    and lang in meta.sidecar_subs([{"path": f["path"], "size": f.get("size", 0)}])):
                return f["path"]
        return next((f["path"] for f in files if f["kind"] == "video"), None)

    def _sub_check(self, d: dict, info: dict, current: dict) -> None:
        src = self._sub_source(d, info["language"])
        if not src:
            return self._fail(d, "the donor's files are missing")
        work = self._work(d)
        os.makedirs(work, exist_ok=True)
        out = os.path.join(work, "aligned.srt")
        jid = f"dl{d['id']}-subs"
        self.jobs.submit(jid, ["subs-align", "--video", current["path"], "--sub", src, "--out", out,
                               "--lang", lang3(info["language"])])
        self.store.update("downloads", d["id"], {"state": "importing", "updated_at": now()})
        self._set_job(d, {"id": jid, "step": "subs", "at": self._clock(), "src": src, "out": out})
        log.info("subtitle check of %s: %s subtitles from %s", current["path"], info["language"], src)

    def _sub_in(self, d: dict, info: dict, current: dict, job: dict, res: dict) -> None:
        title = self.store.get("titles", d["title_id"])
        if not os.path.exists(job["out"]):
            return self._fail(d, "subs: the align worker wrote no subtitle")
        path = self.importer.add_sidecar(current, job["out"], info["language"])
        orig = title.get("original_language")
        streams = streams_of(self.library.measure_file(current["path"], title, current.get("episode_id")))
        tier = tiers.measure(streams, orig).tier
        if info["language"] not in streams.subs or tier >= (current.get("tier") or tiers.FLOOR):
            os.remove(path)
            return self._fail(d, f"subs: the file measures {tiers.label(tier)} with them, no better")
        self.store.update("files", current["id"], {"streams": streams.to_dict(), "tier": tier,
                                                   "covers": tiers.covers(streams, orig), "measured_at": now()})
        self.store.update("downloads", d["id"], {"state": "imported", "finished_at": now(), "updated_at": now()})
        check = {"method": res.get("method"), "shift": res.get("shift"), "reference": res.get("reference")}
        self.store.event("combined", title["id"], current.get("episode_id"), d["id"], fileId=current["id"],
                         track="subs", language=info["language"], tier=tier, label=tiers.label(tier), path=path,
                         check=check)
        log.info("%s: %s subtitles added (%s), %s", current["path"], info["language"], check["method"], tiers.label(tier))
        self._cleanup(d)
        self.on_done(d["title_id"], d.get("episode_ids") or [])

    # ---- failure: the next donor
    def _fail(self, d: dict, reason: str) -> None:
        log.info("dub with download %s rejected: %s", d["id"], reason)
        self.store.update("downloads", d["id"], {"state": "rejected", "error": reason, "finished_at": now(),
                                                 "updated_at": now()})
        rel = d.get("release") or {}
        for key in dl.block_keys(d):
            self.store.block(d["title_id"], key, rel.get("title"), "dub: " + reason)
        self.store.event("combine-failed", d["title_id"], None, d["id"], reason=reason)
        job = self._job(d)
        if job.get("id"):
            self.jobs.cancel(job["id"])
        self._cleanup(d)
        nxt = self.searcher.grab_donor(d["search_id"], d.get("episode_ids") or []) if d.get("search_id") else None
        if nxt is None:
            self.on_done(d["title_id"], d.get("episode_ids") or [])

    def _cleanup(self, d: dict) -> None:
        shutil.rmtree(self._work(d), ignore_errors=True)
        self.store.x("DELETE FROM kv WHERE key=?", (f"dubjob:{d['id']}",))


def item_keys(store, title_id: int, episode_ids: list[int]) -> list[tuple[int, int, int]]:
    """(title, season, episode) of the schedule rows a donor works for."""
    if not episode_ids:
        return [(title_id, MOVIE, MOVIE)]
    rows = store.q(f"SELECT season, episode FROM episodes WHERE id IN ({','.join('?' * len(episode_ids))})",
                   tuple(episode_ids))
    return [(title_id, r["season"], r["episode"]) for r in rows]
