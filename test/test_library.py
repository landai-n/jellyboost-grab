import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service"))

from jellyboost_grab import tiers  # noqa: E402
from jellyboost_grab import jellyboost, probe, tmdb  # noqa: E402
from jellyboost_grab.config import Conf  # noqa: E402
from jellyboost_grab.library import Library  # noqa: E402
from jellyboost_grab.store import Store  # noqa: E402


# ---- TMDB
MOVIE = {"id": 11, "title": "Les Visiteurs", "original_title": "Les Visiteurs", "original_language": "fr",
         "release_date": "1993-12-29", "status": "Released", "imdb_id": "tt0108398",
         "alternative_titles": {"titles": [{"title": "The Visitors"}]},
         "translations": {"translations": [{"iso_639_1": "fr", "data": {"title": "Les Visiteurs"}},
                                           {"iso_639_1": "de", "data": {"title": "Die Besucher"}}]},
         "release_dates": {"results": [
             {"iso_3166_1": "FR", "release_dates": [{"type": 3, "release_date": "1993-12-29T00:00:00.000Z"}]},
             {"iso_3166_1": "US", "release_dates": [{"type": 4, "release_date": "2001-05-01T00:00:00.000Z"},
                                                    {"type": 4, "release_date": "2002-01-01T00:00:00.000Z"}]}]}}
TV = {"id": 22, "name": "Bonniers", "original_name": "Bonnier", "original_language": "sv", "first_air_date": "2020-01-10",
      "status": "Returning Series", "external_ids": {"imdb_id": "tt999"},
      "seasons": [{"season_number": 0}, {"season_number": 1}, {"season_number": 2}]}
SEASONS = {1: [{"episode_number": 1, "name": "A", "air_date": "2020-01-10"}, {"episode_number": 2, "name": "B", "air_date": "2020-01-17"}],
           2: [{"episode_number": 1, "name": "C", "air_date": "2021-01-10"}, {"episode_number": 2, "name": "D", "air_date": "2099-01-01"}]}


class FakeTmdb:
    """Stands in for tmdb.Tmdb in library tests."""
    def __init__(self):
        self.calls = []
        self.found = {}

    def movie(self, i):
        self.calls.append(("movie", i))
        return {"tmdb_id": i, "imdb_id": "tt1", "name": f"Movie {i}", "original_name": f"Movie {i}", "original_language": "french",
                "year": 1999, "names": [f"Movie {i}"], "status": "Released", "release_date": "1999-01-01"}

    def tv(self, i):
        self.calls.append(("tv", i))
        return {"tmdb_id": i, "imdb_id": "tt2", "name": "Show", "original_name": "Show", "original_language": "swedish",
                "year": 2020, "names": ["Show"], "status": "Returning Series", "release_date": "2020-01-10",
                "seasons": [{"season": s, "episodes": [{"episode": e["episode_number"], "name": e["name"], "air_date": e["air_date"]}
                                                       for e in eps]} for s, eps in SEASONS.items()]}

    def find_tmdb(self, imdb_id=None, tvdb_id=None, kind=None):
        return self.found.get(imdb_id or tvdb_id)


class TmdbTests(unittest.TestCase):
    def make(self, responses):
        self.urls = []
        self.sleeps = []

        def fetch(url):
            self.urls.append(url)
            r = responses(url)
            if isinstance(r, Exception):
                raise r
            return r
        return tmdb.Tmdb("K", fetch=fetch, sleep=self.sleeps.append)

    def test_movie(self):
        t = self.make(lambda u: MOVIE)
        m = t.movie(11)
        self.assertEqual((m["name"], m["year"], m["original_language"], m["imdb_id"]), ("Les Visiteurs", 1993, "french", "tt0108398"))
        self.assertEqual(m["release_date"], "2001-05-01")  # earliest digital release
        self.assertEqual(m["names"], ["Les Visiteurs", "The Visitors"])
        self.assertIn("api_key=K", self.urls[0])

    def test_movie_title_in_each_language(self):
        d = {**MOVIE, "translations": {"translations": [
            {"iso_639_1": "fr", "iso_3166_1": "CA", "data": {"title": "Les Visiteurs du Québec"}},
            {"iso_639_1": "fr", "iso_3166_1": "FR", "data": {"title": "Les Visiteurs"}},
            {"iso_639_1": "de", "iso_3166_1": "DE", "data": {"title": "Die Besucher"}},
            {"iso_639_1": "en", "iso_3166_1": "US", "data": {"title": ""}}]}}  # no title of its own
        m = self.make(lambda u: d).movie(11)
        self.assertEqual(m["local_names"], {"french": ["Les Visiteurs", "Les Visiteurs du Québec"],
                                            "german": ["Die Besucher"]})

    def test_movie_theatrical_fallback(self):
        d = {**MOVIE, "release_dates": {"results": [{"release_dates": [{"type": 3, "release_date": "1993-12-29T00:00:00Z"}]}]}}
        self.assertEqual(self.make(lambda u: d).movie(11)["release_date"], "1993-12-29")

    def test_tv_skips_specials_and_maps_language(self):
        def r(url):
            if "/season/" in url:
                return {"episodes": SEASONS[int(url.split("/season/")[1].split("?")[0])]}
            return TV
        t = self.make(r)
        d = t.tv(22)
        self.assertEqual([s["season"] for s in d["seasons"]], [1, 2])
        self.assertEqual(d["original_language"], "swedish")
        self.assertEqual(d["seasons"][0]["episodes"][1], {"episode": 2, "name": "B", "air_date": "2020-01-17"})
        self.assertEqual(d["imdb_id"], "tt999")
        self.assertFalse(any("/season/0" in u for u in self.urls))

    def test_429_waits_once(self):
        n = []

        def r(url):
            n.append(1)
            return tmdb.TmdbError("slow", 429, 3.0) if len(n) == 1 else MOVIE
        t = self.make(r)
        self.assertEqual(t.movie(11)["tmdb_id"], 11)
        self.assertIn(3.0, self.sleeps)
        t2 = self.make(lambda u: tmdb.TmdbError("slow", 429, 1.0))
        with self.assertRaises(tmdb.TmdbError):
            t2.movie(1)

    def test_find(self):
        t = self.make(lambda u: {"movie_results": [], "tv_results": [{"id": 5}]})
        self.assertEqual(t.find_tmdb(tvdb_id=77), 5)
        self.assertIn("external_source=tvdb_id", self.urls[0])
        self.assertIsNone(self.make(lambda u: {"movie_results": [{"id": 1}], "tv_results": []}).find_tmdb(imdb_id="tt1", kind="series"))
        self.assertIsNone(t.find_tmdb())


# ---- Jellyboost
class JellyboostTests(unittest.TestCase):
    def test_items_normalised_and_paged(self):
        calls = []
        pages = [{"items": [{"id": "a", "kind": "episode", "name": "E", "year": None, "path": "/media/series/S/E1.mkv",
                             "tmdbId": 11, "imdbId": "tt1", "tvdbId": None, "seriesId": "S1", "season": 1, "episode": 2}],
                  "total": 2},
                 {"items": [{"id": "b", "kind": "episode", "name": "F", "tvdbId": "9", "season": 1, "episode": 3}],
                  "total": 2}]

        def tr(method, url, headers, body):
            calls.append((method, url, headers))
            return pages[len(calls) - 1]
        jb = jellyboost.Jellyboost("http://jb/", "TOK", tr)
        items = jb.episodes("S1")
        self.assertEqual((items[0]["tmdb_id"], items[0]["imdb_id"], items[0]["season"], items[0]["episode"]), (11, "tt1", 1, 2))
        self.assertEqual((items[1]["tvdb_id"], items[1]["tmdb_id"], items[1]["path"]), ("9", None, None))
        self.assertEqual(calls[0][2]["X-Jellyboost-Token"], "TOK")
        self.assertEqual(calls[0][2]["X-Jellyboost-Service"], "jellyboost-grab")
        self.assertNotIn("Authorization", calls[0][2])
        self.assertTrue(calls[0][1].startswith("http://jb/Jellyboost/Services/Library?"))
        self.assertIn("kind=episode", calls[0][1])
        self.assertIn("seriesId=S1", calls[0][1])
        self.assertIn("startIndex=1", calls[1][1])

    def test_scan_languages_tmdb_ping(self):
        calls = []
        answers = {"/Scan": None, "/Languages": {"household": ["fr", "en"], "users": []},
                   "/Tmdb": {"apiKey": "K"}, "/Ping": {"name": "jellyboost-grab", "jellyboostVersion": "10.11.11-jb.1"}}

        def tr(m, u, h, b):
            calls.append((m, u, b))
            return answers[u.split("/Jellyboost/Services")[1].split("?")[0]]
        jb = jellyboost.Jellyboost("http://jb", "T", tr)
        jb.refresh(["/media/movies/X"])
        jb.refresh([])
        self.assertEqual(len(calls), 1)
        self.assertEqual((calls[0][0], json.loads(calls[0][2])), ("POST", {"paths": ["/media/movies/X"]}))
        self.assertEqual(jb.languages()["household"], ["fr", "en"])
        self.assertEqual(jb.tmdb_key(), "K")
        self.assertTrue(jb.ping())
        self.assertEqual(jb.version, "10.11.11-jb.1")

    def test_ping_false_on_error_or_wrong_name(self):
        def boom(*a):
            raise jellyboost.JellyboostError("401", 401)
        self.assertFalse(jellyboost.Jellyboost("http://jb", "T", boom).ping())
        self.assertFalse(jellyboost.Jellyboost("http://jb", "T", lambda *a: {"name": "other"}).ping())

    def test_link_status(self):
        answers = [False, True, False]
        jb = type("J", (), {"ping": lambda s: answers.pop(0), "version": None})()
        link = jellyboost.Link(jb)
        self.assertEqual([link.status(), link.status(), link.status()], ["waiting", "ok", "down"])

    def test_tmdb_key_cached_daily_and_override(self):
        fetched, now = [], [0.0]

        class C:
            def tmdb_key(self):
                fetched.append(now[0])
                return f"K{len(fetched)}"
        k = jellyboost.TmdbKey(C(), clock=lambda: now[0])
        self.assertEqual((k(), k()), ("K1", "K1"))
        now[0] = 24 * 3600 + 1
        self.assertEqual(k(), "K2")
        k.invalidate()
        self.assertEqual(k(), "K3")
        self.assertEqual(jellyboost.TmdbKey(C(), "OVERRIDE")(), "OVERRIDE")
        self.assertEqual(len(fetched), 3)

    def test_tmdb_refetches_key_on_401(self):
        keys, urls = iter(["OLD", "NEW"]), []

        class K:
            cur = None

            def __call__(self):
                if self.cur is None:
                    self.cur = next(keys)
                return self.cur

            def invalidate(self):
                self.cur = None

        def fetch(url):
            urls.append(url)
            if "api_key=OLD" in url:
                raise tmdb.TmdbError("TMDB HTTP 401", 401)
            return {"id": 1}
        t = tmdb.Tmdb(K(), fetch=fetch, gap=0, sleep=lambda s: None)
        self.assertEqual(t._get("/movie/1"), {"id": 1})
        self.assertEqual(len(urls), 2)
        self.assertIn("api_key=NEW", urls[1])



# ---- probe
FF = {"streams": [{"codec_type": "video"}, {"codec_type": "audio", "tags": {"language": "fre"}},
                  {"codec_type": "audio", "tags": {"language": "eng"}}, {"codec_type": "subtitle", "tags": {"language": "eng"}}],
      "format": {"duration": "5400.5"}}


def fake_run(data=FF, code=0):
    def run(cmd, **kw):
        run.cmd = cmd
        return subprocess.CompletedProcess(cmd, code, json.dumps(data), "boom")
    return run


class ProbeTests(unittest.TestCase):
    def test_ffprobe_and_sidecars(self):
        with tempfile.TemporaryDirectory() as d:
            for n in ("Film.mkv", "Film.fr.srt", "Other.de.srt"):
                open(os.path.join(d, n), "w").close()
            run = fake_run()
            r = probe.ffprobe(os.path.join(d, "Film.mkv"), run=run)
        self.assertEqual(r["streams"].audio, ["french", "english"])
        self.assertEqual(r["streams"].subs, ["english", "french"])
        self.assertEqual((r["duration"], r["video"]), (5400.5, True))
        self.assertEqual(run.cmd[0], "ffprobe")

    def test_measure(self):
        with tempfile.TemporaryDirectory() as d:
            m = probe.measure(os.path.join(d, "x.mkv"), "english", run=fake_run())
        self.assertEqual((m["tier"], m["label"]), (tiers.measure(m["streams"], "english").tier, "T" + str(m["tier"])))
        self.assertEqual(m["covers"], ["french", "english"])

    def test_failures(self):
        with self.assertRaises(probe.ProbeError):
            probe.ffprobe("/nope", run=fake_run(code=1))

        def timeout(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 1)
        with self.assertRaises(probe.ProbeError):
            probe.ffprobe("/nope", run=timeout)
        with self.assertRaises(probe.ProbeError):
            probe.ffprobe("/nope", run=lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))


# ---- library
class FakeJf:
    def __init__(self):
        self.mv, self.sr, self.eps = [], [], {}

    def movies(self):
        return self.mv

    def series(self):
        return self.sr

    def episodes(self, sid):
        return self.eps.get(sid, [])


class FakeProbe:
    ProbeError = probe.ProbeError

    def __init__(self):
        self.paths, self.fail = [], set()

    def measure(self, path, lang, **kw):
        self.paths.append(path)
        if path in self.fail:
            raise probe.ProbeError("bad file")
        s = tiers.Streams(audio=["french", "english"], subs=[])
        t = tiers.measure(s, lang).tier
        return {"streams": s, "tier": t, "label": tiers.label(t), "covers": tiers.covers(s, lang), "duration": 3000.0, "video": True}


def item(i, name, path=None, tmdb_id=None, season=None, episode=None, imdb=None, tvdb=None):
    return {"id": i, "name": name, "year": 2000, "path": path, "tmdb_id": tmdb_id, "imdb_id": imdb, "tvdb_id": tvdb,
            "season": season, "episode": episode}


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.conf = Conf(library=self.root, library_jellyfin="/media")
        self.store = Store(":memory:")
        self.jf, self.tm, self.pr = FakeJf(), FakeTmdb(), FakeProbe()
        self.lib = Library(self.conf, self.store, self.jf, self.tm, prober=self.pr)

    def touch(self, rel, data=b"x"):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def movie(self, tmdb_id=11, rel="movies/Film (1999)/Film.1999.MULTi.mkv"):
        p = self.touch(rel)
        self.jf.mv.append(item("m1", "Film", "/media/" + rel, tmdb_id))
        return p

    def show(self, files=((1, 1), (1, 2))):
        self.jf.sr.append(item("s1", "Show", "/media/series/Show", 22))
        self.jf.eps["s1"] = []
        for s, e in files:
            rel = f"series/Show/Season {s}/Show.S{s:02d}E{e:02d}.mkv"
            self.touch(rel)
            self.jf.eps["s1"].append(item(f"e{s}{e}", f"Ep{e}", "/media/" + rel, season=s, episode=e))
        self.jf.eps["s1"].append(item("sp", "Special", "/media/series/Show/Season 0/sp.mkv", season=0, episode=1))

    def test_movie_sync(self):
        p = self.movie()
        c = self.lib.sync()
        self.assertEqual((c["movies"], c["measured"], c["unmatched"]), (1, 1, 0))
        t = self.store.title_by_tmdb("movie", 11)
        self.assertEqual((t["jellyfin_id"], t["folder"], t["source"], t["wanted"], t["original_language"]),
                         ("m1", os.path.dirname(p), "library", 0, "french"))
        f = self.store.current_file(t["id"], None)
        self.assertEqual((f["path"], f["origin"], f["scene_name"], f["streams"], f["covers"]),
                         (p, "library", "Film.1999.MULTi", {"audio": ["french", "english"], "subs": []}, ["french", "english"]))
        self.assertEqual((f["tier"], f["duration"], f["size"]), (tiers.measure(tiers.Streams(["french", "english"], []), "french").tier, 3000.0, 1))
        self.assertTrue(f["measured_at"])
        self.assertEqual(self.store.events()[-1]["kind"], "scanned")

    def test_resumable_and_remeasure_on_change(self):
        p = self.movie()
        self.lib.sync()
        c = self.lib.sync()
        self.assertEqual((c["measured"], c["skipped"]), (0, 1))
        self.assertEqual(len(self.pr.paths), 1)
        self.assertEqual(self.tm.calls, [("movie", 11)])  # TMDB not refreshed within tmdb_hours
        with open(p, "wb") as f:
            f.write(b"longer file")
        c = self.lib.sync()
        self.assertEqual(c["measured"], 1)
        self.assertEqual(len(self.store.q("SELECT id FROM files")), 1)

    def test_failed_probe_is_recorded_and_retried(self):
        p = self.movie()
        self.pr.fail.add(p)
        c = self.lib.sync()
        self.assertEqual(c["errors"], 1)
        f = self.store.q("SELECT * FROM files")[0]
        self.assertIsNone(f["streams"])
        self.pr.fail.clear()
        self.assertEqual(self.lib.sync()["measured"], 1)
        self.assertIsNotNone(self.store.q("SELECT * FROM files")[0]["streams"])

    def test_vanished_file_marked_deleted_never_removed(self):
        p = self.movie()
        self.lib.sync()
        os.remove(p)
        c = self.lib.sync()
        self.assertEqual(c["deleted"], 1)
        self.assertEqual(self.store.q("SELECT state FROM files")[0]["state"], "deleted")
        self.assertEqual(self.store.events()[-2]["kind"], "deleted")

    def test_unmounted_library_deletes_nothing(self):
        self.movie()
        self.lib.sync()
        self.conf.library = os.path.join(self.root, "absent")
        self.assertEqual(self.lib.sync()["deleted"], 0)

    def test_unmatched_skipped_and_logged_once(self):
        self.jf.mv.append(item("m9", "Mystery", "/media/movies/Mystery/m.mkv"))
        with self.assertLogs("jbg.library", "WARNING") as cm:
            c1 = self.lib.sync()
            c2 = self.lib.sync()
        self.assertEqual((c1["unmatched"], c2["unmatched"]), (1, 1))
        self.assertEqual(len([m for m in cm.output if "no TMDB id" in m]), 1)
        self.assertEqual(self.store.q("SELECT id FROM titles"), [])

    def test_find_by_imdb_and_tvdb(self):
        self.tm.found = {"tt5": 55, "123": 22}
        p = self.touch("movies/X (2000)/x.mkv")
        self.jf.mv.append(item("m", "X", "/media/movies/X (2000)/x.mkv", imdb="tt5"))
        self.jf.sr.append(item("s1", "Show", "/media/series/Show", tvdb="123"))
        c = self.lib.sync()
        self.assertEqual((c["movies"], c["series"]), (1, 1))
        self.assertIsNotNone(self.store.title_by_tmdb("movie", 55))
        self.assertIsNotNone(self.store.title_by_tmdb("series", 22))
        self.assertTrue(p)

    def test_series_sync(self):
        self.show()
        c = self.lib.sync()
        self.assertEqual((c["series"], c["episodes"], c["measured"]), (1, 2, 2))
        t = self.store.title_by_tmdb("series", 22)
        self.assertEqual((t["folder"], t["wanted"], t["jellyfin_id"]), (os.path.join(self.root, "series/Show"), 1, "s1"))
        eps = {(e["season"], e["episode"]): e for e in self.store.q("SELECT * FROM episodes")}
        self.assertEqual(sorted(eps), [(1, 1), (1, 2), (2, 1), (2, 2)])  # no season 0
        self.assertEqual((eps[1, 1]["jellyfin_id"], eps[1, 1]["name"], eps[1, 1]["air_date"]), ("e11", "A", "2020-01-10"))
        self.assertIsNone(eps[2, 1]["jellyfin_id"])
        self.assertEqual([self.store.current_file(t["id"], eps[k]["id"]) is not None for k in sorted(eps)], [True, True, False, False])
        # following wants the episodes after the newest on disk that air from now on: S02E01 aired years ago
        # (the back catalogue comes only when asked for), S02E02 airs in 2099; the ones on disk are not wanted
        self.assertEqual({k: v["wanted"] for k, v in eps.items()}, {(1, 1): 0, (1, 2): 0, (2, 1): 0, (2, 2): 1})

    def test_ended_series_not_followed(self):
        self.show()
        orig = self.tm.tv
        self.tm.tv = lambda i: {**orig(i), "status": "Ended"}
        self.lib.sync()
        self.assertEqual(self.store.title_by_tmdb("series", 22)["wanted"], 0)
        self.assertEqual(self.store.q("SELECT id FROM episodes WHERE wanted=1"), [])

    def test_follow_disabled_and_user_choice_kept(self):
        self.show()
        self.lib.sync()
        t = self.store.title_by_tmdb("series", 22)
        self.store.update("titles", t["id"], {"wanted": 0})  # archived through the API
        self.store.x("UPDATE episodes SET wanted=0")
        self.store.update("titles", t["id"], {"refreshed_at": "2000-01-01T00:00:00+00:00"})
        self.lib.sync()
        self.assertEqual(self.store.title_by_tmdb("series", 22)["wanted"], 0)
        self.assertEqual(self.store.q("SELECT id FROM episodes WHERE wanted=1"), [])

    def test_new_episode_after_refresh_is_wanted(self):
        self.show()
        self.lib.sync()
        t = self.store.title_by_tmdb("series", 22)
        self.store.update("titles", t["id"], {"refreshed_at": "2000-01-01T00:00:00+00:00"})
        SEASONS[2].append({"episode_number": 3, "name": "E", "air_date": "2099-02-01"})
        self.addCleanup(SEASONS[2].pop)
        self.lib.sync()
        e = self.store.one("SELECT * FROM episodes WHERE season=2 AND episode=3")
        self.assertEqual(e["wanted"], 1)

    def test_replaced_path_marks_old_deleted(self):
        p1 = self.movie()
        self.lib.sync()
        p2 = self.touch("movies/Film (1999)/Film.1999.VOSTFR.mkv")
        os.remove(p1)
        self.jf.mv[0]["path"] = "/media/movies/Film (1999)/Film.1999.VOSTFR.mkv"
        self.lib.sync()
        rows = {r["path"]: r["state"] for r in self.store.q("SELECT path, state FROM files")}
        self.assertEqual(rows, {p1: "deleted", p2: "current"})

    def test_outside_library_never_touched(self):
        p = self.movie()
        self.lib.sync()
        os.remove(p)  # moved to the archive disk
        self.jf.mv[0]["path"] = "/archives/Film (1999)/Film.1999.MULTi.mkv"
        self.pr.paths.clear()
        c = self.lib.sync()
        self.assertEqual((c["outside"], c["archived"], c["deleted"], self.pr.paths), (1, 1, 0, []))
        self.assertEqual(self.store.q("SELECT state FROM files")[0]["state"], "archived")
        self.assertNotIn("archives", self.store.title_by_tmdb("movie", 11)["folder"])

    def test_first_seen_archived_is_had(self):
        # archived before grab ever saw it (Jellyboost's mover): an unmeasured 'archived' row, the archive never read
        self.movie()
        self.jf.mv[0]["path"] = "/archives/movies/Film- Part (1999)/Film- Part (1999) Bluray-1080p.mkv"
        c = self.lib.sync()
        rows = self.store.q("SELECT state, path, streams FROM files")
        self.assertEqual((c["archived"], self.pr.paths), (1, []))
        self.assertEqual([(r["state"], r["streams"]) for r in rows], [("archived", None)])
        tid = self.store.title_by_tmdb("movie", 11)["id"]
        self.assertIsNotNone(self.store.archived_file(tid, None))
        self.assertEqual(self.lib.sync()["archived"], 0)  # once only

    def test_archived_while_its_library_copy_drains(self):
        # the mover serves the archive copy while the library one is still there: archived, not upgradable
        p = self.movie()
        self.lib.sync()
        self.jf.mv[0]["path"] = "/archives/movies/Film (1999)/" + os.path.basename(p)
        c = self.lib.sync()
        self.assertEqual((c["archived"], os.path.exists(p)), (1, True))
        self.assertEqual([r["state"] for r in self.store.q("SELECT state FROM files")], ["archived"])

    def test_a_newer_copy_next_to_the_archived_one_stays_current(self):
        p = self.movie()
        self.lib.sync()
        archived = dict(self.jf.mv[0], id="old", path="/archives/movies/Film (1999)/Film (1999) Bluray-1080p.mkv")
        self.jf.mv.append(archived)
        self.lib.sync()
        rows = {r["path"]: r["state"] for r in self.store.q("SELECT path, state FROM files")}
        self.assertEqual(rows, {p: "current", "/archives/movies/Film (1999)/Film (1999) Bluray-1080p.mkv": "archived"})
        tid = self.store.title_by_tmdb("movie", 11)["id"]
        self.assertFalse(self.lib.archived_now(tid))

    def test_strm_placeholder_is_outside(self):
        # archived titles leave a .strm stand-in under /media/archived/: the file is on the archive disk
        p = self.movie()
        self.lib.sync()
        os.remove(p)
        self.touch("archived/movies/Film (1999)/Film (1999).strm")
        self.jf.mv[0]["path"] = "/media/archived/movies/Film (1999)/Film (1999).strm"
        self.pr.paths.clear()
        c = self.lib.sync()
        self.assertEqual((c["outside"], c["archived"], c["deleted"], self.pr.paths), (1, 1, 0, []))

    def test_series_episodes_outside(self):
        self.show()
        self.lib.sync()
        e = self.jf.eps["s1"][0]
        os.remove(self.conf.library_path(e["path"]))
        e["path"] = "/archives/Show/Season 1/Show.S01E01.mkv"
        c = self.lib.sync()
        self.assertEqual((c["outside"], c["archived"], c["deleted"], c["episodes"]), (1, 1, 0, 1))
        self.assertEqual(sorted(r["state"] for r in self.store.q("SELECT state FROM files")), ["archived", "current"])

    def test_sync_title_restores_archived_file(self):
        p = self.movie()
        self.lib.sync()
        os.rename(p, p + ".away")
        self.jf.mv[0]["path"] = "/archives/Film.mkv"
        self.lib.sync()
        tid = self.store.title_by_tmdb("movie", 11)["id"]
        self.assertEqual(self.store.q("SELECT state FROM files")[0]["state"], "archived")
        os.rename(p + ".away", p)  # restored
        self.jf.mv[0]["path"] = "/media/movies/Film (1999)/Film.1999.MULTi.mkv"
        self.pr.paths.clear()
        c = self.lib.sync_title(tid)
        rows = self.store.q("SELECT state FROM files")
        self.assertEqual((len(rows), rows[0]["state"], c["restored"], self.pr.paths), (1, "current", 1, []))  # reactivated, unchanged

    def test_sync_title_series_only_that_title(self):
        self.show()
        self.movie()
        self.lib.sync()
        sid = self.store.title_by_tmdb("series", 22)["id"]
        os.remove(self.conf.library_path(self.jf.eps["s1"][1]["path"]))
        self.assertEqual(self.lib.sync_title(sid)["deleted"], 0)  # sync_title records, it does not sweep
        self.assertEqual(self.lib.sync_title(99999), self.lib._counts())

    def test_measure_file_for_importer(self):
        p = self.touch("downloads/x/Film.2000.mkv", b"abc")
        m = self.lib.measure_file(p, {"id": 1, "original_language": "french"})
        self.assertEqual((m["size"], m["scene_name"], m["duration"]), (3, "Film.2000", 3000.0))
        self.assertEqual(m["streams"], {"audio": ["french", "english"], "subs": []})
        self.assertEqual(self.store.q("SELECT id FROM files"), [])

    def test_tmdb_failure_for_new_title_skips_it(self):
        self.movie()

        def boom(i):
            raise tmdb.TmdbError("down")
        self.tm.movie = boom
        c = self.lib.sync()
        self.assertEqual((c["errors"], c["movies"]), (1, 0))


if __name__ == "__main__":
    unittest.main()


class Languages(unittest.TestCase):
    def test_a_stored_language_variant_is_renamed_and_the_tier_recomputed(self):
        from jellyboost_grab.library import Library
        from jellyboost_grab.store import Store
        store = Store(":memory:")
        tid = store.upsert_title({"kind": "movie", "tmdb_id": 1, "name": "M", "original_language": "english", "source": "library"})
        fid = store.insert("files", {"title_id": tid, "path": "/m.mkv", "state": "current", "origin": "library", "tier": 3,
                                     "streams": {"audio": ["french_canadian", "english"], "subs": ["french", "english"]}})
        from jellyboost_grab.config import Conf
        lib = Library(Conf(), store, None, None)
        self.assertEqual(lib.normalize_languages(), 1)
        f = store.get("files", fid)
        self.assertEqual((f["streams"]["audio"], f["tier"]), (["french", "english"], 1))
        self.assertEqual(lib.normalize_languages(), 0)
