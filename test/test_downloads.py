import base64
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service"))

from jellyboost_grab import tiers  # noqa: E402
from jellyboost_grab.deluge import ClientError  # noqa: E402
from jellyboost_grab import choose, downloads  # noqa: E402
from jellyboost_grab.config import Conf  # noqa: E402
from jellyboost_grab.release import parse  # noqa: E402
from jellyboost_grab.store import Store  # noqa: E402

GB = 1024 ** 3


def bencode(v) -> bytes:
    if isinstance(v, int):
        return b"i%de" % v
    if isinstance(v, str):
        v = v.encode()
    if isinstance(v, bytes):
        return b"%d:%s" % (len(v), v)
    if isinstance(v, list):
        return b"l" + b"".join(bencode(x) for x in v) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(v[k]) for k in sorted(v)) + b"e"


def touch(root: str, *paths: str) -> None:
    for p in paths:
        os.makedirs(os.path.dirname(os.path.join(root, p)), exist_ok=True)
        open(os.path.join(root, p), "w").close()


def torrent(name: str, files: list[tuple[str, int]]) -> bytes:
    return bencode({"info": {"name": name, "piece length": 16384,
                             "files": [{"length": n, "path": p.split("/")} for p, n in files]}})


class FakeDeluge:
    def __init__(self):
        self.calls, self.removed, self.status, self.live = [], [], {}, {}
        self.tid, self.is_connected, self.labels = "abc123", True, []

    def call(self, method, *params):
        self.calls.append((method, params))
        if method in ("core.add_torrent_file", "core.add_torrent_magnet"):
            return self.tid
        if method == "web.get_torrent_status":
            st = self.status[params[0]]
            return st(self) if callable(st) else st
        return None

    def of(self, method):
        return [p for m, p in self.calls if m == method]

    def torrents(self):
        if not self.is_connected:
            raise ClientError("down")
        return self.live

    def connected(self):
        return self.is_connected

    def ensure_label(self, label):
        self.labels.append(label)

    def remove(self, tid, with_data):
        self.removed.append((tid, with_data))

    free = 10 ** 13

    def free_space(self, path):
        return self.free


def cand(title, raw=None, **kw):
    raw = {"title": title, "indexer": "idx", "size": 2 * GB, "infoHash": "abc123", **(raw or {})}
    return choose.Candidate(raw, parse(title), **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conf = Conf(db=":memory:", downloads_deluge="/dl", downloads_local=self.tmp.name, grace=10, stall_min=100,
                         slow_window=100, slow_rate=1000, tick=1)
        self.store = Store(":memory:")
        self.addCleanup(self.store.c.close)
        self.deluge = FakeDeluge()
        self.now = 1000.0
        self.torrent = None
        self.dl = downloads.Downloads(self.conf, self.store, self.deluge, fetch=lambda raw: self.torrent,
                                      clock=lambda: self.now, sleep=self._sleep)
        self.movie = self.store.get("titles", self.store.upsert_title(
            {"kind": "movie", "tmdb_id": 1, "name": "Movie", "year": 2020, "original_language": "swedish"}))
        self.series = self.store.get("titles", self.store.upsert_title(
            {"kind": "series", "tmdb_id": 2, "name": "Show", "original_language": "english"}))
        self.eps = {n: self.store.upsert_episode(self.series["id"], 1, n, {"wanted": 1}) for n in (1, 2, 3)}

    def _sleep(self, s):
        self.now += s

    def start_movie(self):
        self.torrent = torrent("Movie.2020.1080p.WEB-GRP", [("Movie.2020.1080p.WEB-GRP.mkv", 900), ("Movie.nfo", 10),
                                                            ("Sample/sample.mkv", 50), ("Subs/English.srt", 5)])
        return self.dl.start(self.movie, [], cand("Movie.2020.1080p.WEB-GRP"), "missing", 7)


class Start(Base):
    def test_movie_selects_main_video_and_subs(self):
        did = self.start_movie()
        (_, (name, b64, opts)), = [(0, p) for p in self.deluge.of("core.add_torrent_file")]
        self.assertEqual(opts["file_priorities"], [1, 0, 0, 1])
        self.assertEqual(opts["download_location"], "/dl")
        self.assertEqual(self.deluge.labels, ["jellyboost-grab"])
        row = self.store.get("downloads", did)
        self.assertEqual((row["state"], row["info_hash"], row["grp"], row["size"], row["search_id"]),
                         ("downloading", "abc123", "GRP", 905, 7))
        self.assertEqual(self.store.reliability("group")["group:grp"]["grabbed"], 1)
        self.assertEqual(self.store.reliability("indexer")["indexer:idx"]["grabbed"], 1)
        self.assertEqual(self.store.events()[-1]["kind"], "grabbed")

    def test_pack_selects_wanted_episodes(self):
        self.torrent = torrent("Show.S01.1080p.WEB-GRP", [
            (f"Show.S01E0{n}.1080p.WEB-GRP.mkv", 100 * n) for n in (1, 2, 3)] + [
            ("Subs/Show.S01E02.1080p.WEB-GRP/2_French.srt", 3), ("Subs/Show.S01E03.1080p.WEB-GRP/2_French.srt", 3)])
        self.dl.start(self.series, [self.eps[2]], cand("Show.S01.1080p.WEB-GRP"), "missing")
        opts = self.deluge.of("core.add_torrent_file")[0][2]
        self.assertEqual(opts["file_priorities"], [0, 1, 0, 1, 0])

    def test_pack_without_wanted_episode(self):
        self.torrent = torrent("Show.S01.1080p.WEB-GRP", [("Show.S01E01.1080p.WEB-GRP.mkv", 100)])
        with self.assertRaises(downloads.DownloadError):
            self.dl.start(self.series, [self.eps[3]], cand("Show.S01.1080p.WEB-GRP"), "missing")
        self.assertEqual(self.deluge.of("core.add_torrent_file"), [])

    def test_a_torrent_already_in_deluge_is_taken_over(self):
        # left in Deluge by Sonarr: Deluge refuses to add it again
        hash_ = "01F80F3E004459E01DD6F9E70452955D554A52FF"
        add = self.deluge.call

        def call(method, *params):
            if method == "core.add_torrent_file":
                self.deluge.calls.append((method, params))
                raise ClientError(f"Failure: AddTorrentError: Torrent already in session ({hash_.lower()}). (code 4)")
            return add(method, *params)
        self.deluge.call = call
        self.deluge.status[hash_.lower()] = {"files": [{"path": "a.mkv", "size": 900}, {"path": "b.nfo", "size": 10},
                                                       {"path": "s.mkv", "size": 50}, {"path": "e.srt", "size": 5}]}
        did = self.start_movie()
        self.assertEqual(self.store.get("downloads", did)["info_hash"], hash_.lower())
        self.assertEqual(self.deluge.of("core.set_torrent_options")[0][1], {"file_priorities": [1, 0, 0, 1]})
        self.assertEqual(self.deluge.of("core.resume_torrents"), [([hash_.lower()],)])
        with self.assertRaisesRegex(downloads.DownloadError, "already downloading"):
            self.start_movie()

    def test_other_deluge_errors_still_fail(self):
        def call(method, *params):
            raise ClientError("disk full")
        self.deluge.call = call
        with self.assertRaisesRegex(downloads.DownloadError, "disk full"):
            self.start_movie()

    def test_dry_run(self):
        self.conf.dry_run = True
        with self.assertRaises(downloads.DryRun):
            self.start_movie()
        self.assertEqual(self.deluge.calls, [])
        self.assertEqual(self.store.q("SELECT * FROM downloads"), [])

    def test_refused(self):
        self.deluge.tid = None
        with self.assertRaises(downloads.DownloadError):
            self.start_movie()

    def test_magnet_waits_for_metadata(self):
        self.torrent = "magnet:?xt=urn:btih:abc123"
        self.store.insert("searches", {"id": 7, "title_id": self.movie["id"], "at": "x",
                                       "decision": {"queue": [{"key": "def456", "episodeIds": []}]}})
        did = self.dl.start(self.movie, [], cand("Movie.2020.1080p.WEB-GRP"), "missing", 7)
        self.assertEqual(len(self.deluge.of("core.add_torrent_magnet")), 1)
        self.deluge.live = {"abc123": {"state": "Downloading Metadata", "progress": 0, "total_wanted": 0}}
        self.dl.poll()
        self.assertEqual(self.deluge.of("core.set_torrent_options"), [])
        self.deluge.live["abc123"]["state"] = "Downloading"
        self.deluge.status["abc123"] = {"files": [{"path": "M/a.nfo", "size": 5}, {"path": "M/Movie.2020.1080p.WEB-GRP.mkv", "size": 900}]}
        self.dl.poll()
        self.assertEqual(self.deluge.of("core.set_torrent_options"), [("abc123", {"file_priorities": [0, 1]})])
        self.assertEqual(self.store.get("downloads", did)["size"], 900)
        self.dl.poll()
        self.assertEqual(len(self.deluge.of("core.set_torrent_options")), 1)


class Poll(Base):
    def test_progress_then_completed(self):
        did = self.start_movie()
        self.deluge.live = {"abc123": {"state": "Downloading", "progress": 40.0, "download_payload_rate": 500,
                                       "eta": 60, "total_wanted": 905}}
        self.dl.poll()
        row = self.store.get("downloads", did)
        self.assertEqual((row["state"], row["progress"], row["rate"], row["eta"]), ("downloading", 0.4, 500, 60))
        self.deluge.live["abc123"].update(state="Seeding", progress=100.0, is_finished=True)
        self.deluge.status["abc123"] = {
            "save_path": "/dl", "file_progress": [1.0, 0, 0, 1.0],
            "files": [{"path": "Movie.2020.1080p.WEB-GRP/Movie.2020.1080p.WEB-GRP.mkv", "size": 900},
                      {"path": "Movie.2020.1080p.WEB-GRP/Movie.nfo", "size": 10},
                      {"path": "Movie.2020.1080p.WEB-GRP/Sample/sample.mkv", "size": 50},
                      {"path": "Movie.2020.1080p.WEB-GRP/Subs/English.srt", "size": 5}]}
        touch(self.tmp.name, "Movie.2020.1080p.WEB-GRP/Movie.2020.1080p.WEB-GRP.mkv", "Movie.2020.1080p.WEB-GRP/Subs/English.srt")
        self.dl.poll()
        row = self.store.get("downloads", did)
        self.assertEqual(row["state"], "completed")
        files = downloads.saved_files(self.store, did)
        self.assertEqual([(f["kind"], f["path"]) for f in files],
                         [("video", os.path.join(self.tmp.name, "Movie.2020.1080p.WEB-GRP/Movie.2020.1080p.WEB-GRP.mkv")),
                          ("sub", os.path.join(self.tmp.name, "Movie.2020.1080p.WEB-GRP/Subs/English.srt"))])

    def test_not_complete_while_file_unfinished(self):
        did = self.start_movie()
        self.deluge.live = {"abc123": {"state": "Seeding", "progress": 100.0, "is_finished": True}}
        self.deluge.status["abc123"] = {"save_path": "/dl", "file_progress": [0.5, 0, 0, 1.0],
                                        "files": [{"path": "a.mkv", "size": 9}, {"path": "b.nfo", "size": 1},
                                                  {"path": "c.mkv", "size": 1}, {"path": "English.srt", "size": 1}]}
        self.dl.poll()
        self.assertEqual(self.store.get("downloads", did)["state"], "downloading")

    def test_finished_but_missing_on_disk_is_rechecked_then_fails(self):
        did = self.start_movie()
        self.deluge.live = {"abc123": {"state": "Seeding", "progress": 100.0, "is_finished": True}}
        self.deluge.status["abc123"] = {"save_path": "/dl", "state": "Seeding", "file_progress": [1.0, 0, 0, 1.0],
                                        "files": [{"path": "a.mkv", "size": 9}, {"path": "b.nfo", "size": 1},
                                                  {"path": "c.mkv", "size": 1}, {"path": "English.srt", "size": 1}]}
        for _ in range(downloads.MAX_RECHECKS):
            self.dl.poll()
            self.assertEqual(self.store.get("downloads", did)["state"], "downloading")
        self.assertEqual(self.deluge.of("core.force_recheck"), [(["abc123"],)] * downloads.MAX_RECHECKS)
        self.dl.poll()
        row = self.store.get("downloads", did)
        self.assertEqual(row["state"], "failed")
        self.assertIn("a.mkv is missing (Deluge: Seeding, save path /dl)", row["error"])

    def test_missing_file_that_reappears_completes(self):
        did = self.start_movie()
        self.deluge.live = {"abc123": {"state": "Seeding", "progress": 100.0, "is_finished": True}}
        self.deluge.status["abc123"] = {"save_path": "/dl", "file_progress": [1.0, 0, 0, 1.0],
                                        "files": [{"path": "a.mkv", "size": 9}, {"path": "b.nfo", "size": 1},
                                                  {"path": "c.mkv", "size": 1}, {"path": "English.srt", "size": 1}]}
        self.dl.poll()
        touch(self.tmp.name, "a.mkv", "English.srt")
        self.dl.poll()
        self.assertEqual(self.store.get("downloads", did)["state"], "completed")
        self.assertIsNone(self.store.kv_get(f"dl:{did}:rechecks"))

    def test_vanished_torrent_fails_after_two_polls(self):
        did = self.start_movie()
        self.dl.poll()
        self.assertEqual(self.store.get("downloads", did)["state"], "downloading")
        self.dl.poll()
        row = self.store.get("downloads", did)
        self.assertEqual(row["state"], "failed")
        self.assertEqual(self.store.reliability("group")["group:grp"]["failed"], 1)

    def test_deluge_down_changes_nothing(self):
        did = self.start_movie()
        self.deluge.is_connected = False
        self.assertEqual(self.dl.poll(), {"connected": False})
        self.dl.poll()
        self.assertEqual(self.store.get("downloads", did)["state"], "downloading")

    def test_sweep_removes_data_of_finished_imports(self):
        did = self.start_movie()
        self.store.update("downloads", did, {"state": "imported"})
        self.dl.poll()
        self.dl.poll()
        self.assertEqual(self.deluge.removed, [("abc123", True)])


    def test_a_torrent_another_download_uses_is_not_removed(self):
        # a season pack taken over for a second episode: the first is imported while the second still downloads
        did = self.start_movie()
        self.store.update("downloads", did, {"state": "imported"})
        row = {k: v for k, v in self.store.get("downloads", did).items() if k != "id"}
        other = self.store.insert("downloads", {**row, "state": "downloading"})
        self.dl._sweep()
        self.assertEqual(self.deluge.removed, [])
        self.store.update("downloads", other, {"state": "imported"})
        self.dl._sweep()
        self.assertIn(("abc123", True), self.deluge.removed)


    def test_a_private_download_seeds_until_deluge_queues_it(self):
        self.conf.private_indexers = "PrivateTracker"
        did = self.start_movie()
        self.store.update("downloads", did, {"state": "imported", "indexer": "PrivateTracker"})
        self.deluge.live = {"abc123": {"state": "Seeding", "ratio": 0.4, "seeding_time": 3600, "label": "jellyboost-grab",
                                       "time_added": self.now - 9999}}
        self.dl.poll()
        self.assertEqual(self.deluge.removed, [])  # still seeding, and not taken for an orphan
        self.deluge.live["abc123"]["state"] = "Queued"
        self.dl.poll()
        self.assertEqual(self.deluge.removed, [])  # queued before its minimum: kept, Deluge may seed it again
        self.deluge.live["abc123"]["ratio"] = 1.2
        self.deluge.live["abc123"]["state"] = "Seeding"
        self.dl.poll()
        self.assertEqual(self.deluge.removed, [])  # past its minimum, still seeding: kept
        self.deluge.live["abc123"]["state"] = "Queued"
        self.dl.poll()
        self.assertEqual(self.deluge.removed, [("abc123", True)])

    def test_low_disk_removes_the_oldest_seeds_past_their_minimum(self):
        self.conf.private_indexers = "PrivateTracker"
        rows = []
        for h, age, ratio in (("old", 9000, 2.0), ("new", 5000, 2.0), ("young", 8000, 0.1)):
            rows.append(self.store.insert("downloads", {"title_id": self.movie["id"], "episode_ids": [], "purpose": "missing", "release": {},
                                                        "state": "imported", "indexer": "PrivateTracker", "info_hash": h,
                                                        "added_at": "2026-11-05T12:00:00+00:00"}))
            self.deluge.live[h] = {"state": "Seeding", "ratio": ratio, "seeding_time": 3600, "label": "jellyboost-grab",
                                   "time_added": self.now - age, "total_wanted": 30 * GB}
        self.conf.seed_min_free_gb = 50
        self.deluge.free = 40 * GB  # 10 GB short: one 30 GB seed is enough
        self.dl.poll()
        self.assertEqual(self.deluge.removed, [("old", True)])

    def test_stop_seeding(self):
        did = self.start_movie()
        self.store.update("downloads", did, {"state": "imported", "indexer": "PrivateTracker"})
        self.dl.stop_seeding(did)
        self.assertEqual(self.deluge.removed, [("abc123", True)])
        self.assertEqual(self.store.kv_get(f"dl:{did}:cleaned"), "1")

    def test_a_torrent_of_ours_no_download_tracks_is_removed_after_an_hour(self):
        self.deluge.live = {"lost": {"label": "jellyboost-grab", "time_added": self.now - 4000, "state": "Downloading"},
                            "fresh": {"label": "jellyboost-grab", "time_added": self.now - 60, "state": "Downloading"},
                            "mine": {"label": "", "time_added": self.now - 9999, "state": "Downloading"}}
        self.dl.poll()
        self.assertEqual(self.deluge.removed, [("lost", True)])


class Remove(Base):
    def test_remove_and_blocklist(self):
        did = self.start_movie()
        self.dl.remove(did, True, "wrong language")
        row = self.store.get("downloads", did)
        self.assertEqual((row["state"], row["error"]), ("removed", "wrong language"))
        self.assertEqual(self.deluge.removed, [("abc123", True)])
        self.assertIn("abc123", self.store.blocked(self.movie["id"]))
        self.assertEqual(len(self.store.blocked(self.movie["id"])), 2)  # the info hash and the normalised title
        self.assertEqual(self.store.reliability("group")["group:grp"]["blocklisted"], 1)
        self.assertEqual(self.store.events()[-1]["kind"], "deleted")

    def test_remove_without_blocklist(self):
        did = self.start_movie()
        self.dl.remove(did, False, "user")
        self.assertEqual(self.store.blocked(self.movie["id"]), set())


class Watch(Base):
    def torrent_state(self, **kw):
        t = {"state": "Downloading", "total_done": 100, "total_wanted": 10_000_000, "time_added": 1000.0,
             "download_payload_rate": 0, "name": "x"}
        t.update(kw)
        return t

    def setup_download(self, alternative=True):
        if alternative:  # search 7 has another release to try: a stalled download goes
            self.store.insert("searches", {"id": 7, "title_id": self.movie["id"], "at": "x", "decision": {
                "queue": [{"key": "abc123", "episodeIds": []}, {"key": "def456", "episodeIds": []}], "tried": ["abc123"]}})
        did = self.start_movie()
        self.deluge.live = {"abc123": self.torrent_state(), "other": self.torrent_state(download_payload_rate=500_000)}
        return did

    def test_lone_release_is_held_then_freed_by_progress(self):
        # 90 Day Fiancé S06: the only release, its seeders away for an hour; removing it left nothing to download
        did = self.setup_download(alternative=False)
        for t in (1020, 1060, 1170, 1300):
            self.now = t
            self.assertEqual(self.dl.watch(), [])
        self.assertEqual(self.store.get("downloads", did)["state"], "downloading")
        self.assertEqual(self.deluge.removed, [])
        self.assertEqual(self.store.blocked(self.movie["id"]), set())
        self.assertEqual([d["id"] for d in self.dl.held()], [did])
        self.assertEqual([e["kind"] for e in self.store.events()].count("holding"), 1)  # once, not every tick
        for t, done in ((1400, 10 ** 6), (1500, 2 * 10 ** 6)):  # its seeders are back
            self.now = t
            self.deluge.live["abc123"].update(total_done=done, download_payload_rate=10_000)
            self.assertEqual(self.dl.watch(), [])
        self.assertEqual(self.dl.held(), [])

    def test_held_when_the_alternatives_are_used_up(self):
        did = self.setup_download()
        self.store.block(self.movie["id"], "def456", "other", "dead")
        self.deluge.live["abc123"].update(total_done=0, tracker_status="Announce OK")
        self.now = 1015
        self.assertEqual(self.dl.watch(), [])
        self.assertEqual([d["id"] for d in self.dl.held()], [did])

    def test_upgrade_is_not_held(self):
        did = self.setup_download(alternative=False)
        self.store.update("downloads", did, {"purpose": "upgrade"})
        self.deluge.live["abc123"].update(total_done=0, tracker_status="Announce OK")
        self.now = 1015
        self.assertTrue(self.dl.watch())
        self.assertEqual(self.store.get("downloads", did)["state"], "removed")

    def test_dead(self):
        did = self.setup_download()
        self.deluge.live["abc123"].update(total_done=0, tracker_status="Announce OK")
        self.now = 1005
        self.assertEqual(self.dl.watch(), [])
        self.now = 1015
        acts = self.dl.watch()
        self.assertTrue(acts[0]["reason"].startswith("dead"))
        self.assertEqual(self.store.get("downloads", did)["state"], "removed")
        self.assertEqual(self.deluge.removed, [("abc123", True)])
        self.assertIn("abc123", self.store.blocked(self.movie["id"]))
        self.assertEqual(self.store.reliability("group")["group:grp"]["stalled"], 1)
        self.assertEqual(self.store.events()[-1]["kind"], "stalled")

    def test_dead_not_judged_during_outage(self):
        self.setup_download()
        self.deluge.live["other"]["download_payload_rate"] = 0
        self.deluge.live["abc123"].update(total_done=0, tracker_status="Announcing")
        self.now = 1100
        self.assertEqual(self.dl.watch(), [])

    def test_stalled(self):
        did = self.setup_download()
        for t in (1020, 1060):
            self.now = t
            self.assertEqual(self.dl.watch(), [])
        self.now = 1170
        acts = self.dl.watch()
        self.assertTrue(acts[0]["reason"].startswith("stalled"))
        self.assertEqual(self.store.get("downloads", did)["state"], "removed")

    def test_progress_resets_stall(self):
        self.setup_download()
        for t, done in ((1020, 10 ** 6), (1060, 2 * 10 ** 6), (1170, 3 * 10 ** 6)):
            self.now = t
            self.deluge.live["abc123"]["total_done"] = done
            self.deluge.live["abc123"]["download_payload_rate"] = 5000
            self.assertEqual(self.dl.watch(), [])

    def test_too_slow(self):
        did = self.setup_download()
        for t, done in ((1020, 100), (1060, 200)):
            self.now = t
            self.deluge.live["abc123"]["total_done"] = done
            self.assertEqual(self.dl.watch(), [])
        self.now = 1130
        self.deluge.live["abc123"]["total_done"] = 300
        acts = self.dl.watch()
        self.assertTrue(acts[0]["reason"].startswith("too slow"), acts)
        self.assertEqual(self.store.get("downloads", did)["state"], "removed")

    def test_outage_pauses_clocks(self):
        did = self.setup_download()
        self.deluge.live["other"]["download_payload_rate"] = 0  # nothing moves anywhere
        for t in (1020, 1060, 1200, 1400):
            self.now = t
            self.assertEqual(self.dl.watch(), [])
        self.assertEqual(self.store.get("downloads", did)["state"], "downloading")

    def test_dead_downloads_alone_are_no_outage_while_trackers_answer(self):
        # 2026-11-06: every active download dead, nothing moving, but the trackers answer: the clocks run
        did = self.setup_download()
        self.deluge.live["other"].update(download_payload_rate=0, state="Seeding", tracker_status="Announce OK")
        for t in (1020, 1060):
            self.now = t
            self.assertEqual(self.dl.watch(), [])
        self.now = 1170
        acts = self.dl.watch()
        self.assertTrue(acts and acts[0]["reason"].startswith("stalled"), acts)
        self.assertEqual(self.store.get("downloads", did)["state"], "removed")

    def test_wireguard_down_pauses(self):
        did = self.setup_download()
        self.dl._wg_age = lambda now: 9999.0
        for t in (1020, 1060, 1200):
            self.now = t
            self.assertEqual(self.dl.watch(), [])
        self.assertEqual(self.store.get("downloads", did)["state"], "downloading")

    def test_deluge_disconnected_skips(self):
        did = self.setup_download()
        self.deluge.is_connected = False
        self.assertEqual(self.dl.watch(), [])
        self.assertEqual(self.store.get("downloads", did)["state"], "downloading")

    def test_replacement_cap(self):
        did = self.setup_download()
        self.conf.max_replacements = 1
        self.store.insert("downloads", {"title_id": self.movie["id"], "episode_ids": [], "purpose": "missing", "release": {},
                                        "state": "removed", "error": "stalled: no progress", "added_at": "x"})
        self.deluge.live["abc123"].update(total_done=0, tracker_status="Announce OK")
        self.now = 1015
        self.assertEqual(self.dl.watch(), [])
        self.assertEqual(self.store.get("downloads", did)["state"], "downloading")

    def test_dry_run_only_reports(self):
        did = self.setup_download()
        self.conf.dry_run = True
        self.deluge.live["abc123"].update(total_done=0, tracker_status="Announce OK")
        self.now = 1015
        acts = self.dl.watch()
        self.assertTrue(acts[0]["dryRun"])
        self.assertEqual(self.store.get("downloads", did)["state"], "downloading")

    def test_metadata_never_arrives(self):
        self.torrent = "magnet:?xt=urn:btih:abc123"
        self.store.insert("searches", {"id": 7, "title_id": self.movie["id"], "at": "x",
                                       "decision": {"queue": [{"key": "def456", "episodeIds": []}]}})
        did = self.dl.start(self.movie, [], cand("Movie.2020.1080p.WEB-GRP"), "missing", 7)
        self.deluge.live = {"abc123": self.torrent_state(state="Downloading Metadata", total_done=0),
                            "other": self.torrent_state(download_payload_rate=500)}
        self.now = 1050
        acts = self.dl.watch()
        self.assertTrue(acts[0]["reason"].startswith("no metadata"))
        self.assertEqual(self.store.get("downloads", did)["state"], "removed")


class Probe(Base):
    def setUp(self):
        super().setUp()
        self.torrent = torrent("Movie.2020.1080p.WEB-GRP", [("Movie.nfo", 10), ("Movie.2020.1080p.WEB-GRP.mkv", 900_000_000)])
        self.conf.probe_bytes, self.conf.probe_timeout = 1000, 30
        self.probed = []
        self.result = {"streams": tiers.Streams(audio=["swedish", "french"], subs=["french"]), "video": True, "duration": 5000}

        def ffprobe(path):
            self.probed.append(path)
            if isinstance(self.result, Exception):
                raise self.result
            return self.result
        self.dl._ffprobe = ffprobe
        self.progress = [0, 500, 1200]
        self.deluge.status["abc123"] = lambda d: self.status()

    def status(self):
        i = min(len(self.deluge.of("web.get_torrent_status")) - 1, len(self.progress) - 1)
        return {"state": "Downloading", "total_done": self.progress[i], "save_path": "/dl/probe",
                "file_progress": [0, 0.001], "files": [{"path": "M/Movie.nfo", "size": 10},
                                                       {"path": "M/Movie.2020.1080p.WEB-GRP.mkv", "size": 900_000_000}]}

    def test_probe_reads_partial_main_video(self):
        s = self.dl.probe_header(cand("Movie.2020.1080p.WEB-GRP"), self.movie)
        self.assertEqual((s.audio, s.subs), (["swedish", "french"], ["french"]))
        (_, (_, _, opts)), = [(0, p) for p in self.deluge.of("core.add_torrent_file")]
        self.assertEqual(opts["file_priorities"], [0, 1])
        self.assertEqual(opts["download_location"], "/dl/probe")
        self.assertTrue(opts["sequential_download"] and opts["prioritize_first_last_pieces"])
        self.assertEqual(self.probed, [os.path.join(self.tmp.name, "probe", "M/Movie.2020.1080p.WEB-GRP.mkv")])
        self.assertEqual(self.deluge.removed, [("abc123", True)])
        self.assertEqual(self.store.events()[-1]["kind"], "probed")

    def test_probe_is_cached(self):
        c = cand("Movie.2020.1080p.WEB-GRP")
        self.dl.probe_header(c, self.movie)
        again = self.dl.probe_header(c, self.movie)
        self.assertEqual(again.audio, ["swedish", "french"])
        self.assertEqual(len(self.deluge.of("core.add_torrent_file")), 1)
        self.assertEqual(self.store.torrent_get(c.key)["probe"]["audio"], ["swedish", "french"])

    def test_unreadable_returns_none_and_is_cached(self):
        self.result = RuntimeError("moov atom not found")
        c = cand("Movie.2020.1080p.WEB-GRP")
        self.assertIsNone(self.dl.probe_header(c, self.movie))
        self.assertEqual(self.deluge.removed, [("abc123", True)])
        self.assertIsNone(self.dl.probe_header(c, self.movie))
        self.assertEqual(len(self.deluge.of("core.add_torrent_file")), 1)

    def test_timeout_removes_and_does_not_cache(self):
        self.progress = [0]
        c = cand("Movie.2020.1080p.WEB-GRP")
        self.assertIsNone(self.dl.probe_header(c, self.movie))
        self.assertEqual(self.deluge.removed, [("abc123", True)])
        self.assertIsNone(self.store.torrent_get(c.key))
        self.assertEqual(self.probed, [])

    def test_a_probe_that_gets_nothing_gives_up_early(self):
        # no seeds: nothing arrives, and the probe stops after probe_stall, not probe_timeout
        self.conf.probe_timeout, self.conf.probe_stall = 300, 20
        self.progress = [0]
        c = cand("Movie.2020.1080p.WEB-GRP")
        self.assertIsNone(self.dl.probe_header(c, self.movie))
        self.assertLess(self.now - 1000, 30)
        self.assertEqual(self.deluge.removed, [("abc123", True)])
        self.assertIsNone(self.store.torrent_get(c.key))  # no verdict: tried again another day

    def test_waits_for_the_start_of_the_video(self):
        # 20 MB arrived, but not the file's first bytes: ffprobe would read zeros and call it unreadable
        path = os.path.join(self.tmp.name, "probe", "M", "Movie.2020.1080p.WEB-GRP.mkv")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"\0" * 128 * 1024)
        self.progress = [0, 500, 1200, 1300, 1400]
        polls = []

        def status():
            polls.append(1)
            if len(polls) == 4:  # the start arrives
                with open(path, "r+b") as f:
                    f.write(b"\x1aE\xdf\xa3")
            return self.status()
        self.deluge.status["abc123"] = lambda d: status()
        s = self.dl.probe_header(cand("Movie.2020.1080p.WEB-GRP"), self.movie)
        self.assertEqual(s.audio, ["swedish", "french"])
        self.assertGreaterEqual(len(polls), 4)

    def test_a_start_still_missing_is_no_verdict(self):
        path = os.path.join(self.tmp.name, "probe", "M", "Movie.2020.1080p.WEB-GRP.mkv")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"\0" * 128 * 1024)
        self.result = RuntimeError("0x00 at pos 0 (0x0) invalid as first byte of an EBML number")
        c = cand("Movie.2020.1080p.WEB-GRP")
        self.assertIsNone(self.dl.probe_header(c, self.movie))  # timed out waiting for the start
        self.assertIsNone(self.store.torrent_get(c.key))         # not cached as unreadable
        self.assertEqual(self.probed, [])

    def test_deluge_error_removes(self):
        def boom(d):
            raise ClientError("rpc")
        self.deluge.status["abc123"] = boom
        self.assertIsNone(self.dl.probe_header(cand("Movie.2020.1080p.WEB-GRP"), self.movie))
        self.assertEqual(self.deluge.removed, [("abc123", True)])

    def test_refused_torrent_is_not_removed(self):
        self.deluge.tid = None
        self.assertIsNone(self.dl.probe_header(cand("Movie.2020.1080p.WEB-GRP"), self.movie))
        self.assertEqual(self.deluge.removed, [])

    def already_in_session(self, file_progress):
        hash_ = "01f80f3e004459e01dd6f9e70452955d554a52ff"
        add = self.deluge.call

        def call(method, *params):
            if method == "core.add_torrent_file":
                self.deluge.calls.append((method, params))
                raise ClientError(f"Failure: AddTorrentError: Torrent already in session ({hash_}). (code 4)")
            return add(method, *params)
        self.deluge.call = call
        self.deluge.status[hash_] = self.status() | {"save_path": "/dl", "file_progress": file_progress}
        return hash_

    def test_a_complete_torrent_already_in_deluge_is_read_in_place(self):
        self.already_in_session([1.0, 1.0])
        s = self.dl.probe_header(cand("Movie.2020.1080p.WEB-GRP"), self.movie)
        self.assertEqual(s.audio, ["swedish", "french"])
        self.assertEqual(self.probed, [os.path.join(self.tmp.name, "M/Movie.2020.1080p.WEB-GRP.mkv")])
        self.assertEqual((self.deluge.removed, self.deluge.of("core.set_torrent_options")), ([], []))

    def test_a_partial_torrent_already_in_deluge_gives_no_verdict(self):
        c = cand("Movie.2020.1080p.WEB-GRP")
        self.already_in_session([0, 0.4])
        self.assertIsNone(self.dl.probe_header(c, self.movie))
        self.assertEqual((self.probed, self.deluge.removed), ([], []))
        self.assertIsNone(self.store.torrent_get(c.key))

    def test_magnet_sets_priorities_after_metadata(self):
        self.torrent = "magnet:?xt=urn:btih:abc123"
        states = iter([{"state": "Downloading Metadata", "files": []}])

        def st(d):
            try:
                return next(states)
            except StopIteration:
                return self.status() | {"total_done": 5000}
        self.deluge.status["abc123"] = st
        s = self.dl.probe_header(cand("Movie.2020.1080p.WEB-GRP"), self.movie)
        self.assertIsNotNone(s)
        self.assertEqual(self.deluge.of("core.set_torrent_options"), [("abc123", {"file_priorities": [0, 1]})])
        self.assertEqual(self.deluge.removed, [("abc123", True)])

    def test_no_audio_is_unreadable(self):
        self.result = {"streams": tiers.Streams(), "video": True, "duration": 1}
        self.assertIsNone(self.dl.probe_header(cand("Movie.2020.1080p.WEB-GRP"), self.movie))


class DefaultFetch(unittest.TestCase):
    MAGNET = "magnet:?xt=urn:btih:15ca8378a6d1f7dfac8e9326757d985a306b473e&tr=udp://t"

    def setUp(self):
        self.fetched = []
        self.answers = {}
        real = downloads.fetch_release

        def fetch(url):
            self.fetched.append(url)
            got = self.answers.get(url)
            if isinstance(got, Exception):
                raise got
            return got
        downloads.fetch_release = fetch
        self.addCleanup(setattr, downloads, "fetch_release", real)

    def test_prowlarr_magnet_proxy_is_followed(self):
        # publictracker2 or PublicTracker through Prowlarr: no downloadUrl, magnetUrl redirects to the magnet
        self.answers["http://prowlarr/5/download"] = self.MAGNET
        got = downloads.default_fetch({"magnetUrl": "http://prowlarr/5/download", "guid": "magnet:?xt=urn:btih:x"})
        self.assertEqual(got, self.MAGNET)

    def test_torrent_file_first(self):
        self.answers["http://prowlarr/14/download"] = b"d8:announce"
        self.assertEqual(downloads.default_fetch({"downloadUrl": "http://prowlarr/14/download"}), b"d8:announce")

    def test_guid_magnet_when_the_proxy_fails(self):
        self.answers["http://prowlarr/5/download"] = ClientError("download 500")
        got = downloads.default_fetch({"magnetUrl": "http://prowlarr/5/download", "guid": self.MAGNET})
        self.assertEqual(got, self.MAGNET)

    def test_info_hash_last(self):
        got = downloads.default_fetch({"infoHash": "686F82532004B3173C04918AC82362E60C636675"})
        self.assertEqual(got, "magnet:?xt=urn:btih:686f82532004b3173c04918ac82362e60c636675")

    def test_nothing_usable(self):
        self.answers["http://x/dl"] = ClientError("download 404")
        with self.assertRaisesRegex(downloads.DownloadError, "download 404"):
            downloads.default_fetch({"downloadUrl": "http://x/dl"})
        with self.assertRaisesRegex(downloads.DownloadError, "no download link"):
            downloads.default_fetch({"title": "x"})


class Disabled(unittest.TestCase):
    def test_nothing_calls_deluge_when_disabled(self):
        class Boom:
            def __getattr__(self, name):
                raise AssertionError("Deluge called: " + name)
        dl = downloads.Downloads(Conf(), Store(":memory:"), Boom())
        dl.enabled = False
        self.assertEqual(dl.poll(), {"connected": False, "disabled": True})
        self.assertEqual(dl.watch(), [])


if __name__ == "__main__":
    unittest.main()


class DelugeRemove(unittest.TestCase):
    def test_a_torrent_deluge_no_longer_has_counts_as_removed(self):
        from jellyboost_grab.deluge import Deluge

        d = Deluge("http://deluge.test", "pw")
        for message in ("Failure: InvalidTorrentError: torrent_id abc not in session.", "torrent not found"):
            d.call = lambda *a, m=message: (_ for _ in ()).throw(ClientError(m))
            d.remove("abc", True)  # no error
        d.call = lambda *a: (_ for _ in ()).throw(ClientError("connection refused"))
        with self.assertRaises(ClientError):
            d.remove("abc", True)
