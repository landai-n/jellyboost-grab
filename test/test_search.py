import json
import os
import sys
import unittest
from datetime import datetime, timezone

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service"))

from jellyboost_grab import tiers  # noqa: E402
from jellyboost_grab import config  # noqa: E402
from jellyboost_grab.search import Searcher, aired  # noqa: E402
from jellyboost_grab.store import Store  # noqa: E402

MB = 1024 ** 2
GB = 1024 ** 3
BYOR = "A.Couple.of.Lies.S01.MULTi.AD.1080p.WEB.EAC3.5.1.AV1-BYOR"
GRACE = "A Couple of Lies S01E01 1080p WEB h264-GRACE"
TORRENT_SUBS = (b"d4:infod5:filesld6:lengthi5001e4:pathl5:a.nfoeed6:lengthi900e4:pathl4:Subs11:English.srteed6:lengthi"
                b"951353776e4:pathl5:a.mkveee4:name1:x12:piece lengthi8eee")


from jellyboost_grab.downloads import DryRun  # noqa: E402


class FakeProwlarr:
    def __init__(self, results=()):
        self.results, self.calls, self.targets = list(results), 0, []

    def search_target(self, target):
        self.calls += 1
        self.targets.append(target)
        return list(self.results)


class FakeDownloads:
    def __init__(self, store, dry=False, probe=None):
        self.store, self.dry, self.probe, self.started, self.probes = store, dry, probe, [], 0

    def start(self, title, episode_ids, candidate, purpose, search_id):
        if self.dry:
            raise DryRun()
        did = self.store.insert("downloads", {"title_id": title["id"], "episode_ids": episode_ids, "search_id": search_id,
                                              "purpose": purpose, "release": candidate.to_dict(),
                                              "info_hash": candidate.raw.get("infoHash"), "state": "downloading",
                                              "added_at": "2026-01-01T00:00:00+00:00"})
        self.started.append((title["id"], list(episode_ids), candidate, purpose))
        return did

    def poll(self):
        pass

    def probe_header(self, candidate, title):
        self.probes += 1
        return self.probe


class FakeNfo:
    def __init__(self, text):
        self.text, self.reads = text, 0

    def read(self, torrent, files):
        self.reads += 1
        return self.text


def result(title, indexer, seeders, size, guid=None, hash_=None):
    return {"title": title, "indexer": indexer, "seeders": seeders, "size": size, "guid": guid or title,
            "infoHash": hash_, "downloadUrl": "http://x/" + title}


def make_store(episodes=((1, 1), (1, 2), (1, 3), (1, 4)), wanted=1, language="swedish"):
    store = Store(":memory:")
    tid = store.upsert_title({"kind": "series", "tmdb_id": 10, "name": "A Couple of Lies", "original_name": "Ett par lögner",
                              "original_language": language, "names": ["A Couple of Lies", "Trouble echange"],
                              "wanted": 1, "source": "request"})
    ids = {}
    for s, e in episodes:
        ids[(s, e)] = store.upsert_episode(tid, s, e, {"air_date": "2020-01-01", "wanted": wanted})
    return store, tid, ids


def add_file(store, tid, ep_id, scene, streams, tier=None, state="current", origin="library"):
    t = tier if tier is not None else tiers.measure(tiers.Streams(**streams), "swedish").tier
    return store.insert("files", {"title_id": tid, "episode_id": ep_id, "path": f"/lib/{scene}.mkv", "scene_name": scene,
                                  "streams": streams, "tier": t, "state": state, "origin": origin})


def searcher(store, results, conf=None, **kw):
    conf = conf or config.Conf()
    dl = kw.pop("downloads", None) or FakeDownloads(store)
    clock = kw.pop("clock", None) or (lambda: datetime(2026, 11, 5, tzinfo=timezone.utc))
    kw.setdefault("fetch_page", no_network)
    return Searcher(conf, store, FakeProwlarr(results), kw.pop("nfo", None), dl, fetch_torrent=kw.pop("fetch", lambda r: None),
                    clock=clock, **kw), dl


def private_conf():
    conf = config.Conf()
    conf.private_indexers = "PrivateTracker"
    return conf


def no_network(url):
    from jellyboost_grab.deluge import ClientError
    raise ClientError(f"tests do not read {url}")


class CoupleOfLies(unittest.TestCase):
    """Real data: BYOR (PrivateTracker) MULTi pack against GRACE (PublicTracker) episode."""

    def setUp(self):
        self.store, self.tid, self.ids = make_store()
        byor = {"audio": ["swedish", "french"], "subs": ["swedish", "french"]}
        grace = {"audio": ["swedish", "english"], "subs": ["english", "french", "swedish"]}
        # E02-E04 on disk: BYOR's files lack English subs, GRACE's have English and French
        add_file(self.store, self.tid, self.ids[(1, 2)], "A.Couple.of.Lies.S01E02.MULTi.1080p.WEB.EAC3-BYOR", byor)
        add_file(self.store, self.tid, self.ids[(1, 3)], "A.Couple.of.Lies.S01E03.MULTi.1080p.WEB.EAC3-BYOR", byor)
        add_file(self.store, self.tid, self.ids[(1, 4)], "A.Couple.of.Lies.S01E04.MULTi.1080p.WEB.EAC3-BYOR", byor)
        for n in (5, 6, 7):
            add_file(self.store, self.tid, None, f"A.Couple.of.Lies.S01E0{n}.1080p.WEB.h264-GRACE", grace)
        self.results = [result(BYOR, "PrivateTracker", 32, 14 * GB, hash_="b" * 40), result(GRACE, "PublicTracker", 5, 900 * MB, hash_="a" * 40)]

    def test_grace_wins(self):
        s, dl = searcher(self.store, self.results)
        out = s.decide(self.tid, 1, 1, reason="missing")
        self.assertEqual(out["outcome"], "picked")
        self.assertEqual(out["decision"]["pick"]["title"], GRACE)
        self.assertEqual(out["decision"]["purpose"], "missing")
        self.assertEqual(out["decision"]["pick"]["episodeIds"], [self.ids[(1, 1)]])
        self.assertEqual([c["title"] for c in out["decision"]["candidates"]], [GRACE, BYOR])
        ev = self.store.q("SELECT * FROM events WHERE kind='searched'")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["data"]["outcome"], "picked")

    def test_plan_adds_byor_french_dub_to_grace(self):
        s, dl = searcher(self.store, self.results)
        plan = s.decide(self.tid, 1, 1)["decision"]["plan"]
        self.assertEqual(plan["base"]["title"], GRACE)
        self.assertEqual([(d["title"], d["tracks"]) for d in plan["donors"]], [(BYOR, ["fr_audio"])])
        self.assertEqual((plan["likelyTier"], plan["carriedOut"]), (1, False))
        self.assertEqual(dl.started, [])  # recorded only

    def test_nothing_better_alone_but_a_plan_would_be(self):
        add_file(self.store, self.tid, self.ids[(1, 1)], "A.Couple.of.Lies.S01E01.old",
                 {"audio": ["swedish", "english"], "subs": ["english", "french"]})
        s, _ = searcher(self.store, self.results)
        out = s.decide(self.tid, 1, 1, reason="upgrade")
        self.assertEqual(out["outcome"], "nothing-better")
        self.assertEqual(out["decision"]["plan"]["likelyTier"], 1)

    def test_a_release_rejected_as_no_better_is_still_a_measured_donor(self):
        # E01 is GRACE-like (T3: no French audio); BYOR was downloaded before, measured and blocklisted as no better
        add_file(self.store, self.tid, self.ids[(1, 1)], "A.Couple.of.Lies.S01E01.old",
                 {"audio": ["swedish", "english"], "subs": ["english", "french"]})
        self.store.block(self.tid, "b" * 40, BYOR, "not better: below floor against T3",
                         {"audio": ["swedish", "french"], "subs": ["swedish", "french"]})
        s, _ = searcher(self.store, [result(BYOR, "PublicTracker", 32, 14 * GB, hash_="b" * 40)])  # found again, public
        out = s.decide(self.tid, 1, 1, reason="upgrade")
        donors = out["decision"]["dubPlan"]["donors"]
        self.assertEqual((out["outcome"], donors[0]["title"], donors[0]["language"], donors[0]["grounded"]),
                         ("nothing-better", BYOR, "french", True))
        self.store.block(self.tid, "b" * 40, BYOR, "dub: the offset jumps")  # it failed as a donor: no more
        self.assertNotIn("dubPlan", s.decide(self.tid, 1, 1, reason="upgrade")["decision"])

    def test_an_upgrade_pack_covers_the_whole_season(self):
        add_file(self.store, self.tid, self.ids[(1, 1)], "A.Couple.of.Lies.S01E01.old", {"audio": ["swedish"], "subs": []})
        s, _ = searcher(self.store, [result("A Couple of Lies S01 1080p WEB h264-GRACE", "PublicTracker", 9, 4 * GB, hash_="c" * 40)])
        out = s.decide(self.tid, 1, 1, reason="upgrade")
        self.assertEqual(out["outcome"], "picked")
        # E01 to E04 all have a file (E01 the old one): the pack replaces them all, imported whole or not at all
        self.assertEqual(sorted(out["decision"]["pick"]["episodeIds"]), sorted(self.ids.values()))

    def test_private_upgrade_takes_no_season_pack(self):
        add_file(self.store, self.tid, self.ids[(1, 1)], "A.Couple.of.Lies.S01E01.old", {"audio": ["swedish"], "subs": []})
        s, _ = searcher(self.store, [result("A Couple of Lies S01 1080p WEB h264-GRACE", "PrivateTracker", 9, 4 * GB, hash_="c" * 40)],
                        conf=private_conf())
        out = s.decide(self.tid, 1, 1, reason="upgrade")
        self.assertNotEqual(out["outcome"], "picked")
        self.assertIn("not season packs", out["decision"]["candidates"][0]["rejected"])

    def test_public_wins_at_equal_quality(self):
        same = "A Couple of Lies S01E01 1080p WEB h264-GRACE"
        s, _ = searcher(self.store, [result(same, "PrivateTracker", 50, 900 * MB, guid="p", hash_="d" * 40),
                                     result(same, "PublicTracker", 5, 900 * MB, guid="q", hash_="e" * 40)],
                        conf=private_conf())
        out = s.decide(self.tid, 1, 1)
        self.assertEqual(out["decision"]["pick"]["indexer"], "PublicTracker")

    def test_target_names_and_season_size(self):
        s, _ = searcher(self.store, self.results)
        s.decide(self.tid, 1, 1)
        t = s.prowlarr.targets[0]
        self.assertEqual(t.names, ["A Couple of Lies", "Ett par lögner", "Trouble echange"])
        self.assertEqual((t.kind, t.season, t.episode, t.season_episodes, t.original_language),
                         ("episode", 1, 1, 4, "swedish"))

    def test_blocklisted_key_rejected(self):
        self.store.block(self.tid, "a" * 40, GRACE, "rejected")
        s, _ = searcher(self.store, self.results)
        out = s.decide(self.tid, 1, 1)
        grace = next(c for c in out["decision"]["candidates"] if c["title"] == GRACE)
        self.assertEqual(grace["rejected"], "blocklisted")
        self.assertEqual(out["decision"]["pick"]["title"], BYOR)

    def test_blocklisted_by_normalised_title(self):
        self.store.block(self.tid, "a couple of lies s01e01 1080p web h264 grace", GRACE, "rejected")
        s, _ = searcher(self.store, [self.results[1]])
        out = s.decide(self.tid, 1, 1)
        self.assertEqual(out["outcome"], "no-results")
        self.assertEqual(out["decision"]["counts"]["rejected"], {"blocklisted": 1})

    def test_no_results(self):
        s, _ = searcher(self.store, [])
        self.assertEqual(s.decide(self.tid, 1, 1)["outcome"], "no-results")

    def test_prowlarr_error_is_recorded(self):
        s, _ = searcher(self.store, [])
        s.prowlarr.search_target = lambda t: (_ for _ in ()).throw(RuntimeError("down"))
        out = s.decide(self.tid, 1, 1)
        self.assertEqual((out["outcome"], out["decision"]["error"]), ("error", "down"))

    def test_upgrade_nothing_better_at_tier_1(self):
        add_file(self.store, self.tid, self.ids[(1, 1)], "A.Couple.of.Lies.S01E01.old", {"audio": ["swedish", "french"], "subs": ["english", "french"]}, tier=1)
        s, _ = searcher(self.store, self.results)
        out = s.decide(self.tid, 1, 1, reason="upgrade")
        self.assertEqual((out["outcome"], out["decision"]["purpose"]), ("nothing-better", "upgrade"))
        self.assertIsNone(out["decision"]["pick"])
        self.assertTrue(all(c["rejected"] for c in out["decision"]["candidates"]))

    def test_720p_stands_in_when_no_1080p_release_exists(self):
        s, _ = searcher(self.store, [result("A Couple of Lies S01E01 720p WEB x264-X", "PublicTracker", 9, 700 * MB)])
        out = s.decide(self.tid, 1, 1, reason="missing")
        self.assertEqual(out["outcome"], "picked")
        self.assertIn("720p: no 1080p release found", out["decision"]["pick"]["notes"])

    def test_720p_is_left_out_when_a_1080p_release_exists(self):
        s, _ = searcher(self.store, self.results + [result("A Couple of Lies S01E01 720p WEB x264-X", "PublicTracker", 90, 700 * MB)])
        out = s.decide(self.tid, 1, 1, reason="missing")
        self.assertEqual(out["decision"]["pick"]["title"], GRACE)
        self.assertEqual(out["decision"]["counts"]["rejected"].get("720p resolution: a 1080p release exists"), 1)

    def test_1080p_as_good_replaces_a_720p_file(self):
        s, _ = searcher(self.store, self.results)
        likely = s.decide(self.tid, 1, 1)["decision"]["pick"]["estimate"]["likelyTier"]
        add_file(self.store, self.tid, self.ids[(1, 1)], "A.Couple.of.Lies.S01E01.720p.WEB.x264-X", {"audio": ["swedish"], "subs": []}, tier=likely)
        out = s.decide(self.tid, 1, 1, reason="upgrade")
        self.assertEqual((out["outcome"], out["decision"]["pick"]["title"]), ("picked", GRACE))
        self.assertIn("1080p over the 720p file", out["decision"]["pick"]["notes"])

    def test_an_upgrade_of_a_1080p_file_takes_no_720p(self):
        add_file(self.store, self.tid, self.ids[(1, 1)], "A.Couple.of.Lies.S01E01.1080p.WEB.x264-X", {"audio": ["swedish"], "subs": []}, tier=6)
        s, _ = searcher(self.store, [result("A Couple of Lies S01E01 MULTi 720p WEB x264-X", "PublicTracker", 9, 700 * MB)])
        out = s.decide(self.tid, 1, 1, reason="upgrade")
        self.assertEqual(out["outcome"], "no-results")
        self.assertEqual(out["decision"]["candidates"][0]["rejected"], "720p resolution")

    def test_upgrade_picks_when_expected_better(self):
        s, _ = searcher(self.store, self.results)
        likely = s.decide(self.tid, 1, 1)["decision"]["pick"]["estimate"]["likelyTier"]
        self.assertLess(likely, tiers.FLOOR)
        add_file(self.store, self.tid, self.ids[(1, 1)], "A.Couple.of.Lies.S01E01.old", {"audio": ["swedish"], "subs": []}, tier=likely + 1)
        out = s.decide(self.tid, 1, 1)
        self.assertEqual((out["outcome"], out["decision"]["pick"]["title"]), ("picked", GRACE))
        # E02-E04 are BYOR: a better group may move the season (the rest follows once it is imported)
        self.assertIn("moves season 1 from byor to grace", out["decision"]["pick"]["notes"])
        # a current file as good as the pick: nothing better
        self.store.x("UPDATE files SET tier=? WHERE episode_id=?", (likely, self.ids[(1, 1)]))
        self.assertEqual(s.decide(self.tid, 1, 1)["outcome"], "nothing-better")

    def test_torrent_files_and_nfo(self):
        nfo = FakeNfo("Audio #1\nLanguage : Swedish\nAudio #2\nLanguage : French\nText #1\nLanguage : French\n")
        results = [result(BYOR, "PrivateTracker", 32, 14 * GB, hash_="b" * 40)]
        s, _ = searcher(self.store, results, nfo=nfo, fetch=lambda r: TORRENT_SUBS)
        out = s.decide(self.tid, 1, 1)
        c = out["decision"]["candidates"][0]
        self.assertEqual(c["estimate"]["source"], "nfo")
        self.assertEqual(nfo.reads, 1)
        self.assertIsNotNone(self.store.torrent_get("b" * 40)["files"])
        s.decide(self.tid, 1, 1)
        self.assertEqual(nfo.reads, 1)  # cached

    def test_torrent_reads_off(self):
        calls = []
        s, _ = searcher(self.store, self.results, conf=config.Conf(torrent_reads=False), fetch=lambda r: calls.append(r))
        s.decide(self.tid, 1, 1)
        self.assertEqual(calls, [])


class Probe(unittest.TestCase):
    """No priors: the titles alone leave BYOR and GRACE unsure, so they are probed."""

    def setUp(self):
        self.store, self.tid, self.ids = make_store()
        self.results = [result(BYOR, "PrivateTracker", 32, 14 * GB, hash_="b" * 40), result(GRACE, "PublicTracker", 5, 900 * MB, hash_="a" * 40)]

    def test_probe_overrides_estimate(self):
        dl = FakeDownloads(self.store, probe=tiers.Streams(audio=["swedish", "french"], subs=["english", "french"]))
        s, _ = searcher(self.store, self.results, downloads=dl)
        out = s.decide(self.tid, 1, 1)
        self.assertGreater(dl.probes, 0)
        probed = [c for c in out["decision"]["candidates"] if c["estimate"]["source"] == "probe"]
        self.assertTrue(probed)
        self.assertEqual(probed[0]["estimate"]["likelyTier"], 1)

    def test_probe_cached_and_disabled(self):
        dl = FakeDownloads(self.store)
        conf = config.Conf(probe_reads=False)
        s, _ = searcher(self.store, self.results, conf=conf, downloads=dl)
        s.decide(self.tid, 1, 1)
        self.assertEqual(dl.probes, 0)
        self.store.torrent_put("a" * 40, probe={"audio": ["swedish"], "subs": []})
        s2, _ = searcher(self.store, self.results, downloads=dl)
        s2.decide(self.tid, 1, 1)
        self.assertEqual(dl.probes, 1)  # one was cached



class SeasonPack(unittest.TestCase):
    def setUp(self):
        self.store, self.tid, self.ids = make_store(episodes=((1, 1), (1, 2), (1, 3)), language="english")
        self.pack = result("A.Couple.of.Lies.S01.1080p.WEB.h264-GRACE", "PrivateTracker", 10, 6 * GB, hash_="c" * 40)
        self.single = result("A.Couple.of.Lies.S01E01.1080p.WEB.h264-GRACE", "PUB", 10, 1 * GB, hash_="d" * 40)

    def test_pack_preferred_when_several_missing(self):
        s, _ = searcher(self.store, [self.single, self.pack])
        out = s.decide(self.tid, 1, 1, reason="missing")
        self.assertEqual(out["decision"]["pick"]["title"], self.pack["title"])
        self.assertEqual(out["decision"]["pick"]["episodeIds"], sorted(self.ids.values()))
        # the fallback single covers only its episode
        self.assertEqual(out["decision"]["queue"][1]["episodeIds"], [self.ids[(1, 1)]])

    def test_single_when_only_one_missing(self):
        for e in (2, 3):
            add_file(self.store, self.tid, self.ids[(1, e)], f"x.S01E0{e}", {"audio": ["english"], "subs": ["english"]}, tier=3)
        s, _ = searcher(self.store, [self.single, self.pack])
        out = s.decide(self.tid, 1, 1)
        self.assertEqual(out["decision"]["pick"]["title"], self.single["title"])

    def test_worse_pack_not_preferred(self):
        # a VOSTFR... pack promising less than the single: the single wins
        pack = result("A.Couple.of.Lies.S01.VF.1080p.WEB.h264-GRACE", "PrivateTracker", 10, 6 * GB, hash_="e" * 40)
        s, _ = searcher(self.store, [self.single, pack])
        out = s.decide(self.tid, 1, 1)
        self.assertEqual(out["decision"]["pick"]["title"], self.single["title"])
        self.assertEqual(out["decision"]["pick"]["episodeIds"], [self.ids[(1, 1)]])

    def test_unaired_episode_not_counted(self):
        self.store.x("UPDATE episodes SET air_date='2026-11-05' WHERE id IN (?, ?)", (self.ids[(1, 2)], self.ids[(1, 3)]))
        s, _ = searcher(self.store, [self.single, self.pack])
        out = s.decide(self.tid, 1, 1)  # clock is midnight Nov 5: aired + 6 h is in the future
        self.assertEqual(out["decision"]["pick"]["title"], self.single["title"])


class Grab(unittest.TestCase):
    def setUp(self):
        self.store, self.tid, self.ids = make_store(episodes=((1, 1),), language="english")
        self.results = [result("A.Couple.of.Lies.S01E01.1080p.WEB.h264-GRACE", "PUB", 10, GB, hash_="1" * 40),
                        result("A.Couple.of.Lies.S01E01.1080p.WEB.h264-OTHER", "PUB", 9, GB, hash_="2" * 40),
                        result("A.Couple.of.Lies.S01E01.1080p.WEB.h264-THIRD", "PUB", 8, GB, hash_="3" * 40)]

    def test_next_candidate_each_time_until_max_attempts(self):
        s, dl = searcher(self.store, self.results, conf=config.Conf(max_attempts=2))
        sid = s.decide(self.tid, 1, 1)["id"]
        first = s.grab(sid)
        self.assertEqual(first["episodeIds"], [self.ids[(1, 1)]])
        self.assertEqual(self.store.get("searches", sid)["outcome"], "downloading")
        self.assertIsNotNone(s.grab(sid))
        self.assertIsNone(s.grab(sid))
        self.assertEqual(self.store.get("searches", sid)["outcome"], "exhausted")
        self.assertEqual(len({c[2].key for c in dl.started}), 2)

    def test_dry_run(self):
        s, dl = searcher(self.store, self.results, downloads=FakeDownloads(self.store, dry=True))
        sid = s.decide(self.tid, 1, 1)["id"]
        self.assertIsNone(s.grab(sid))
        self.assertEqual(self.store.get("searches", sid)["outcome"], "dry-run")

    def test_start_failure_goes_to_next(self):
        s, dl = searcher(self.store, self.results)
        real = dl.start
        calls = []

        def flaky(*a):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("deluge down")
            return real(*a)
        dl.start = flaky
        sid = s.decide(self.tid, 1, 1)["id"]
        self.assertIsNotNone(s.grab(sid))
        self.assertEqual(len(calls), 2)


class Movie(unittest.TestCase):
    def test_movie_target_and_pick(self):
        store = Store(":memory:")
        tid = store.upsert_title({"kind": "movie", "tmdb_id": 5, "name": "Meet the Parents", "original_language": "english",
                                  "year": 2000, "names": ["Mon beau-père et moi"], "wanted": 1, "source": "request"})
        r = result("Meet.the.Parents.2000.1080p.BluRay.x264-GRP", "PUB", 10, 8 * GB, hash_="f" * 40)
        s, _ = searcher(store, [r])
        out = s.decide(tid, reason="missing")
        self.assertEqual(out["outcome"], "picked")
        self.assertEqual((out["season"], out["episode"]), (None, None))
        self.assertEqual(out["decision"]["pick"]["episodeIds"], [])
        self.assertEqual(s.prowlarr.targets[0].year, 2000)


class Aired(unittest.TestCase):
    def test_aired(self):
        now = datetime(2026, 11, 5, 5, 59, tzinfo=timezone.utc)
        self.assertFalse(aired("2026-11-05", now))
        self.assertTrue(aired("2026-11-05", now.replace(hour=6)))
        self.assertFalse(aired(None, now))
        self.assertTrue(aired("2020-01-01", now))


if __name__ == "__main__":
    unittest.main()


class LocalNames(unittest.TestCase):
    """A title is searched in each language of the ladder: French trackers name releases by the French title."""

    def setUp(self):
        self.ladder = (tiers.DUBS, tiers.SUBS)
        tiers.set_ladder(["french"], ["english", "french", "indonesian"])

    def tearDown(self):
        tiers.set_ladder(*self.ladder)

    def godfather(self, **kw):
        names = ["The Godfather", "De Peetvader", "教父", "Baba", "Il Padrino", "El Padrino", "Le Parrain"]
        return {"id": 1, "kind": "movie", "name": "The Godfather", "original_name": "The Godfather",
                "original_language": "english", "year": 1972, "names": names,
                "local_names": {"french": ["Le Parrain"], "indonesian": ["The Godfather"], "italian": ["Il Padrino"]},
                **kw}

    def queries(self, title):
        from jellyboost_grab.prowlarr import Prowlarr
        target = Searcher(config.Conf(), Store(":memory:"), None, None, None).target(title)
        p = Prowlarr("http://prowlarr", "/nowhere")
        sent = []
        p.search = lambda q, cats: sent.append(q) or []
        p.search_target(target)
        return target, sent

    def test_the_french_title_is_searched_however_many_names(self):
        target, sent = self.queries(self.godfather())
        self.assertEqual(sent, ["The Godfather", "Le Parrain", "De Peetvader"])  # then other names up to three
        self.assertEqual(target.local_names, ["The Godfather", "Le Parrain"])
        self.assertIn("Le Parrain", target.names)  # its releases match the title

    def test_a_language_off_the_ladder_is_not_searched_first(self):
        _, sent = self.queries(self.godfather(local_names={"italian": ["Il Padrino"]}))
        self.assertEqual(sent, ["The Godfather", "De Peetvader", "Baba"])  # "教父" has no Latin letters: never sent

    def test_every_ladder_language_goes_past_the_cap(self):
        tiers.set_ladder(["french", "german"], ["english", "french"])
        _, sent = self.queries(self.godfather(original_name="Der Pate Original",
                                              local_names={"french": ["Le Parrain"], "german": ["Der Pate"]}))
        self.assertEqual(sent, ["The Godfather", "Der Pate Original", "Le Parrain", "Der Pate"])

    def test_a_title_not_refreshed_yet_is_searched_as_before(self):
        _, sent = self.queries(self.godfather(local_names=None))
        self.assertEqual(sent, ["The Godfather", "De Peetvader", "Baba"])

    def test_the_decision_keeps_its_shape(self):
        target, _ = self.queries(self.godfather())
        self.assertNotIn("local_names", target.to_dict())

    def test_the_store_keeps_them(self):
        store = Store(":memory:")
        tid = store.upsert_title({"kind": "movie", "tmdb_id": 238, "name": "The Godfather", "names": ["The Godfather"],
                                  "local_names": {"french": ["Le Parrain"]}, "source": "request"})
        self.assertEqual(store.get("titles", tid)["local_names"], {"french": ["Le Parrain"]})
