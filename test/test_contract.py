"""The contract fixtures (contract/*.json), checked both ways.

grab-*.json      the real Api, run with fakes, answers each request with the fixture's shape.
jellyboost-*.json the real jellyboost.py client sends the fixture's request to a local server and parses its response.

Shape: the same keys and the same JSON types, recursively. A list matches when each of its elements matches
some element of the fixture's list (an empty fixture list matches any list). A null, in the fixture or in the
response, matches any type (a field that is sometimes absent). A fixture value "*" matches anything.
Other values may differ. `python3 test/test_contract.py --write` regenerates the grab-* fixtures from the scenarios.
"""
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "service"))
sys.path.insert(0, HERE)

import test_api  # noqa: E402
import test_search  # noqa: E402
from jellyboost_grab import api, config, jellyboost, store as st  # noqa: E402
from jellyboost_grab.downloads import Downloads  # noqa: E402
from jellyboost_grab.scheduler import Scheduler  # noqa: E402
from jellyboost_grab.search import Searcher  # noqa: E402

CONTRACT = os.path.join(HERE, "..", "contract")
TOKEN = test_api.TOKEN
NOW = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)
BYOR = "Beta.S01.MULTi.1080p.WEB.EAC3.5.1.AV1-BYOR"
GRACE = "Beta S01E01 1080p WEB h264-GRACE"


# ---------------------------------------------------------------- shape matching
def _kind(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, (int, float)):
        return "number"
    return {str: "string", list: "array", dict: "object"}[type(v)]


def mismatch(want, got, path="$"):
    """The first difference between a fixture value and a real one, or None."""
    if want == "*" or want is None or got is None:
        return None
    if _kind(want) != _kind(got):
        return f"{path}: expected {_kind(want)}, got {_kind(got)} ({json.dumps(got)[:80]})"
    if isinstance(want, dict):
        if set(want) != set(got):
            return f"{path}: keys differ, missing {sorted(set(want) - set(got))}, extra {sorted(set(got) - set(want))}"
        for k in want:
            m = mismatch(want[k], got[k], f"{path}.{k}")
            if m:
                return m
    if isinstance(want, list) and want:
        for i, item in enumerate(got):
            misses = [mismatch(w, item, f"{path}[{i}]") for w in want]
            if all(misses):
                return misses[0]
    return None


def load(name):
    with open(os.path.join(CONTRACT, name), encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- the world the grab scenarios run in
class FakeDeluge:
    def torrents(self):
        return {"c" * 40: {"state": "Seeding", "ratio": 0.42, "seeding_time": 30 * 3600, "total_wanted": 14 * test_search.GB,
                           "total_uploaded": 6 * test_search.GB, "label": "jellyboost-grab"}}

    def queue(self):
        return {"max_active_seeding": 145, "max_active_limit": 250}

    def free_space(self, path):
        return 737 * 10 ** 9


class FakeDownloads:
    SEEDING_STATES = Downloads.SEEDING_STATES

    def __init__(self, store, conf):
        self.store, self.removed, self.conf, self.deluge = store, [], conf, FakeDeluge()

    def minimum_met(self, t):
        return Downloads.minimum_met(self, t)

    def stop_seeding(self, download_id):
        self.store.kv_put(f"dl:{download_id}:cleaned", "1")

    def start(self, title, episode_ids, candidate, purpose, search_id):
        raise AssertionError("a contract scenario started a download")

    def probe_header(self, candidate, title):
        return None

    def remove(self, download_id, blocklist, reason):
        self.store.update("downloads", download_id, {"state": "removed"})


class FakeTmdb:
    def movie(self, tmdb_id):
        return {"tmdb_id": tmdb_id, "imdb_id": "tt0000300", "name": "Gamma", "original_name": "Gamma",
                "original_language": "english", "year": 2026, "names": ["Gamma"], "status": "Released",
                "release_date": "2026-03-01", "runtime": 100}


SCENARIOS: dict[str, "callable"] = {}


def scenario(fn):
    SCENARIOS[fn.__name__.removeprefix("s_").replace("_", "-")] = fn
    return fn


class World(test_api.Case):
    """test_api's world, with a real Searcher and Scheduler, and a realistic data set."""

    def setUp(self):
        super().setUp()
        self.conf.library_jellyfin = "/media"
        self.conf.nfo_reads = self.conf.probe_reads = False
        results = [test_search.result(BYOR, "PrivateTracker", 32, 14 * test_search.GB, hash_="b" * 40),
                   test_search.result(GRACE, "PublicTracker", 5, 900 * test_search.MB, hash_="a" * 40)]
        self.dl = FakeDownloads(self.store, self.conf)
        self.searcher = Searcher(self.conf, self.store, test_search.FakeProwlarr(results), None, self.dl,
                                 fetch_torrent=lambda r: None, clock=lambda: NOW, fetch_page=test_search.no_network)
        self.sched = Scheduler(self.conf, self.store, self.searcher, self.dl, self.importer, self.api.library,
                               tmdb=FakeTmdb(), clock=lambda: NOW)
        self.api = api.Api(self.conf, self.store, self.sched, self.searcher, self.dl, self.importer, self.api.library,
                           jellyboost=type("J", (), {"status": lambda s: "ok"})(),
                           prowlarr=type("P", (), {"ping": lambda s: True})(),
                           deluge=type("D", (), {"connected": lambda s: True})(), health_ttl=0)
        lib = self.lib
        self.movie_id = self.movie(imdb_id="tt0000100", status="Released")
        self.alpha = os.path.join(lib, "movies/Alpha (2020)/Alpha.2020.1080p.WEB-GRP.mkv")
        self.old = os.path.join(lib, ".undo/Alpha.2020.720p.mkv")
        for p in (self.alpha, self.old):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, "wb").write(b"x" * 10)
        self.file_id = self.file(self.movie_id, self.alpha, tier=3)
        self.replaced_id = self.file(self.movie_id, os.path.join(lib, "movies/Alpha (2020)/Alpha.2020.720p.mkv"),
                                     tier=5, state="replaced", undo_path=self.old)
        self.series_id, self.eps = self.series()
        self.episode_file = self.file(self.series_id, os.path.join(lib, "series/Beta/Season 01/Beta.S01E01.mkv"),
                                      episode_id=self.eps[0], tier=2)
        self.store.update("titles", self.series_id, {"name": "Beta", "names": ["Beta"]})
        self.store.update("episodes", self.eps[1], {"wanted": 1})
        self.search_row = self.searcher.decide(self.series_id, season=1, episode=2, reason="manual")
        self.dl_id = self.store.insert("downloads", {
            "title_id": self.series_id, "episode_ids": [self.eps[1]], "purpose": "missing", "indexer": "PrivateTracker",
            "release": {"title": GRACE}, "state": "downloading", "progress": 0.425, "size": 900 * 1024 * 1024,
            "rate": 2_000_000, "eta": 300, "expected": {"likelyTier": 2, "likelyLabel": "T2"},
            "search_id": self.search_row["id"], "added_at": st.now()})
        self.done_id = self.store.insert("downloads", {
            "title_id": self.series_id, "episode_ids": [self.eps[0]], "purpose": "missing", "indexer": "PrivateTracker",
            "release": {"title": BYOR}, "state": "imported", "info_hash": "c" * 40, "size": 14 * test_search.GB,
            "added_at": st.now()})
        self.store.bump("group:BYOR", grabbed=2, imported=1)
        self.store.bump("indexer:PrivateTracker", grabbed=2)
        self.store.event("searched", self.series_id, self.eps[1], outcome="picked")

    def request_for(self, name):
        return SCENARIOS[name](self)


@scenario
def s_health(w):
    return "GET", "/health", None, False


@scenario
def s_titles(w):
    return "GET", "/titles", None, True


@scenario
def s_title(w):
    return "GET", f"/titles/{w.series_id}", None, True


@scenario
def s_title_create(w):
    return "POST", "/titles", {"kind": "movie", "tmdbId": 300, "requestedBy": "alice"}, True


@scenario
def s_title_patch(w):
    return "PATCH", f"/titles/{w.series_id}", {"wanted": False}, True


@scenario
def s_title_search(w):
    return "POST", f"/titles/{w.series_id}/search", {"season": 1, "episode": 1, "download": False}, True


@scenario
def s_search(w):
    return "GET", f"/searches/{w.search_row['id']}", None, True


@scenario
def s_searches(w):
    return "GET", f"/searches?titleId={w.series_id}", None, True


@scenario
def s_title_files(w):
    return "GET", f"/titles/{w.movie_id}/files", None, True


@scenario
def s_file_delete(w):
    return "DELETE", f"/files/{w.replaced_id}", None, True


@scenario
def s_file_restore(w):
    return "POST", f"/files/{w.replaced_id}/restore", None, True


@scenario
def s_title_rescan(w):
    return "POST", f"/titles/{w.movie_id}/rescan", None, True


@scenario
def s_lookup(w):
    return "POST", "/lookup", {"paths": ["/media/movies/Alpha (2020)/Alpha.2020.1080p.WEB-GRP.mkv",
                                         "/media/movies/Nowhere/Nowhere.mkv"]}, True


@scenario
def s_downloads(w):
    return "GET", "/downloads", None, True


@scenario
def s_download_delete(w):
    return "DELETE", f"/downloads/{w.dl_id}?blocklist=1", None, True


@scenario
def s_events(w):
    return "GET", "/events?after=0&limit=50", None, True


@scenario
def s_reliability(w):
    return "GET", "/reliability?kind=group", None, True


@scenario
def s_priors(w):
    return "GET", "/priors", None, True


@scenario
def s_settings(w):
    return "GET", "/settings", None, True


@scenario
def s_settings_patch(w):
    return "PATCH", "/settings", {"autoUpgrade": True, "maxDownloads": 4}, True


@scenario
def s_settings_preview(w):
    return "POST", "/settings/preview", {"dubLanguages": "french, spanish", "subLanguages": "english, french"}, True


@scenario
def s_seeding(w):
    return "GET", "/seeding", None, True


@scenario
def s_seeding_stop(w):
    return "DELETE", f"/seeding/{w.done_id}", None, True


@scenario
def s_wanted(w):
    return "GET", "/wanted", None, True


@scenario
def s_title_stop(w):
    return "POST", f"/titles/{w.series_id}/stop", {"season": 1}, True


@scenario
def s_title_dub(w):
    return "POST", f"/titles/{w.movie_id}/dub", {"language": "french", "mark": "none"}, True


@scenario
def s_title_french_dub(w):
    return "POST", f"/titles/{w.movie_id}/french-dub", {"mark": "none"}, True


@scenario
def s_title_upgrade(w):
    return "POST", f"/titles/{w.movie_id}/upgrade", {}, True


@scenario
def s_title_upgrade_cancel(w):
    w.sched.ask_upgrade(w.movie_id)
    return "DELETE", f"/titles/{w.movie_id}/upgrade", None, True


@scenario
def s_error_unauthorized(w):
    return "GET", "/titles", None, False


@scenario
def s_error_not_found(w):
    return "GET", "/titles/9999", None, True


def run(world, name):
    method, path, body, auth = world.request_for(name)
    raw = json.dumps(body).encode() if body is not None else b""
    status, data = world.api.handle(method, path, raw, test_api.AUTH if auth else None)
    request = {"method": method, "path": path, **({"body": body} if body is not None else {}),
               "auth": "bearer" if auth else "none"}
    return request, status, json.loads(json.dumps(data))


# ---------------------------------------------------------------- tests
class FixtureShape(unittest.TestCase):
    def test_every_fixture_is_request_and_response(self):
        names = [n for n in os.listdir(CONTRACT) if n.endswith(".json")]
        self.assertTrue(names)
        for n in names:
            fx = load(n)
            self.assertIn(fx["request"]["method"], ("GET", "POST", "PATCH", "DELETE"), n)
            self.assertTrue(fx["request"]["path"].startswith("/"), n)
            self.assertIsInstance(fx["response"]["status"], int, n)
            self.assertIn("body", fx["response"], n)


class GrabContract(World):
    def test_every_route_has_a_fixture(self):
        covered = set()
        for name in SCENARIOS:
            method, path, _, _ = self.request_for(name)
            for m, pattern, _fn in self.api.routes:
                if m == method and pattern.match(urlsplit(path).path):
                    covered.add((m, pattern.pattern))
        every = {(m, p.pattern) for m, p, _ in self.api.routes}
        self.assertEqual(every - covered, set())
        for name in SCENARIOS:
            self.assertTrue(os.path.exists(os.path.join(CONTRACT, f"grab-{name}.json")), name)


def _grab_test(name):
    def test(self):
        fixture = load(f"grab-{name}.json")
        request, status, data = run(self, name)
        self.assertEqual(fixture["request"], request, "the fixture's request is not the one the scenario sends")
        self.assertEqual(fixture["response"]["status"], status, data)
        self.assertIsNone(mismatch(fixture["response"]["body"], data))
    return test


for _name in SCENARIOS:
    setattr(GrabContract, "test_" + _name.replace("-", "_"), _grab_test(_name))


class FixtureServer:
    """Answers the jellyboost-* fixtures over real HTTP and records what the client sent."""

    def __init__(self):
        fixtures = [load(n) for n in sorted(os.listdir(CONTRACT)) if n.startswith("jellyboost-")]
        outer = self
        self.seen = []

        class H(BaseHTTPRequestHandler):
            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                outer.seen.append((self.command, self.path, dict(self.headers), body))
                for f in fixtures:
                    r = f["request"]
                    wrong = r["headers"]["X-Jellyboost-Token"] != "<token>"
                    if (r["method"] == self.command and _same_url(r["path"], self.path)
                            and wrong == (self.headers.get("X-Jellyboost-Token") != "tok-123")):
                        raw = b"" if f["response"]["body"] is None else json.dumps(f["response"]["body"]).encode()
                        self.send_response(f["response"]["status"])
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                self.send_response(500)
                self.end_headers()

            do_GET = do_POST = _do

            def log_message(self, *a):
                pass
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _same_url(a, b):
    ua, ub = urlsplit(a), urlsplit(b)
    return ua.path == ub.path and sorted(parse_qsl(ua.query)) == sorted(parse_qsl(ub.query))


class JellyboostContract(unittest.TestCase):
    def setUp(self):
        self.srv = FixtureServer()
        self.addCleanup(self.srv.close)
        self.jb = jellyboost.Jellyboost(self.srv.url, "tok-123")

    def check(self, name):
        """The request the client just sent equals the fixture's, apart from the token."""
        fx = load(f"jellyboost-{name}.json")
        method, path, headers, body = self.srv.seen[-1]
        self.assertEqual((method, body), (fx["request"]["method"], fx["request"].get("body")))
        self.assertTrue(_same_url(fx["request"]["path"], path), path)
        self.assertEqual(headers["X-Jellyboost-Service"], fx["request"]["headers"]["X-Jellyboost-Service"])
        self.assertEqual(headers["X-Jellyboost-Token"], "tok-123")
        self.assertEqual(fx["request"]["headers"]["X-Jellyboost-Token"], "<token>")
        self.assertNotIn("Authorization", headers)
        return fx

    def test_every_endpoint_has_a_fixture(self):
        names = {n for n in os.listdir(CONTRACT) if n.startswith("jellyboost-")}
        for n in ("library-movie", "library-series", "library-episode", "scan", "languages", "tmdb", "ping", "error-401"):
            self.assertIn(f"jellyboost-{n}.json", names)

    def test_library_movies(self):
        items = self.jb.movies()
        fx = self.check("library-movie")
        self.assertEqual(len(items), len(fx["response"]["body"]["items"]))
        m = items[0]
        self.assertEqual((m["id"], m["tmdb_id"], m["year"], m["path"].startswith("/media/")), ("a1b2c3", 603, 1999, True))
        self.assertEqual(m["original_title"], "The Matrix")

    def test_library_series_and_episodes(self):
        s = self.jb.series()
        self.check("library-series")
        self.assertEqual((s[0]["tmdb_id"], s[0]["tvdb_id"], s[0]["season"]), (1399, "121361", None))
        e = self.jb.episodes("5d1e")
        fx = self.check("library-episode")
        self.assertEqual(len(e), len(fx["response"]["body"]["items"]))
        self.assertEqual((e[0]["series_id"], e[0]["season"], e[0]["episode"], e[0]["tmdb_id"]), ("5d1e", 1, 2, None))

    def test_scan(self):
        self.jb.refresh(["/media/series/Beta/Season 1"])
        fx = self.check("scan")
        self.assertEqual(fx["response"]["status"], 204)

    def test_languages(self):
        got = self.jb.languages()
        fx = self.check("languages")
        self.assertIsNone(mismatch(fx["response"]["body"], got))
        self.assertEqual(got["household"], ["fr", "en"])

    def test_tmdb(self):
        self.assertEqual(self.jb.tmdb_key(), "0123456789abcdef0123456789abcdef")
        self.check("tmdb")

    def test_ping(self):
        self.assertTrue(self.jb.ping())
        self.check("ping")
        self.assertEqual(self.jb.version, "10.11.11-jb.1")

    def test_error_401(self):
        fx = load("jellyboost-error-401.json")
        self.assertEqual((fx["response"]["status"], list(fx["response"]["body"])), (401, ["error"]))
        with self.assertRaises(jellyboost.JellyboostError) as cm:
            jellyboost.Jellyboost(self.srv.url, "wrong").movies()
        self.assertEqual(cm.exception.status, 401)
        self.assertIn(fx["response"]["body"]["error"], str(cm.exception))
        self.assertFalse(jellyboost.Jellyboost(self.srv.url, "wrong").ping())


def write_fixtures():
    for name in SCENARIOS:
        w = World("setUp")
        w.setUp()
        try:
            request, status, data = run(w, name)
        finally:
            w.tmp.cleanup()
            w.store.c.close()
        path = os.path.join(CONTRACT, f"grab-{name}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"request": request, "response": {"status": status, "body": data}}, f, indent=2, ensure_ascii=False)
            f.write("\n")
        print("wrote", path)


if __name__ == "__main__":
    if "--write" in sys.argv:
        write_fixtures()
    else:
        unittest.main()
