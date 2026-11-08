import os
import sys
import json
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service"))

from jellyboost_grab import config  # noqa: E402
from jellyboost_grab.scheduler import Scheduler  # noqa: E402
from jellyboost_grab.search import Searcher, parse_time  # noqa: E402
from jellyboost_grab.store import MOVIE, Store  # noqa: E402
from test_search import no_network  # noqa: E402

MB = 1024 ** 2
GB = 1024 ** 3
T0 = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)


from jellyboost_grab.downloads import DryRun  # noqa: E402


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


class FakeProwlarr:
    def __init__(self, results=()):
        self.results, self.calls = list(results), 0

    def search_target(self, target):
        self.calls += 1
        return list(self.results)


class FakeDownloads:
    def __init__(self, store):
        self.store, self.dry, self.polls, self.started = store, False, 0, []

    def start(self, title, episode_ids, candidate, purpose, search_id):
        if self.dry:
            raise DryRun()
        did = self.store.insert("downloads", {"title_id": title["id"], "episode_ids": episode_ids, "search_id": search_id,
                                              "purpose": purpose, "release": candidate.to_dict(), "state": "downloading",
                                              "added_at": "2026-11-05T12:00:00+00:00"})
        self.started.append((title["id"], list(episode_ids), candidate.raw["title"]))
        return did

    def watch(self):
        return []

    def held(self):
        return self.store.q("SELECT d.* FROM downloads d JOIN kv ON kv.key='dl:' || d.id || ':holding'"
                            " WHERE d.state='downloading' ORDER BY d.id")

    def hold(self, did):
        self.store.kv_put(f"dl:{did}:holding", '{"reason": "stalled: no progress for 60 min"}')

    def remove(self, download_id, blocklist, reason):
        self.store.update("downloads", download_id, {"state": "removed", "error": reason})

    def poll(self):
        self.polls += 1

    def probe_header(self, candidate, title):
        return None


class FakeImporter:
    def __init__(self, store):
        self.store, self.ran, self.fail, self.purged = store, [], False, 0

    def run(self, download_id):
        self.ran.append(download_id)
        if self.fail:
            raise RuntimeError("boom")
        self.store.update("downloads", download_id, {"state": "imported"})

    def purge_undo(self):
        self.purged += 1


class FakeLibrary:
    def __init__(self):
        self.syncs = 0

    def sync(self):
        self.syncs += 1


class FakeTmdb:
    def movie(self, tmdb_id):
        return {"tmdb_id": tmdb_id, "imdb_id": "tt1", "name": "Meet the Parents", "original_name": "Meet the Parents",
                "original_language": "english", "year": 2000, "names": ["Meet the Parents", "Mon beau-père et moi"],
                "status": "Released", "release_date": "2001-01-01"}

    def tv(self, tmdb_id):
        return {"tmdb_id": tmdb_id, "imdb_id": "tt2", "name": "Show", "original_name": "Show", "original_language": "english",
                "year": 2020, "names": ["Show"], "status": "Returning Series", "release_date": None,
                "seasons": [{"season": 1, "episodes": [{"episode": 1, "name": "A", "air_date": "2020-01-01"},
                                                       {"episode": 2, "name": "B", "air_date": "2020-01-08"}]},
                            {"season": 2, "episodes": [{"episode": 1, "name": "C", "air_date": "2021-01-01"}]}]}


def result(title, seeders=10, size=8 * GB, hash_=None):
    return {"title": title, "indexer": "PUB", "seeders": seeders, "size": size, "guid": title, "infoHash": hash_ or title[:40],
            "downloadUrl": "http://x/" + title}


class Base(unittest.TestCase):
    def build(self, results=(), **conf):
        self.clock = Clock()
        self.store = Store(":memory:")
        self.conf = config.Conf(**{"max_downloads": 3, "max_attempts": 4, **conf})
        self.prowlarr = FakeProwlarr(results)
        self.dl = FakeDownloads(self.store)
        self.searcher = Searcher(self.conf, self.store, self.prowlarr, None, self.dl, fetch_torrent=lambda r: None, clock=self.clock,
                                 fetch_page=no_network)
        self.importer, self.library = FakeImporter(self.store), FakeLibrary()
        self.sched = Scheduler(self.conf, self.store, self.searcher, self.dl, self.importer, self.library,
                               tmdb=FakeTmdb(), clock=self.clock)

    def movie(self, name="Movie", year=2000, wanted=1, release_date=None, tmdb_id=None):
        return self.store.upsert_title({"kind": "movie", "tmdb_id": tmdb_id or abs(hash(name)) % 10000, "name": name,
                                        "original_language": "english", "year": year, "names": [name], "wanted": wanted,
                                        "release_date": release_date, "source": "request"})

    def movie_result(self, name="Movie", year=2000, grp="GRP", **kw):
        return result(f"{name}.{year}.1080p.BluRay.x264-{grp}", **kw)

    def schedule(self, tid, season=MOVIE, episode=MOVIE):
        return self.store.one("SELECT * FROM schedule WHERE title_id=? AND season=? AND episode=?", (tid, season, episode))

    def add_file(self, tid, ep_id, tier, name="old"):
        return self.store.insert("files", {"title_id": tid, "episode_id": ep_id, "path": f"/lib/{name}{tid}{ep_id}.mkv",
                                           "scene_name": name, "streams": {"audio": ["english"], "subs": []}, "tier": tier,
                                           "state": "current", "origin": "library"})


class Tick(Base):
    def test_archived_movie_is_never_searched(self):
        # wanted (Radarr listed it: its file had moved to Jellyboost's archive), but it is had
        self.build([self.movie_result()])
        tid = self.movie()
        self.store.insert("files", {"title_id": tid, "episode_id": None, "path": "/archives/movies/Movie (2000)/m.mkv",
                                    "origin": "library", "state": "archived"})
        self.assertEqual(self.sched.tick()["searched"], 0)
        self.assertEqual((self.prowlarr.calls, self.dl.started), (0, []))

    def test_archived_since_the_last_sync_is_not_searched(self):
        self.build([self.movie_result()])
        tid = self.movie()
        self.add_file(tid, None, 3)  # below T1: an upgrade is due
        self.library.archived_now = lambda title_id, episode_ids=None: True  # but Jellyboost archived it last night
        self.assertEqual(self.sched.tick()["searched"], 0)
        self.assertEqual(self.prowlarr.calls, 0)

    def test_missing_movie_is_searched_and_started(self):
        self.build([self.movie_result()])
        tid = self.movie()
        done = self.sched.tick()
        self.assertEqual((done["searched"], done["started"]), (1, 1))
        self.assertEqual(self.dl.polls, 1)
        self.assertEqual(self.dl.started[0][:2], (tid, []))
        row = self.schedule(tid)
        self.assertEqual(row["last_outcome"], "downloading")
        # a download is running: the next tick leaves the item alone, even after next_at
        self.clock.t += timedelta(hours=3)
        self.sched.tick()
        self.assertEqual(self.prowlarr.calls, 1)

    def test_not_wanted_is_not_searched(self):
        self.build([self.movie_result()])
        self.movie(wanted=0)
        self.assertEqual(self.sched.tick()["searched"], 0)

    def test_unreleased_movie_waits_for_release_date(self):
        self.build([self.movie_result()])
        self.movie(release_date="2026-11-10")
        self.assertEqual(self.sched.tick()["searched"], 0)
        self.clock.t = datetime(2026, 11, 10, 1, tzinfo=timezone.utc)
        self.assertEqual(self.sched.tick()["searched"], 1)

    def test_an_episode_behind_its_season_release_is_searched_even_at_t1(self):
        self.build(auto_upgrade=True)
        tid = self.store.upsert_title({"kind": "series", "tmdb_id": 8, "name": "Show", "original_language": "english",
                                       "names": ["Show"], "wanted": 1, "source": "request"})
        e1, e2 = (self.store.upsert_episode(tid, 1, n, {"air_date": "2020-01-01", "wanted": 1}) for n in (1, 2))
        for eid, name in ((e1, "Show.S01E01.1080p.WEB-NEW"), (e2, "Show.S01E02.1080p.WEB-OLD")):
            self.store.insert("files", {"title_id": tid, "episode_id": eid, "path": f"/lib/{name}.mkv", "scene_name": name,
                                        "tier": 1, "state": "current", "origin": "library"})
        self.assertEqual([i.episode_id for i in self.sched._eligible()], [])
        self.store.kv_put(f"season:{tid}:1", "new")  # the season moved to NEW (importer.py)
        self.assertEqual([(i.episode_id, i.reason) for i in self.sched._eligible()], [(e2, "upgrade")])

    def test_episode_waits_six_hours_after_air_date(self):
        self.build([result("Show.S01E01.1080p.WEB.h264-GRP", hash_="s1")])
        tid = self.store.upsert_title({"kind": "series", "tmdb_id": 7, "name": "Show", "original_language": "english",
                                       "names": ["Show"], "wanted": 1, "source": "request"})
        self.store.upsert_episode(tid, 1, 1, {"air_date": "2026-11-05", "wanted": 1})  # midnight + 6 h = 06:00, clock 12:00
        self.store.upsert_episode(tid, 1, 2, {"air_date": "2026-11-06", "wanted": 1})
        self.assertEqual(self.sched.tick()["searched"], 1)
        self.assertIsNone(self.schedule(tid, 1, 2))

    def test_max_downloads(self):
        self.build([self.movie_result("A"), self.movie_result("B")], max_downloads=1)
        a, b = self.movie("A"), self.movie("B")
        done = self.sched.tick()
        self.assertEqual(done["started"], 1)
        self.assertEqual(len(self.dl.started), 1)
        self.assertEqual(self.sched.tick()["started"], 0)
        self.assertTrue(a and b)

    def test_backoff_ladder_and_nothing_better(self):
        self.build([])  # no results
        tid = self.movie()
        delays = []
        for _ in range(5):
            self.sched.tick()
            row = self.schedule(tid)
            delays.append(parse_time(row["next_at"]) - self.clock.t)
            self.assertEqual(row["last_outcome"], "no-results")
            self.clock.t = parse_time(row["next_at"])
        self.assertEqual(delays, [timedelta(hours=1), timedelta(hours=6), timedelta(days=1), timedelta(days=7), timedelta(days=7)])
        self.assertEqual(self.schedule(tid)["attempts"], 5)

    def test_not_due_before_next_at(self):
        self.build([])
        self.movie()
        self.sched.tick()
        self.clock.t += timedelta(minutes=59)
        self.assertEqual(self.sched.tick()["searched"], 0)
        self.clock.t += timedelta(minutes=2)
        self.assertEqual(self.sched.tick()["searched"], 1)

    def test_tier_1_is_not_due(self):
        self.build([self.movie_result()])
        tid = self.movie()
        self.add_file(tid, None, 1)
        self.assertEqual(self.sched.tick()["searched"], 0)

    def test_upgrade_started_when_expected_better(self):
        self.build([self.movie_result()], auto_upgrade=True)
        tid = self.movie()
        self.add_file(tid, None, 6)
        done = self.sched.tick()
        self.assertEqual(done["started"], 1)
        self.assertEqual(self.dl.started[0][1], [])
        self.assertEqual(self.store.one("SELECT purpose FROM downloads")["purpose"], "upgrade")

    def test_nothing_better_is_thirty_days(self):
        self.build([self.movie_result()], auto_upgrade=True)  # a plain BluRay title is expected at T3 or worse
        tid = self.movie()
        self.add_file(tid, None, 2)
        done = self.sched.tick()
        self.assertEqual((done["searched"], done["started"]), (1, 0))
        row = self.schedule(tid)
        self.assertEqual((row["last_outcome"], parse_time(row["next_at"]) - self.clock.t), ("nothing-better", timedelta(days=30)))

    def test_an_upgrade_waits_to_be_asked(self):
        self.build([self.movie_result()])
        tid = self.movie()
        self.add_file(tid, None, 6)
        self.assertEqual(self.sched.tick()["searched"], 0)
        self.assertEqual(self.sched.ask_upgrade(tid), 1)
        self.assertEqual(self.sched.tick()["started"], 1)
        self.assertEqual(self.store.one("SELECT purpose FROM downloads")["purpose"], "upgrade")

    def test_an_upgrade_asked_is_searched_once(self):
        self.build([self.movie_result()])  # expected at T3 or worse: nothing better than the T2 file
        tid = self.movie()
        self.add_file(tid, None, 2)
        self.sched.ask_upgrade(tid)
        self.assertEqual(self.sched.tick()["searched"], 1)
        self.assertIsNone(self.schedule(tid)["upgrade_at"])
        self.clock.t += timedelta(days=31)
        self.assertEqual(self.sched.tick()["searched"], 0)

    def test_a_720p_stand_in_is_searched_again_without_being_asked(self):
        self.build([self.movie_result()])
        tid = self.movie()
        self.add_file(tid, None, 1, name="Movie.2000.720p.WEB.x264-GRP")
        self.assertEqual(self.sched.tick()["searched"], 1)
        other = self.movie("Other", 2001)
        self.add_file(other, None, 1, name="Other.2001.1080p.WEB.x264-GRP")
        self.assertNotIn(other, [it.title_id for it in self.sched._eligible()])

    def test_nothing_to_upgrade_at_tier_1(self):
        self.build()
        tid = self.movie()
        self.add_file(tid, None, 1)
        self.assertEqual(self.sched.ask_upgrade(tid), 0)
        self.assertEqual(self.sched.cancel_upgrade(tid), 0)

    def test_an_asked_upgrade_can_be_cancelled(self):
        self.build([self.movie_result()])
        tid = self.movie()
        self.add_file(tid, None, 6)
        self.sched.ask_upgrade(tid)
        self.assertEqual(self.sched.cancel_upgrade(tid), 1)
        self.assertEqual(self.sched.tick()["searched"], 0)

    def test_cancelling_an_upgrade_stops_its_donors(self):
        self.build([self.movie_result()])
        tid = self.movie()
        self.add_file(tid, None, 6)
        self.sched.ask_upgrade(tid)
        did = self.store.insert("downloads", {"title_id": tid, "episode_ids": [], "purpose": "donor",
                                              "release": {"title": "Movie.2020.VOSTFR"}, "state": "downloading",
                                              "added_at": "x"})
        other = self.store.insert("downloads", {"title_id": tid, "episode_ids": [], "purpose": "upgrade",
                                                "release": {"title": "Movie.2020.MULTi"}, "state": "downloading",
                                                "added_at": "x"})
        self.sched.cancel_upgrade(tid)
        self.assertEqual(self.store.get("downloads", did)["state"], "removed")
        self.assertEqual(self.store.get("downloads", other)["state"], "downloading")

    def test_ask_upgrade_of_one_season(self):
        self.build()
        tid = self.store.upsert_title({"kind": "series", "tmdb_id": 9, "name": "Show", "original_language": "english",
                                       "names": ["Show"], "wanted": 1, "source": "request"})
        e1 = self.store.upsert_episode(tid, 1, 1, {"air_date": "2020-01-01", "wanted": 1})
        e2 = self.store.upsert_episode(tid, 2, 1, {"air_date": "2020-01-01", "wanted": 1})
        self.add_file(tid, e1, 4)
        self.add_file(tid, e2, 4)
        self.assertEqual(self.sched.ask_upgrade(tid, season=2), 1)
        self.assertEqual([i.episode_id for i in self.sched._eligible()], [e2])

    def test_stop_cancels_downloads_and_wants_nothing_more(self):
        self.build([result("Show.S01E01.1080p.WEB.h264-GRP", hash_="s1")])
        tid = self.store.upsert_title({"kind": "series", "tmdb_id": 10, "name": "Show", "original_language": "english",
                                       "names": ["Show"], "wanted": 1, "source": "request"})
        self.store.upsert_episode(tid, 1, 1, {"air_date": "2020-01-01", "wanted": 1})
        self.store.upsert_episode(tid, 1, 2, {"air_date": "2020-01-01", "wanted": 1})
        self.assertEqual(self.sched.tick()["started"], 1)
        did = self.store.one("SELECT id FROM downloads")["id"]
        self.assertEqual(self.sched.stop(tid), [did])
        self.assertEqual(self.store.get("downloads", did)["state"], "removed")
        self.assertEqual(self.store.get("titles", tid)["wanted"], 0)
        self.assertEqual(self.store.q("SELECT * FROM schedule"), [])
        self.clock.t += timedelta(days=1)
        self.assertEqual(self.sched.tick()["searched"], 0)

    def test_stop_one_season_keeps_the_others(self):
        self.build()
        tid = self.store.upsert_title({"kind": "series", "tmdb_id": 11, "name": "Show", "original_language": "english",
                                       "names": ["Show"], "wanted": 1, "source": "request"})
        self.store.upsert_episode(tid, 1, 1, {"air_date": "2020-01-01", "wanted": 1})
        e2 = self.store.upsert_episode(tid, 2, 1, {"air_date": "2020-01-01", "wanted": 1})
        self.sched.stop(tid, season=1, downloads=False)
        self.assertEqual([i.episode_id for i in self.sched._eligible()], [e2])
        self.assertEqual(self.store.get("titles", tid)["wanted"], 1)

    def test_an_asked_upgrade_with_nothing_better_starts_a_dub_donor(self):
        self.build([result("Movie.2000.MULTi.1080p.BluRay.x264-GRP")], combine_dubs=True)
        self.sched.dubber = type("D", (), {"step": lambda s: None})()
        tid = self.movie()
        self.store.insert("files", {"title_id": tid, "episode_id": None, "path": "/lib/m.mkv", "tier": 3, "state": "current",
                                    "scene_name": "Movie.2000.1080p.BluRay.x264-OLD", "origin": "library",
                                    "streams": {"audio": ["english"], "subs": ["english", "french"]}})
        self.sched.ask_upgrade(tid)
        self.assertEqual(self.sched.tick()["started"], 1)
        d = self.store.one("SELECT * FROM downloads")
        self.assertEqual((d["purpose"], d["episode_ids"]), ("donor", []))
        self.assertIsNotNone(self.schedule(tid)["upgrade_at"])  # the request goes on with the dub
        self.assertEqual(json.loads(self.store.kv_get(f"dub:{d['id']}"))["language"], "french")

    def test_a_rejected_upgrade_with_no_candidate_left_falls_back_to_the_dub(self):
        self.build([], combine_dubs=True)
        self.sched.dubber = type("D", (), {"step": lambda s: None})()
        tid = self.movie()
        fid = self.store.insert("files", {"title_id": tid, "episode_id": None, "path": "/lib/m.mkv", "tier": 3,
                                          "state": "current", "scene_name": "x", "origin": "library",
                                          "streams": {"audio": ["english"], "subs": ["english", "french"]}})
        self.sched.ask_upgrade(tid)
        raw = result("Movie.2000.MULTi.1080p.WEB-DON")
        donor = {"key": raw["infoHash"], "title": raw["title"], "language": "french", "reachesTier": 1, "raw": raw,
                 "files": None, "estimate": {"p": {}, "expectedTier": 3, "likelyTier": 3, "pAll": 0.1, "source": "title"}}
        sid = self.store.insert("searches", {"title_id": tid, "at": "2026-11-05T12:00:00+00:00", "outcome": "exhausted",
                                             "decision": {"queue": [], "tried": [], "purpose": "upgrade",
                                                          "dubPlan": {"currentFileId": fid, "donors": [donor], "tried": []}}})
        self.store.insert("downloads", {"title_id": tid, "episode_ids": [], "purpose": "upgrade", "search_id": sid,
                                        "release": {"title": "Pick"}, "state": "rejected", "error": "not better",
                                        "added_at": self.clock.t.isoformat()})
        self.assertEqual(self.sched.tick()["retried"], 1)
        d = self.store.one("SELECT * FROM downloads WHERE purpose='donor'")
        self.assertEqual(json.loads(self.store.kv_get(f"dub:{d['id']}"))["fileId"], fid)
        self.assertIsNotNone(self.schedule(tid)["upgrade_at"])

    def test_no_dub_unless_dubs_are_on(self):
        self.build([result("Movie.2000.MULTi.1080p.BluRay.x264-GRP")])
        self.sched.dubber = type("D", (), {"step": lambda s: None})()
        tid = self.movie()
        self.store.insert("files", {"title_id": tid, "episode_id": None, "path": "/lib/m.mkv", "tier": 3, "state": "current",
                                    "scene_name": "x", "origin": "library",
                                    "streams": {"audio": ["english"], "subs": ["english", "french"]}})
        self.sched.ask_upgrade(tid)
        self.assertEqual(self.sched.tick()["started"], 0)
        self.assertIsNone(self.schedule(tid)["upgrade_at"])

    def test_dry_run_backs_off(self):
        self.build([self.movie_result()])
        self.dl.dry = True
        tid = self.movie()
        done = self.sched.tick()
        self.assertEqual(done["started"], 0)
        row = self.schedule(tid)
        self.assertEqual((row["last_outcome"], row["attempts"], parse_time(row["next_at"]) - self.clock.t),
                         ("dry-run", 1, timedelta(hours=1)))
        self.assertEqual(self.store.one("SELECT outcome FROM searches")["outcome"], "dry-run")

    def test_tick_never_raises(self):
        self.build([self.movie_result("A"), self.movie_result("B")])
        a, b = self.movie("A"), self.movie("B")
        real = self.searcher.decide

        def decide(tid, *args, **kw):
            if tid == a:
                raise RuntimeError("bad item")
            return real(tid, *args, **kw)
        self.searcher.decide = decide
        self.dl.poll = lambda: (_ for _ in ()).throw(RuntimeError("deluge down"))
        done = self.sched.tick()
        self.assertEqual(done["started"], 1)
        self.assertEqual(self.schedule(a)["last_outcome"], "error")
        self.assertTrue(b)

    def test_housekeeping(self):
        self.build([])
        self.sched.tick()
        self.assertEqual((self.library.syncs, self.importer.purged), (0, 0))
        self.clock.t += timedelta(hours=6, minutes=1)
        self.sched.tick()
        self.assertEqual(self.library.syncs, 1)
        self.clock.t += timedelta(days=1)
        self.sched.tick()
        self.assertEqual(self.importer.purged, 1)


class Season(Base):
    def test_pack_download_covers_all_missing_episodes(self):
        self.build([result("Show.S01.1080p.WEB.h264-GRP", size=6 * GB, hash_="pack"),
                    result("Show.S01E01.1080p.WEB.h264-GRP", size=1 * GB, hash_="e1")])
        tid = self.store.upsert_title({"kind": "series", "tmdb_id": 7, "name": "Show", "original_language": "english",
                                       "names": ["Show"], "wanted": 1, "source": "request"})
        ids = [self.store.upsert_episode(tid, 1, e, {"air_date": "2020-01-01", "wanted": 1}) for e in (1, 2, 3)]
        done = self.sched.tick()
        self.assertEqual((done["searched"], done["started"]), (1, 1))
        self.assertEqual(self.dl.started[0][1], ids)
        self.assertEqual(self.prowlarr.calls, 1)
        for e in (1, 2, 3):
            self.assertEqual(self.schedule(tid, 1, e)["last_outcome"], "downloading")


class Retry(Base):
    def setUp(self):
        self.build([self.movie_result(grp=g, hash_=g * 8, seeders=20 - i) for i, g in enumerate(("AAA", "BBB", "CCC", "DDD", "EEE"))],
                   max_attempts=3)
        self.tid = self.movie()

    def kill(self, state="rejected"):
        d = self.store.one("SELECT id FROM downloads WHERE state='downloading' ORDER BY id DESC")
        self.store.update("downloads", d["id"], {"state": state})

    def test_next_candidate_then_backoff(self):
        self.sched.tick()
        self.assertEqual(len(self.dl.started), 1)
        self.kill()
        done = self.sched.tick()
        self.assertEqual((done["retried"], len(self.dl.started)), (1, 2))
        self.assertEqual(self.prowlarr.calls, 1)  # same search
        self.assertNotEqual(self.dl.started[0][2], self.dl.started[1][2])
        self.kill("failed")
        self.sched.tick()
        self.assertEqual(len(self.dl.started), 3)
        self.kill()
        self.sched.tick()  # max_attempts (3) reached: back off instead
        self.assertEqual(len(self.dl.started), 3)
        row = self.schedule(self.tid)
        self.assertEqual((row["last_outcome"], parse_time(row["next_at"]) - self.clock.t), ("exhausted", timedelta(hours=1)))
        # after the backoff a new search starts afresh
        self.clock.t += timedelta(hours=1, minutes=1)
        self.sched.tick()
        self.assertEqual(self.prowlarr.calls, 2)
        self.assertEqual(len(self.dl.started), 4)

    def test_removed_by_user_is_not_retried(self):
        self.sched.tick()
        self.kill("removed")
        self.assertEqual(self.sched.tick()["retried"], 0)

    def test_stalled_removal_is_retried(self):
        self.sched.tick()
        d = self.store.one("SELECT id FROM downloads")
        self.store.update("downloads", d["id"], {"state": "removed", "error": "stalled"})
        self.assertEqual(self.sched.tick()["retried"], 1)


class Held(Base):
    """A stalled download kept for want of another release (Downloads._hold)."""

    def test_hunted_hourly_and_replaced_by_the_first_other_release(self):
        self.build([self.movie_result(grp="ONE")])
        tid = self.movie()
        self.sched.tick()
        first = self.store.one("SELECT id FROM downloads")["id"]
        self.dl.hold(first)
        self.sched.tick()  # searched again: still only the held release
        self.assertEqual((self.prowlarr.calls, len(self.dl.started)), (2, 1))
        self.prowlarr.results.append(self.movie_result(grp="TWO"))
        self.clock.t += timedelta(minutes=30)
        self.sched.tick()  # not yet: once an hour
        self.assertEqual(self.prowlarr.calls, 2)
        self.clock.t += timedelta(minutes=31)
        self.sched.tick()
        self.assertEqual((self.prowlarr.calls, [s[2] for s in self.dl.started]),
                         (3, ["Movie.2000.1080p.BluRay.x264-ONE", "Movie.2000.1080p.BluRay.x264-TWO"]))
        old = self.store.get("downloads", first)
        self.assertEqual(old["state"], "removed")
        self.assertIn("replaced by download", old["error"])
        self.sched.tick()  # the replaced one is no 'next candidate' of its old search
        self.assertEqual(len(self.dl.started), 2)
        self.assertEqual(self.store.one("SELECT COUNT(*) n FROM downloads WHERE title_id=? AND state='downloading'",
                                        (tid,))["n"], 1)

    def test_held_download_uses_no_slot(self):
        self.build([self.movie_result(name="Movie"), self.movie_result(name="Other")], max_downloads=1)
        self.movie(name="Movie")
        self.sched.tick()
        self.assertEqual(len(self.dl.started), 1)
        self.dl.hold(self.store.one("SELECT id FROM downloads")["id"])
        self.movie(name="Other")
        self.sched.tick()
        self.assertEqual(len(self.dl.started), 2)


class Importing(Base):
    def test_completed_download_is_imported_and_upgrade_scheduled(self):
        self.build([], auto_upgrade=True)
        tid = self.movie()
        did = self.store.insert("downloads", {"title_id": tid, "episode_ids": [], "search_id": None, "purpose": "missing",
                                              "release": {}, "state": "completed", "added_at": "2026-11-05T00:00:00+00:00"})
        self.add_file(tid, None, 3)  # what the importer would have left
        done = self.sched.tick()
        self.assertEqual((self.importer.ran, done["imported"]), ([did], 1))
        self.assertEqual(self.schedule(tid)["last_outcome"], "no-results")  # tier 3: upgrade search ran at once

    def test_episode_whose_file_was_rejected_is_searched_again(self):
        # a season pack imported in part (the other files' durations rejected): the rest is still missing
        self.build([])
        tid = self.store.upsert_title({"kind": "series", "tmdb_id": 77, "name": "Show", "original_language": "english",
                                       "names": ["Show"], "wanted": 1, "source": "request"})
        e1, e2 = (self.store.upsert_episode(tid, 1, n, {"wanted": 1, "air_date": "2020-01-01"}) for n in (1, 2))
        self.store.insert("downloads", {"title_id": tid, "episode_ids": [e1, e2], "search_id": None, "purpose": "missing",
                                        "release": {}, "state": "completed", "added_at": "2026-11-05T00:00:00+00:00"})
        self.add_file(tid, e1, 1)  # only E01 got in
        self.sched._import_completed({"imported": 0})
        got = self.schedule(tid, 1, 1)
        self.assertEqual((got["last_outcome"], parse_time(got["next_at"]) - self.clock.t), ("imported", timedelta(days=30)))
        got = self.schedule(tid, 1, 2)
        self.assertEqual((got["last_outcome"], parse_time(got["next_at"]) - self.clock.t), ("rejected", timedelta(hours=1)))

    def test_import_error_marks_failed_and_continues(self):
        self.build([])
        tid = self.movie(wanted=0)
        self.importer.fail = True
        did = self.store.insert("downloads", {"title_id": tid, "episode_ids": [], "purpose": "missing", "release": {},
                                              "state": "completed", "added_at": "2026-11-05T00:00:00+00:00"})
        self.sched.tick()
        d = self.store.get("downloads", did)
        self.assertEqual(d["state"], "failed")
        self.assertIn("boom", d["error"])


class Request(Base):
    def test_movie(self):
        self.build()
        t = self.sched.request("movie", 55, None, "alice")
        self.assertEqual((t["kind"], t["name"], t["wanted"], t["source"], t["requested_by"]), ("movie", "Meet the Parents", 1, "request", "alice"))
        self.assertEqual(t["names"], ["Meet the Parents", "Mon beau-père et moi"])
        row = self.schedule(t["id"])
        self.assertEqual(parse_time(row["next_at"]), self.clock.t)
        ev = self.store.q("SELECT * FROM events WHERE kind='requested'")
        self.assertEqual((len(ev), ev[0]["title_id"], ev[0]["data"]["tmdbId"]), (1, t["id"], 55))
        again = self.sched.request("movie", 55)
        self.assertEqual(again["id"], t["id"])

    def test_series_all_seasons(self):
        self.build()
        t = self.sched.request("series", 66)
        eps = self.store.q("SELECT season, episode, wanted, air_date, name FROM episodes WHERE title_id=? ORDER BY season, episode", (t["id"],))
        self.assertEqual([(e["season"], e["episode"], e["wanted"]) for e in eps], [(1, 1, 1), (1, 2, 1), (2, 1, 1)])
        self.assertEqual(eps[1]["air_date"], "2020-01-08")
        self.assertEqual(self.store.one("SELECT COUNT(*) n FROM schedule")["n"], 3)

    def test_series_some_seasons(self):
        self.build()
        t = self.sched.request("series", 66, [2])
        eps = self.store.q("SELECT season, wanted FROM episodes WHERE title_id=? ORDER BY season, episode", (t["id"],))
        self.assertEqual([(e["season"], e["wanted"]) for e in eps], [(1, 0), (1, 0), (2, 1)])
        self.assertIsNone(self.schedule(t["id"], 1, 1))
        self.assertIsNotNone(self.schedule(t["id"], 2, 1))
        self.sched.request("series", 66, [1])  # asking another season later keeps season 2
        eps = self.store.q("SELECT wanted FROM episodes WHERE title_id=?", (t["id"],))
        self.assertEqual([e["wanted"] for e in eps], [1, 1, 1])


class FrenchDub(Base):
    """Without a French dub, T3/T4/T5 count as T1/T2/T3: a T3 file is the best that exists."""
    def plain(self, n):
        return [result(f"Movie.2000.1080p.BluRay.x264-G{i}", hash_=f"h{i}") for i in range(n)]

    def test_searches_see_whether_a_dub_exists(self):
        self.build(self.plain(5))
        tid = self.movie()
        self.searcher.decide(tid)
        self.assertEqual(self.store.get("titles", tid)["dubs"], {"french": {"seen": "none"}})
        self.prowlarr.results = self.plain(5) + [result("Movie.2000.MULTi.1080p.BluRay.x264-FR", hash_="fr")]
        self.searcher.decide(tid)
        self.assertEqual(self.store.get("titles", tid)["dubs"]["french"]["seen"], "yes")

    def test_too_few_releases_say_nothing(self):
        self.build(self.plain(4) + [result("Other.Film.2000.1080p.BluRay.x264-X")])
        tid = self.movie()
        self.searcher.decide(tid)
        self.assertIsNone(self.store.get("titles", tid)["dubs"])

    def test_no_dub_makes_t3_the_best(self):
        self.build()
        tid = self.movie()
        self.add_file(tid, None, 3)
        self.store.update("titles", tid, {"dubs": {"french": {"seen": "none"}}})
        self.assertEqual(self.sched.ask_upgrade(tid), 0)
        self.store.update("titles", tid, {"dubs": {"french": {"seen": "none", "mark": "exists"}}})  # the administrator knows better
        self.assertEqual(self.sched.ask_upgrade(tid), 1)

    def test_the_mark_drops_upgrades_it_makes_pointless(self):
        self.build()
        tid = self.movie()
        self.add_file(tid, None, 3)
        self.sched.ask_upgrade(tid)
        self.store.update("titles", tid, {"dubs": {"french": {"mark": "none"}}})
        self.assertEqual(self.sched.drop_reached(tid), 1)
        self.assertEqual(self.sched._eligible(), [])

    def test_t4_without_dub_can_still_gain_french_subtitles(self):
        self.build()
        tid = self.movie()
        self.add_file(tid, None, 4)
        self.store.update("titles", tid, {"dubs": {"french": {"mark": "none"}}})
        self.assertEqual(self.sched.ask_upgrade(tid), 1)
        self.assertEqual(self.sched.drop_reached(tid), 0)


if __name__ == "__main__":
    unittest.main()
