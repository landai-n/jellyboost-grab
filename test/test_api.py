import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service"))

from jellyboost_grab import tiers  # noqa: E402
from jellyboost_grab import api, config, store as st  # noqa: E402

TOKEN = "s3cret"
AUTH = f"Bearer {TOKEN}"


class FakeScheduler:
    def __init__(self, store):
        self.store, self.requests, self.started = store, [], []

    def request(self, kind, tmdb_id, seasons, requested_by):
        self.requests.append((kind, tmdb_id, seasons, requested_by))
        tid = self.store.upsert_title({"kind": kind, "tmdb_id": tmdb_id, "name": f"T{tmdb_id}", "year": 2020,
                                       "wanted": 1, "source": "request", "requested_by": requested_by})
        return self.store.get("titles", tid)

    def drop_reached(self, title_id):
        self.started.append(("drop", title_id))
        return 0


class FakeSearcher:
    def __init__(self, store):
        self.store, self.calls, self.started = store, [], []

    def grab(self, search_id):
        self.started.append(search_id)
        return {"downloadId": 77, "episodeIds": []}

    def decide(self, title_id, season=None, episode=None, reason=None):
        self.calls.append((title_id, season, episode, reason))
        decision = {"candidates": [{"title": "A"}, {"title": "B"}], "pick": {"title": "A"}, "counts": {"rejected": 3}}
        sid = self.store.insert("searches", {"title_id": title_id, "season": season, "episode": episode,
                                             "at": st.now(), "reason": reason, "decision": decision,
                                             "outcome": "downloading"})
        return self.store.get("searches", sid)


class FakeDownloads:
    def __init__(self, store):
        self.store, self.removed = store, []

    def remove(self, download_id, blocklist, reason):
        self.removed.append((download_id, blocklist, reason))
        self.store.update("downloads", download_id, {"state": "removed"})


class FakeImporter:
    def __init__(self):
        self.restored = []

    def restore(self, file_id):
        self.restored.append(file_id)


class FakeLibrary:
    def __init__(self):
        self.synced = []

    def sync_title(self, title_id):
        self.synced.append(title_id)
        return {}

    def measure_file(self, path, title, episode_id):
        return {"streams": tiers.Streams(["french"], []), "tier": 2, "covers": ["french"], "duration": 60.0}


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lib = os.path.join(self.tmp.name, "library")
        os.makedirs(self.lib)
        self.conf = config.Conf(token=TOKEN, library=self.lib, library_jellyfin="/media",
                                undo_dir=os.path.join(self.lib, ".undo"))
        self.store = st.Store(":memory:")
        self.addCleanup(self.store.c.close)
        self.sched, self.searcher = FakeScheduler(self.store), FakeSearcher(self.store)
        self.dl, self.importer = FakeDownloads(self.store), FakeImporter()
        self.api = api.Api(self.conf, self.store, self.sched, self.searcher, self.dl, self.importer, FakeLibrary(),
                           jellyboost=type("J", (), {"status": lambda s: "ok"})(),
                           prowlarr=type("P", (), {"ping": lambda s: False})(), health_ttl=0)

    def call(self, method, path, body=None, auth=AUTH):
        raw = json.dumps(body).encode() if body is not None else b""
        status, data = self.api.handle(method, path, raw, auth)
        return status, data

    def ok(self, method, path, body=None):
        status, data = self.call(method, path, body)
        self.assertEqual(status, 200, data)
        return data

    def movie(self, **kw):
        row = {"kind": "movie", "tmdb_id": 100, "name": "Alpha", "year": 2020, "original_language": "english",
               "release_date": "2020-01-01", "wanted": 1, "source": "library", **kw}
        return self.store.upsert_title(row)

    def series(self, aired=("2020-01-01", "2020-01-08"), future="2999-01-01"):
        tid = self.store.upsert_title({"kind": "series", "tmdb_id": 200, "name": "Beta", "year": 2019,
                                       "original_language": "swedish", "wanted": 1, "source": "library"})
        ids = []
        for n, d in enumerate([*aired, future], 1):
            ids.append(self.store.upsert_episode(tid, 1, n, {"name": f"E{n}", "air_date": d, "wanted": 1}))
        return tid, ids

    def file(self, title_id, path, episode_id=None, tier=3, state="current", **kw):
        return self.store.insert("files", {"title_id": title_id, "episode_id": episode_id, "path": path, "size": 10,
                                           "scene_name": "Alpha.2020.MULTi-GRP", "streams": {"audio": ["english"], "subs": []},
                                           "tier": tier, "covers": ["english"], "origin": "library", "state": state,
                                           "measured_at": st.now(), **kw})


class Builders(Case):
    def test_file_summary_uses_jellyfin_path(self):
        tid = self.movie()
        fid = self.file(tid, os.path.join(self.lib, "movies/Alpha (2020)/Alpha.mkv"))
        f = api.file_summary(self.store.get("files", fid), self.conf)
        self.assertEqual(f["path"], "/media/" + "/".join(os.path.join(self.lib, "movies/Alpha (2020)/Alpha.mkv").split("/")[len(self.lib.split("/")):]))
        self.assertEqual((f["tier"], f["tierLabel"], f["state"], f["sceneName"]), (3, "T3", "current", "Alpha.2020.MULTi-GRP"))
        self.assertEqual(set(f), {"id", "path", "size", "sceneName", "streams", "tier", "tierLabel", "covers", "state", "measuredAt", "episodeId", "origin", "replacedAt"})

    def test_movie_summary(self):
        t = {"id": 1, "kind": "movie", "tmdb_id": 5, "name": "M", "wanted": 1, "source": "request",
             "release_date": "2020-05-01"}
        s = api.title_summary(t, {"files": {"n": 1, "onDisk": 0, "worst": 4}}, "2020-06-01")
        self.assertTrue(s["available"] and s["hasFile"] and s["wanted"])
        self.assertEqual((s["tier"], s["tierLabel"], s["episodes"]), (4, "T4", {"total": 1, "aired": 1, "onDisk": 1, "wanted": 1}))
        future = api.title_summary(t, {}, "2020-04-01")
        self.assertFalse(future["available"] or future["hasFile"])
        self.assertIsNone(future["tierLabel"])
        self.assertEqual(set(s), {"id", "kind", "tmdbId", "imdbId", "name", "year", "originalLanguage", "status",
                                  "releaseDate", "available", "wanted", "source", "hasFile", "tier", "tierLabel",
                                  "episodes", "searching", "downloading", "addedAt", "requestedBy",
                                  "upgradeRequested", "effectiveTier", "dubs"})

    def test_series_summary_available_needs_aired_episode(self):
        t = {"id": 1, "kind": "series", "tmdb_id": 5, "name": "S", "wanted": 0, "source": "library"}
        agg = {"eps": {"total": 3, "aired": 0, "wanted": 3}, "downloads": 2, "searching": True}
        s = api.title_summary(t, agg, "2020-01-01")
        self.assertFalse(s["available"])
        self.assertTrue(s["searching"] and s["downloading"])
        agg["eps"]["aired"] = 1
        self.assertTrue(api.title_summary(t, agg, "2020-01-01")["available"])

    def test_seasons(self):
        eps = [{"id": 1, "season": 1, "air_date": "2020-01-01", "wanted": 0}, {"id": 2, "season": 1, "air_date": "2999-01-01", "wanted": 1},
               {"id": 3, "season": 2, "air_date": None, "wanted": 0}]
        self.assertEqual(api.seasons_json(eps, {1}, "2020-06-01"), [
            {"season": 1, "wanted": True, "episodes": 2, "aired": 1, "onDisk": 1},
            {"season": 2, "wanted": False, "episodes": 1, "aired": 0, "onDisk": 0}])

    def test_download_json(self):
        d = {"id": 4, "title_id": 1, "episode_ids": [7], "purpose": "missing", "state": "downloading", "progress": 0.25,
             "size": 1000, "rate": 5, "eta": 90, "indexer": "idx", "release": {"title": "Rel"},
             "expected": {"likelyTier": 2, "likelyLabel": "T2"}}
        j = api.download_json(d)
        self.assertEqual((j["progress"], j["sizeLeft"], j["title"], j["expectedTierLabel"], j["episodeIds"]),
                         (25.0, 750, "Rel", "T2", [7]))
        self.assertEqual(api.download_json({**d, "state": "completed", "progress": 1})["sizeLeft"], 0)

    def test_search_json_merges_decision(self):
        s = {"id": 1, "title_id": 2, "season": None, "episode": None, "at": "x", "reason": "manual",
             "outcome": "nothing-better", "decision": {"candidates": [1, 2], "pick": None, "counts": {"a": 1}}}
        self.assertEqual(api.search_summary(s)["candidates"], 2)
        j = api.search_json(s)
        self.assertEqual((j["titleId"], j["outcome"], j["counts"], j["id"]), (2, "nothing-better", {"a": 1}, 1))

    def test_prior_rates(self):
        from jellyboost_grab.estimate import Prior
        ps = [Prior("GRP", "multi", None, None, {"orig": True, "fr_audio": True}),
              Prior("grp", "multi", None, None, {"orig": True, "fr_audio": False}),
              Prior("OTH", "plain", None, None, {"orig": True, "fr_audio": False})]
        out = api.prior_rates(ps)
        self.assertEqual(out[0], {"group": "GRP", "class": "multi", "n": 2, "rates": {"fr_audio": 0.5, "orig": 1.0}})
        self.assertEqual(len(api.prior_rates(ps, "oth")), 1)

    def test_sidecars(self):
        d = self.lib
        for n in ("Alpha.mkv", "Alpha.en.srt", "Alpha.fr.forced.srt", "Alpha.2.mkv", "Alpha.nfo", "Other.srt"):
            open(os.path.join(d, n), "w").close()
        self.assertEqual([os.path.basename(p) for p in api.sidecars(os.path.join(d, "Alpha.mkv"))],
                         ["Alpha.en.srt", "Alpha.fr.forced.srt"])


class Auth(Case):
    def test_token_required_except_health(self):
        self.assertEqual(self.call("GET", "/titles", auth=None)[0], 401)
        self.assertEqual(self.call("GET", "/titles", auth="Bearer nope")[0], 401)
        self.assertEqual(self.call("GET", "/titles", auth=TOKEN)[0], 401)
        self.assertEqual(self.call("GET", "/health", auth=None)[0], 200)
        self.assertEqual(self.call("GET", "/titles")[0], 200)

    def test_errors(self):
        self.assertEqual(self.call("GET", "/nope")[0], 404)
        self.assertEqual(self.call("GET", "/titles/999")[0], 404)
        self.assertEqual(self.call("DELETE", "/titles/1")[0], 405)
        status, data = self.api.handle("POST", "/titles", b"{oops", AUTH)
        self.assertEqual((status, "error" in data), (400, True))


class Calls(Case):
    def test_health(self):
        tid = self.movie()
        self.file(tid, os.path.join(self.lib, "a.mkv"))
        h = self.ok("GET", "/health")
        self.assertEqual((h["ok"], h["jellyboost"], h["prowlarr"], h["deluge"], h["titles"], h["files"],
                          h["downloadsActive"], h["dryRun"], h["degraded"]), (True, "ok", False, None, 1, 1, 0, False, []))

    def test_titles_list_and_filters(self):
        m = self.movie()
        tid, eps = self.series()
        self.file(m, os.path.join(self.lib, "a.mkv"), tier=2)
        self.file(tid, os.path.join(self.lib, "e1.mkv"), episode_id=eps[0], tier=1)
        self.file(tid, os.path.join(self.lib, "e2.mkv"), episode_id=eps[1], tier=4)
        self.store.insert("downloads", {"title_id": tid, "episode_ids": [eps[2]], "purpose": "missing", "release": {},
                                        "state": "downloading", "added_at": st.now()})
        by = {t["kind"]: t for t in self.ok("GET", "/titles")}
        self.assertEqual((by["movie"]["tier"], by["movie"]["tierLabel"], by["movie"]["available"]), (2, "T2", True))
        s = by["series"]
        self.assertEqual(s["episodes"], {"total": 3, "aired": 2, "onDisk": 2, "wanted": 3})
        self.assertEqual((s["tier"], s["downloading"], s["hasFile"], s["available"]), (4, True, True, True))
        self.assertEqual([t["kind"] for t in self.ok("GET", "/titles?kind=movie")], ["movie"])
        self.assertEqual(len(self.ok("GET", "/titles?tmdb=200")), 1)
        self.store.update("titles", m, {"wanted": 0})
        self.assertEqual([t["kind"] for t in self.ok("GET", "/titles?wanted=0")], ["movie"])
        self.assertEqual(self.call("GET", "/titles?kind=book")[0], 400)

    def test_title_detail(self):
        tid, eps = self.series()
        self.file(tid, os.path.join(self.lib, "e1.mkv"), episode_id=eps[0])
        self.store.insert("downloads", {"title_id": tid, "episode_ids": [eps[1]], "purpose": "missing", "release": {"title": "R"},
                                        "state": "downloading", "added_at": st.now()})
        self.store.insert("downloads", {"title_id": tid, "episode_ids": [], "purpose": "missing", "release": {},
                                        "state": "failed", "added_at": st.now()})
        self.store.x("INSERT INTO schedule(title_id,season,episode,next_at) VALUES(?,?,?,?)", (tid, 1, 2, "2999-01-01T00:00:00+00:00"))
        t = self.ok("GET", f"/titles/{tid}")
        self.assertEqual([e["episode"] for e in t["episodes"]], [1, 2, 3])
        self.assertEqual(t["episodes"][0]["file"]["tier"], 3)
        self.assertIsNone(t["episodes"][1]["file"])
        self.assertEqual(t["seasons"], [{"season": 1, "wanted": True, "episodes": 3, "aired": 2, "onDisk": 1}])
        self.assertEqual([d["title"] for d in t["downloads"]], ["R"])
        self.assertEqual((t["schedule"][0]["episode"], t["schedule"][0]["attempts"]), (2, 0))
        self.assertFalse(t["searching"])

    def test_post_titles(self):
        t = self.ok("POST", "/titles", {"kind": "series", "tmdbId": 321, "seasons": [1, 2], "follow": False, "requestedBy": "bob"})
        self.assertEqual(self.sched.requests, [("series", 321, [1, 2], "bob")])
        self.assertEqual((t["name"], t["wanted"], t["source"]), ("T321", False, "request"))
        self.assertEqual(self.call("POST", "/titles", {"kind": "book", "tmdbId": 1})[0], 400)
        self.assertEqual(self.call("POST", "/titles", {"kind": "movie", "tmdbId": "x"})[0], 400)

    def test_patch(self):
        tid, eps = self.series()
        t = self.ok("PATCH", f"/titles/{tid}", {"wanted": False})
        self.assertFalse(t["wanted"])
        self.assertTrue(all(not e["wanted"] for e in t["episodes"]))
        t = self.ok("PATCH", f"/titles/{tid}", {"seasons": {"1": True}, "follow": True})
        self.assertTrue(t["wanted"] and all(e["wanted"] for e in t["episodes"]))
        due = self.store.q("SELECT * FROM schedule WHERE title_id=?", (tid,))
        self.assertEqual(len(due), 3)
        t = self.ok("PATCH", f"/titles/{tid}", {"episodes": {str(eps[1]): False}})
        self.assertEqual([e["wanted"] for e in t["episodes"]], [True, False, True])
        self.assertEqual(self.call("PATCH", f"/titles/{tid}", {"episodes": {"99999": True}})[0], 404)
        self.assertEqual(self.call("PATCH", f"/titles/{tid}", {"bogus": 1})[0], 400)

    def test_dub_mark(self):
        m = self.store.upsert_title({"kind": "movie", "tmdb_id": 41, "name": "M", "original_language": "english",
                                     "wanted": 1, "source": "library"})
        self.assertEqual(self.ok("GET", f"/titles/{m}")["dubs"],
                         [{"language": "french", "value": "unknown", "mark": None, "seen": None}])
        t = self.ok("POST", f"/titles/{m}/dub", {"language": "fr", "mark": "none"})
        self.assertEqual(t["dubs"][0]["value"], "none")
        self.assertIn(("drop", m), self.sched.started)
        self.assertEqual(self.ok("POST", f"/titles/{m}/french-dub", {"mark": None})["dubs"][0]["mark"], None)  # 1.5.5
        self.assertEqual(self.call("POST", f"/titles/{m}/dub", {"language": "french", "mark": "maybe"})[0], 400)
        self.assertEqual(self.call("POST", f"/titles/{m}/dub", {"language": "german", "mark": "none"})[0], 400)

    def test_patch_movie(self):
        m = self.movie(wanted=0)
        self.assertTrue(self.ok("PATCH", f"/titles/{m}", {"wanted": True})["wanted"])
        self.assertEqual(self.store.one("SELECT season FROM schedule WHERE title_id=?", (m,))["season"], st.MOVIE)

    def test_search(self):
        tid, eps = self.series()
        s = self.ok("POST", f"/titles/{tid}/search", {"season": 1, "episode": 2})
        self.assertEqual(self.searcher.calls, [(tid, 1, 2, "manual")])
        self.assertIn("downloadId", s)
        self.assertIsNone(s["downloadId"])
        self.assertEqual(s["pick"], {"title": "A"})
        s = self.ok("POST", f"/titles/{tid}/search", {"season": 1, "episode": 2, "download": True})
        self.assertEqual((s["downloadId"], self.searcher.started), (77, [s["id"]]))
        self.assertEqual(self.call("POST", f"/titles/{tid}/search", {"episode": 2})[0], 400)
        self.assertEqual(self.ok("GET", f"/searches/{s['id']}")["candidates"][0], {"title": "A"})
        self.assertEqual(len(self.ok("GET", f"/searches?titleId={tid}")), 2)
        self.assertEqual(self.ok("GET", f"/searches?titleId={tid}&plans=1"), [])
        planned = self.store.insert("searches", {"title_id": tid, "season": 1, "episode": 2, "at": st.now(), "outcome": "picked",
                                                 "decision": {"plan": {"likelyLabel": "T1", "gain": 2.0, "carriedOut": False,
                                                                       "base": {"title": "B"},
                                                                       "donors": [{"title": "D", "tracks": ["fr_audio"]}]}}})
        got = self.ok("GET", "/searches?plans=1")
        self.assertEqual([(g["id"], g["plan"]["donors"]) for g in got], [(planned, [{"title": "D", "tracks": ["fr_audio"]}])])
        self.assertIsNone(self.ok("GET", f"/searches/{s['id']}")["downloadId"])
        base = {"title_id": tid, "episode_ids": [], "purpose": "missing", "release": {"title": "R"}, "state": "downloading",
                "added_at": st.now(), "search_id": s["id"]}
        self.store.insert("downloads", base)
        newest = self.store.insert("downloads", base)
        self.assertEqual(self.ok("GET", f"/searches/{s['id']}")["downloadId"], newest)
        self.assertEqual(self.call("GET", "/searches/999")[0], 404)

    def test_search_dry_run_never_downloads(self):
        self.conf.dry_run = True
        m = self.movie()
        s = self.ok("POST", f"/titles/{m}/search", {"download": True})
        self.assertTrue(s["dryRun"])
        self.assertEqual(self.searcher.started, [])

    def test_files_listing_and_lookup(self):
        m = self.movie()
        p = os.path.join(self.lib, "movies/Alpha (2020)/Alpha.mkv")
        cur = self.file(m, p)
        self.file(m, os.path.join(self.lib, "old.mkv"), state="replaced")
        self.file(m, os.path.join(self.lib, "gone.mkv"), state="deleted")
        self.assertEqual([f["state"] for f in self.ok("GET", f"/titles/{m}/files")], ["current", "replaced"])
        jf = "/media/movies/Alpha (2020)/Alpha.mkv"
        out = self.ok("POST", "/lookup", {"paths": [jf, "/media/nowhere.mkv"]})
        self.assertEqual((out[0]["fileId"], out[0]["titleId"], out[0]["tierLabel"], out[0]["path"]), (cur, m, "T3", jf))
        self.assertEqual((out[1]["fileId"], out[1]["path"]), (None, "/media/nowhere.mkv"))
        self.assertEqual(self.call("POST", "/lookup", {"paths": "x"})[0], 400)

    def test_delete_file_removes_sidecars_and_unwants(self):
        tid, eps = self.series()
        folder = os.path.join(self.lib, "series/Beta/Season 1")
        os.makedirs(folder)
        for n in ("E1.mkv", "E1.en.srt", "E2.mkv"):
            open(os.path.join(folder, n), "w").close()
        fid = self.file(tid, os.path.join(folder, "E1.mkv"), episode_id=eps[0])
        out = self.ok("DELETE", f"/files/{fid}")
        self.assertEqual(sorted(os.listdir(folder)), ["E2.mkv"])
        self.assertEqual(len(out["removed"]), 2)
        self.assertEqual(self.store.get("files", fid)["state"], "deleted")
        self.assertEqual(self.store.get("episodes", eps[0])["wanted"], 0)
        self.assertEqual(self.store.get("episodes", eps[1])["wanted"], 1)
        self.assertEqual(self.store.events()[-1]["kind"], "deleted")
        self.assertEqual(self.call("DELETE", f"/files/{fid}")[0], 409)

    def test_delete_keep_only_forgets(self):
        m = self.movie()
        p = os.path.join(self.lib, "a.mkv")
        open(p, "w").close()
        fid = self.file(m, p)
        self.ok("DELETE", f"/files/{fid}?keep=1")
        self.assertTrue(os.path.exists(p))
        self.assertEqual(self.store.get("titles", m)["wanted"], 0)

    def test_delete_refuses_dry_run_and_outside_library(self):
        m = self.movie()
        p = os.path.join(self.lib, "a.mkv")
        open(p, "w").close()
        fid = self.file(m, p)
        self.conf.dry_run = True
        self.assertEqual(self.call("DELETE", f"/files/{fid}")[0], 409)
        self.conf.dry_run = False
        outside = os.path.join(self.tmp.name, "outside.mkv")
        open(outside, "w").close()
        fid2 = self.file(m, outside, state="current")
        self.assertEqual(self.call("DELETE", f"/files/{fid2}")[0], 409)
        self.assertTrue(os.path.exists(outside) and os.path.exists(p))

    def test_delete_replaced_file_removes_undo_copy(self):
        m = self.movie()
        undo = os.path.join(self.conf.undo_dir, "old.mkv")
        os.makedirs(self.conf.undo_dir)
        open(undo, "w").close()
        fid = self.file(m, os.path.join(self.lib, "a.mkv"), state="replaced", undo_path=undo)
        self.ok("DELETE", f"/files/{fid}")
        self.assertFalse(os.path.exists(undo))
        self.assertEqual(self.store.get("titles", m)["wanted"], 1)

    def test_restore(self):
        m = self.movie()
        self.assertEqual(self.call("POST", "/files/999/restore")[0], 404)
        cur = self.file(m, os.path.join(self.lib, "a.mkv"))
        self.assertEqual(self.call("POST", f"/files/{cur}/restore")[0], 409)
        undo = os.path.join(self.lib, "undo.mkv")
        fid = self.file(m, os.path.join(self.lib, "b.mkv"), state="replaced", undo_path=undo)
        self.assertEqual(self.call("POST", f"/files/{fid}/restore")[0], 409)  # undo copy gone
        open(undo, "w").close()
        self.ok("POST", f"/files/{fid}/restore")
        self.assertEqual(self.importer.restored, [fid])

    def test_rescan(self):
        m = self.movie()
        here, gone = os.path.join(self.lib, "a.mkv"), os.path.join(self.lib, "b.mkv")
        open(here, "w").close()
        f1, f2 = self.file(m, here, tier=5), self.file(m, gone)
        out = self.ok("POST", f"/titles/{m}/rescan")
        self.assertEqual(self.api.library.synced, [m])  # the title is re-read from Jellyboost first
        self.assertEqual((out["measured"], out["missing"]), (1, 1))
        row = self.store.get("files", f1)
        self.assertEqual((row["tier"], row["streams"]), (2, {"audio": ["french"], "subs": []}))
        self.assertEqual(self.store.get("files", f2)["state"], "deleted")

    def test_downloads(self):
        tid = self.movie()
        base = {"title_id": tid, "episode_ids": [], "purpose": "upgrade", "release": {"title": "R"}, "added_at": st.now()}
        a = self.store.insert("downloads", {**base, "state": "downloading", "progress": 0.5, "size": 100})
        self.store.insert("downloads", {**base, "state": "imported"})
        self.assertEqual([d["id"] for d in self.ok("GET", "/downloads")], [a])
        self.assertEqual(len(self.ok("GET", "/downloads?state=all")), 2)
        self.assertEqual(len(self.ok("GET", f"/downloads?state=all&titleId={tid + 1}")), 0)
        self.assertEqual(self.call("GET", "/downloads?state=x")[0], 400)
        d = self.ok("DELETE", f"/downloads/{a}?blocklist=1")
        self.assertEqual((self.dl.removed, d["state"]), ([(a, True, "removed through the API")], "removed"))
        self.assertEqual(self.call("DELETE", f"/downloads/{a}")[0], 409)
        self.assertEqual(self.call("DELETE", "/downloads/999")[0], 404)

    def test_events_reliability_priors(self):
        m = self.movie()
        for k in ("added", "searched", "grabbed"):
            self.store.event(k, m)
        ev = self.ok("GET", "/events?after=1&limit=1")
        self.assertEqual([(e["kind"], e["titleId"]) for e in ev], [("searched", m)])
        self.assertEqual([e["kind"] for e in self.ok("GET", "/events?latest=2")], ["searched", "grabbed"])
        self.store.bump("group:GRP", grabbed=2)
        self.store.bump("indexer:Idx", failed=1)
        self.assertEqual(list(self.ok("GET", "/reliability")), ["group:grp", "indexer:idx"])
        self.assertEqual(self.ok("GET", "/reliability?kind=group")["group:grp"]["grabbed"], 2)
        self.assertEqual(self.call("GET", "/reliability?kind=x")[0], 400)
        self.file(m, os.path.join(self.lib, "a.mkv"))
        pr = self.ok("GET", "/priors")
        self.assertEqual((pr[0]["group"], pr[0]["n"]), ("GRP", 1))
        self.assertEqual(self.ok("GET", "/priors?group=zzz"), [])


class OverHttp(Case):
    def test_server_round_trip(self):
        server = api.serve(self.api, "127.0.0.1", 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def get(path, token=None, method="GET", body=None):
            req = urllib.request.Request(base + path, method=method, data=body)
            if token:
                req.add_header("Authorization", f"Bearer {token}")
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        self.assertTrue(get("/health")[1]["ok"])
        self.assertEqual(get("/titles"), (401, {"error": "missing or wrong bearer token"}))
        self.assertEqual(get("/titles", TOKEN), (200, []))
        status, data = get("/titles", TOKEN, "POST", json.dumps({"kind": "movie", "tmdbId": 9}).encode())
        self.assertEqual((status, data["name"]), (200, "T9"))


if __name__ == "__main__":
    unittest.main()
