import io
import json
import os
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service"))

from jellyboost_grab import config, subtitles, tiers  # noqa: E402
from jellyboost_grab.deluge import ClientError  # noqa: E402

from test_search import add_file, make_store, result, searcher, GB  # noqa: E402

SEARCH = {"data": [
    {"attributes": {"language": "id", "release": "Other.Release.2014.720p", "download_count": 900,
                    "files": [{"file_id": 11, "file_name": "other.srt"}]}},
    {"attributes": {"language": "id", "release": "A.Couple.of.Lies.S01E01.1080p.WEB.h264-GRACE", "download_count": 10,
                    "files": [{"file_id": 22}]}},
    {"attributes": {"language": "id", "release": "x", "moviehash_match": True, "files": [{"file_id": 33}]}},
    {"attributes": {"language": "id", "release": "y", "machine_translated": True, "files": [{"file_id": 44}]}},
    {"attributes": {"language": "en", "release": "z", "files": [{"file_id": 55}]}},
    {"attributes": {"language": "id", "release": "w", "foreign_parts_only": True, "files": [{"file_id": 66}]}},
]}


class FakeApi:
    """api.opensubtitles.com: search, login, download; records the calls (never the network)."""

    def __init__(self, search=SEARCH, download=None):
        self.search, self.download, self.calls = search, download, []

    def __call__(self, method, url, headers, body=None, timeout=60):
        self.calls.append((method, url, headers, body))
        if url.endswith("/login"):
            return json.dumps({"token": "t0ken", "base_url": "vip-api.opensubtitles.com"}).encode()
        if "/subtitles?" in url:
            return json.dumps(self.search).encode()
        if url.endswith("/download"):
            if isinstance(self.download, Exception):
                raise self.download
            return json.dumps({"link": f"https://dl/{body['file_id']}.srt"}).encode()
        if url.startswith("https://dl/"):
            return b"1\n00:00:01,000 --> 00:00:02,000\nHalo\n"
        raise AssertionError(url)


class Client(unittest.TestCase):
    def test_language_codes(self):
        self.assertEqual((subtitles.lang2("indonesian"), subtitles.lang2("french"), subtitles.lang2("English")), ("id", "fr", "en"))

    def test_file_hash(self):
        with tempfile.NamedTemporaryFile() as f:
            f.write(b"\x01" * 200_000)
            f.flush()
            self.assertEqual(len(subtitles.file_hash(f.name)), 16)
        self.assertIsNone(subtitles.file_hash("/nowhere.mkv"))

    def test_search_keeps_human_full_subtitles_in_the_language(self):
        api = FakeApi()
        got = subtitles.OpenSubtitles("k3y", http=api).search({"kind": "movie", "tmdb_id": 603}, "id", "abc")
        self.assertEqual([c["fileId"] for c in got], [11, 22, 33, 44])
        self.assertIn("moviehash=abc", api.calls[0][1])
        self.assertEqual(api.calls[0][2]["Api-Key"], "k3y")

    def test_rank_puts_this_file_s_subtitle_first_and_never_a_machine_one(self):
        cands = subtitles.OpenSubtitles("k", http=FakeApi()).search({"kind": "movie", "tmdb_id": 1}, "id", None)
        ranked = subtitles.rank(cands, "A.Couple.of.Lies.S01E01.1080p.WEB.h264-GRACE", skip={"opensubtitles:22"})
        self.assertEqual([c["fileId"] for c in ranked], [33, 11])

    def test_download_logs_in_and_uses_the_account_s_server(self):
        api = FakeApi()
        os_ = subtitles.OpenSubtitles("k", "me", "pw", http=api)
        data, ext = os_.fetch({"fileId": 22})
        self.assertTrue(data.startswith(b"1\n") and ext == "srt")
        download = next(c for c in api.calls if c[1].endswith("/download"))
        self.assertEqual(download[1], "https://vip-api.opensubtitles.com/api/v1/download")
        self.assertEqual(download[2]["Authorization"], "Bearer t0ken")

    def test_the_sites_with_a_key(self):
        conf = config.Conf()
        self.assertEqual(subtitles.providers(conf), [])
        conf.opensubtitles_api_key, conf.subdl_api_key = "k", "s"
        self.assertEqual([p.name for p in subtitles.providers(conf)], ["OpenSubtitles", "Subdl"])


def zipped(name, data=b"1\n00:00:01,000 --> 00:00:02,000\nHalo\n"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("__MACOSX/._x.srt", b"junk")
        zf.writestr(name, data)
    return buf.getvalue()


SUBDL = {"status": True, "subtitles": [
    {"name": "SUBDL::a.zip", "url": "/subtitle/1-2.zip?api_key=s3cret", "language": "ID", "releases": ["A.Couple.of.Lies.S01E01.1080p.WEB.h264-GRACE"]},
    {"name": "b", "url": "/subtitle/3-4.zip", "language": "ID", "releases": ["Other.720p"], "ai_translated": True},
    {"name": "c", "url": "/subtitle/5-6.zip", "language": "ID", "full_season": True, "releases": ["Pack"]},
    {"name": "d", "url": "/subtitle/7-8.zip", "language": "EN", "releases": ["x"]},
]}


class FakeSubdl:
    def __init__(self, search=SUBDL, download=None):
        self.search, self.download, self.calls = search, download, []

    def __call__(self, method, url, headers, body=None, timeout=60):
        self.calls.append(url)
        if url.startswith("https://api.subdl.com/"):
            if isinstance(self.search, Exception):
                raise self.search
            return json.dumps(self.search).encode()
        if isinstance(self.download, Exception):
            raise self.download
        return zipped("Sub/A.Couple.of.Lies.S01E01.id.srt")


class SubdlClient(unittest.TestCase):
    def test_search_an_episode(self):
        http = FakeSubdl()
        got = subtitles.Subdl("s3cret", http=http).search({"kind": "series", "tmdb_id": 10, "season": 1, "episode": 1}, "id", "h")
        self.assertEqual([c["url"] for c in got], ["/subtitle/1-2.zip?api_key=s3cret", "/subtitle/3-4.zip"])  # no pack, no other language
        self.assertEqual(got[0]["key"], "subdl:/subtitle/1-2.zip")  # the key the link carries is never stored
        self.assertTrue(got[1]["machine"])
        for part in ("api_key=s3cret", "languages=ID", "type=tv", "tmdb_id=10", "season_number=1", "episode_number=1"):
            self.assertIn(part, http.calls[0])

    def test_nothing_found_is_no_error(self):
        http = FakeSubdl(search={"status": False, "error": "can't find movie or tv"})
        self.assertEqual(subtitles.Subdl("k", http=http).search({"kind": "movie", "tmdb_id": 1}, "id", None), [])

    def test_an_error_never_shows_the_key(self):
        http = FakeSubdl(search=ClientError("api.subdl.com subtitles?api_key=s3cret: HTTP 403"))
        with self.assertRaises(ClientError) as e:
            subtitles.Subdl("s3cret", http=http).search({"kind": "movie", "tmdb_id": 1}, "id", None)
        self.assertNotIn("s3cret", str(e.exception))

    def test_download_unzips_the_subtitle(self):
        http = FakeSubdl()
        data, ext = subtitles.Subdl("k", http=http).fetch({"url": "/subtitle/1-2.zip"})
        self.assertEqual((data[:2], ext), (b"1\n", "srt"))
        self.assertEqual(http.calls[-1], "https://dl.subdl.com/subtitle/1-2.zip")

    def test_unpack(self):
        self.assertEqual(subtitles.unpack(b"1\nplain"), (b"1\nplain", "srt"))
        self.assertEqual(subtitles.unpack(zipped("x.ass", b"[Script Info]"))[1], "ass")
        with self.assertRaises(ValueError):
            subtitles.unpack(zipped("readme.txt", b"hi"))


class Donors(unittest.TestCase):
    """An asked upgrade with no better release: Indonesian subtitles from OpenSubtitles before any release."""

    def setUp(self):
        tiers.set_ladder("french", "english, french, indonesian")
        self.tmp = tempfile.TemporaryDirectory()
        self.store, self.tid, self.ids = make_store()
        add_file(self.store, self.tid, self.ids[(1, 1)], "A.Couple.of.Lies.S01E01.1080p.WEB.h264-GRACE",
                 {"audio": ["swedish", "french"], "subs": ["english", "french"]})
        self.conf = config.Conf()
        self.conf.combine_subs, self.conf.combine_dir = True, os.path.join(self.tmp.name, "combine")
        self.api = FakeApi()

    def tearDown(self):
        tiers.set_ladder("french", "english, french")
        self.tmp.cleanup()

    def search(self, results=(), api=None, subdl=None):
        sites = [subtitles.OpenSubtitles("k", "me", "pw", http=api or self.api)]
        if subdl is not None:
            sites.append(subtitles.Subdl("s", http=subdl))
        s, _ = searcher(self.store, list(results), conf=self.conf, subtitles=lambda: sites)
        return s, s.decide(self.tid, 1, 1, reason="upgrade")

    def picked(self, got):
        d = self.store.get("downloads", got["downloadId"])
        return d["indexer"], d["release"]["title"], json.loads(self.store.kv_get(f"dl:{d['id']}:files"))[0]["path"]

    def test_planned_even_without_a_release(self):
        _, out = self.search()
        self.assertEqual(out["outcome"], "nothing-better")
        donor = out["decision"]["dubPlan"]["donors"][0]
        self.assertEqual((donor["source"], donor["language"], donor["track"]), ("subtitles", "indonesian", "subs"))

    def test_not_planned_without_a_key_or_with_subtitles_off(self):
        s, _ = searcher(self.store, [], conf=self.conf, subtitles=lambda: [])
        self.assertNotIn("dubPlan", s.decide(self.tid, 1, 1, reason="upgrade")["decision"])
        self.conf.combine_subs = False
        _, out = self.search()
        self.assertNotIn("dubPlan", out["decision"])

    def test_the_donor_is_the_best_subtitle_ready_to_line_up(self):
        s, out = self.search()
        got = s.grab_donor(out["id"], [self.ids[(1, 1)]])
        self.assertEqual((got["track"], got["language"]), ("subs", "indonesian"))
        d = self.store.get("downloads", got["downloadId"])
        self.assertEqual((d["purpose"], d["state"], d["indexer"]), ("donor", "completed", "OpenSubtitles"))
        files = json.loads(self.store.kv_get(f"dl:{d['id']}:files"))
        self.assertEqual(d["release"]["title"], "OpenSubtitles opensubtitles:33")  # the hash match first
        self.assertTrue(files[0]["path"].endswith(".id.srt") and os.path.exists(files[0]["path"]))
        self.assertEqual(json.loads(self.store.kv_get(f"dub:{d['id']}"))["language"], "indonesian")

    def test_a_rejected_subtitle_makes_way_for_the_next_then_the_releases(self):
        self.conf.max_subtitle_tries = 2
        s, out = self.search([result("A.Couple.of.Lies.S01.MULTi.1080p.WEB-BYOR", "PublicTracker", 5, 9 * GB, hash_="b" * 40)])
        first = s.grab_donor(out["id"], [self.ids[(1, 1)]])
        second = s.grab_donor(out["id"], [self.ids[(1, 1)]])
        self.assertNotEqual(first["downloadId"], second["downloadId"])
        self.assertEqual([self.picked(g)[1] for g in (first, second)],
                         ["OpenSubtitles opensubtitles:33", "OpenSubtitles opensubtitles:22"])
        third = s.grab_donor(out["id"], [self.ids[(1, 1)]])  # tries used up: OpenSubtitles is done
        self.assertTrue(third is None or third.get("track") != "subs" or
                        self.store.get("downloads", third["downloadId"])["indexer"] != "OpenSubtitles")

    def test_the_sites_are_ranked_together(self):
        # no hash match on OpenSubtitles this time: Subdl's subtitle for this very release beats its others
        api = FakeApi(search={"data": [d for d in SEARCH["data"] if not d["attributes"].get("moviehash_match")]})
        s, out = self.search(api=api, subdl=FakeSubdl())
        got = s.grab_donor(out["id"], [self.ids[(1, 1)]])
        site, release, path = self.picked(got)
        self.assertIn(site, ("Subdl", "OpenSubtitles"))
        self.assertTrue(path.endswith(".id.srt"))
        # GRACE's release name matches both OpenSubtitles' 22 and Subdl's first: either is right, a machine one never
        self.assertNotIn("3-4", release)

    def test_the_subdl_key_is_stored_nowhere(self):
        api = FakeApi(search={"data": []})
        s, out = self.search(api=api, subdl=FakeSubdl())
        s.grab_donor(out["id"], [self.ids[(1, 1)]])
        dump = json.dumps([self.store.q(f"SELECT * FROM {t}") for t in ("searches", "downloads", "events", "kv", "blocklist")])
        self.assertNotIn("s3cret", dump)

    def test_a_site_out_of_quota_leaves_the_others(self):
        api = FakeApi(download=ClientError("api.opensubtitles.com download: HTTP 406: b'quota'"))
        s, out = self.search(api=api, subdl=FakeSubdl())
        got = s.grab_donor(out["id"], [self.ids[(1, 1)]])
        self.assertEqual(self.picked(got)[0], "Subdl")

    def test_a_used_up_quota_ends_it_without_failing(self):
        api = FakeApi(download=ClientError("opensubtitles download: HTTP 406: b'quota'"))
        s, out = self.search(api=api)
        self.assertIsNone(s.grab_donor(out["id"], [self.ids[(1, 1)]]))
        self.assertEqual(len([c for c in api.calls if c[1].endswith("/download")]), 1)


if __name__ == "__main__":
    unittest.main()
