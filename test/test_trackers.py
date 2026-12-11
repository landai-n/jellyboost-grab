import json
import os
import sys
import unittest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service"))

from jellyboost_grab import meta, tiers, trackers  # noqa: E402
from jellyboost_grab.choose import Candidate, apply_page  # noqa: E402
from jellyboost_grab.deluge import ClientError  # noqa: E402
from jellyboost_grab.release import parse  # noqa: E402

import test_search  # noqa: E402
from test_search import GB, make_store, result, searcher  # noqa: E402

FIXTURES = os.path.join(HERE, "fixtures", "trackers")
PAGE_TRACKERS = ("PublicTracker=json-api https://api.public-tracker.example, PublicTracker2=file-list, "
                 "PublicTracker3=description, C411=c411")
PUBLIC = trackers.connectors(PAGE_TRACKERS)


def fixture(name: str) -> bytes:
    with open(os.path.join(FIXTURES, name), "rb") as f:
        return f.read()


class FakeWeb:
    """The pages a connector may ask for, by URL; anything else is a failure, never the network."""

    def __init__(self, pages: dict[str, bytes]):
        self.pages, self.calls = pages, []

    def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        if url not in self.pages:
            raise ClientError(f"no page {url}")
        return self.pages[url]


PUB = {"indexer": "PublicTracker", "infoUrl": "https://public-tracker.example/description.php?id=75062588"}
PUB_WEB = FakeWeb({"https://api.public-tracker.example/t.php?id=75062588": fixture("pub1-t-75062588.json"),
                   "https://api.public-tracker.example/f.php?id=75062588": fixture("pub1-f-75062588.json"),
                   "https://api.public-tracker.example/t.php?id=73556489": fixture("pub1-t-73556489.json"),
                   "https://api.public-tracker.example/f.php?id=73556489": fixture("pub1-f-73556489.json")})


def json_api():
    return trackers.JsonApi("PublicTracker", "https://api.public-tracker.example")


class Connectors(unittest.TestCase):
    def test_picked_by_indexer_name(self):
        self.assertIsInstance(trackers.connector_for(PUB, PUBLIC), trackers.JsonApi)
        self.assertIsInstance(trackers.connector_for({"indexer": "publictracker2"}, PUBLIC), trackers.FileListPage)
        self.assertIsInstance(trackers.connector_for({"indexer": "PublicTracker3"}, PUBLIC), trackers.DescriptionPage)
        self.assertIsNone(trackers.connector_for({"indexer": "x", "infoUrl": "https://public-tracker2.example/view/1"}, PUBLIC))
        self.assertIsNone(trackers.connector_for({"indexer": "C411"}, PUBLIC))  # no key reader given

    def test_set_up_from_the_setting(self):
        got = trackers.connectors(PAGE_TRACKERS, lambda indexer: "k")
        self.assertEqual([(type(c), c.name, c.api) for c in got],
                         [(trackers.JsonApi, "PublicTracker", "https://api.public-tracker.example"),
                          (trackers.FileListPage, "PublicTracker2", ""), (trackers.DescriptionPage, "PublicTracker3", ""),
                          (trackers.C411, "C411", "https://c411.org/api/torrents")])

    def test_an_entry_that_cannot_be_read_is_left_out(self):
        with self.assertLogs("jellyboost-grab.trackers", "WARNING"):
            got = trackers.connectors("A=json-api, B=nope, =file-list, C, D=description")
        self.assertEqual([c.name for c in got], ["D"])

    def test_none_by_default(self):
        self.assertEqual(trackers.connectors(""), ())

    def test_a_result_found_on_the_tracker_s_site(self):
        c = trackers.FileListPage("PublicTracker2")
        c.site_hosts = lambda: ("public-tracker2.example",)
        self.assertIs(trackers.connector_for({"indexer": "Aggregator", "infoUrl": "https://www.public-tracker2.example/view/1"}, (c,)), c)
        self.assertIsNone(trackers.connector_for({"indexer": "Aggregator", "infoUrl": "https://other.example/view/1"}, (c,)))
        self.assertIsNone(trackers.connector_for({"indexer": "Aggregator"}, (c,)))

    def test_pirate_bay_mediainfo_and_files(self):
        page = json_api().page(PUB, PUB_WEB)
        # the site cuts the name ("…-FLUX[T"); the description has it whole
        self.assertEqual(page.scene_name, "Dune.Part.Two.2024.2160p.WEB-DL.DDP5.1.Atmos.DV.HDR.H.265-FLUX[TQx]")
        self.assertEqual([f["path"] for f in page.files][0], "Dune.Part.Two.2024.2160p.WEB-DL.DDP5.1.Atmos.DV.HDR.H.265-FLUX.mkv")
        streams = meta.parse_nfo(page.text)
        self.assertEqual(streams.audio, ["english"])
        self.assertEqual(streams.subs[:3], ["english", "german", "spanish"])

    def test_pirate_bay_without_a_description(self):
        page = json_api().page({"indexer": "PublicTracker", "infoUrl": "https://public-tracker.example/description.php?id=73556489"},
                                         PUB_WEB)
        self.assertEqual((page.scene_name, page.text), ("Dune.2021.2160p.BluRay.REMUX.HEVC.DTS-HD.MA.TrueHD.7.1.Atmos-FGT", ""))
        self.assertEqual(len(page.files), 2)
        self.assertIsNone(json_api().page({"indexer": "PublicTracker", "infoUrl": None}, PUB_WEB))

    def test_pirate_bay_file_lists_in_either_shape(self):
        # the API gives a file's name and size as ["x"] or as {"0": "x"}, the size as text
        web = FakeWeb({"https://api.public-tracker.example/t.php?id=13835737": json.dumps({"name": "The.Hunger.Games.Mockingjay.Part.2.2015.1080p.BluRay.x264-JYK",
                                                                            "descr": ""}).encode(),
                       "https://api.public-tracker.example/f.php?id=13835737": fixture("pub1-f-13835737.json")})
        page = json_api().page({"indexer": "PublicTracker", "infoUrl": "https://public-tracker.example/description.php?id=13835737"}, web)
        self.assertEqual(page.files[1], {"path": "Subs/English.srt", "size": 98178})
        self.assertEqual(meta.sidecar_subs(page.files), ["english", "spanish"])

    def test_json_api_without_a_file_list(self):
        # f.php answers a torrent it has no list for with one entry named "Filelist not found": no file of the torrent,
        # so the list is unknown, as a magnet's (100 Days of Deception S01E15 was rejected as "no video file")
        web = FakeWeb({"https://api.public-tracker.example/t.php?id=85186833": json.dumps({"name": "100 Days of Deception S01E15 1080p NF WEB-DL AAC2 0 H 264 DUAL-BiOMA",
                                                                            "descr": ""}).encode(),
                       "https://api.public-tracker.example/f.php?id=85186833": b'[{"name":{"0":"Filelist not found"},"size":{"0":"0"}}]'})
        page = json_api().page({"indexer": "PublicTracker", "infoUrl": "https://public-tracker.example/description.php?id=85186833"}, web)
        self.assertIsNone(page.files)
        c = Candidate({"title": "100 Days of Deception S01E15 1080p NF WEB-DL AAC2 0 H 264 DUAL-BiOMA"},
                      parse("100 Days of Deception S01E15 1080p NF WEB-DL AAC2 0 H 264 DUAL-BiOMA"))
        apply_page(c, page)
        self.assertIsNone(c.rejected)

    def test_a_cached_page_without_a_file_list(self):
        # pages cached before 1.15.1 hold the placeholder as a file
        cached = {"sceneName": None, "text": "", "files": [{"path": "Filelist not found", "size": 0}]}
        self.assertIsNone(trackers.Page.from_dict(cached).files)
        self.assertEqual(trackers.real_files([{"path": "a.mkv", "size": 1}, {"path": "Filelist not found", "size": 0}]),
                         [{"path": "a.mkv", "size": 1}])

    def test_pub2_file_list(self):
        web = FakeWeb({"https://public-tracker2.example/view/936153": fixture("pub2-936153.html")})
        page = trackers.FileListPage("PublicTracker2").page({"indexer": "PublicTracker2", "infoUrl": "https://public-tracker2.example/view/936153"}, web)
        self.assertEqual(page.text, "")  # "No description"
        self.assertEqual(page.files, [{"path": "Woman in the Dunes 1964 BluRay 720p x264 AAC-Shiniori.mp4", "size": int(2.5 * GB)}])

    def test_pub2_description_lists_subtitles(self):
        html = (b'<h3 class="panel-title">\nX 2014 1080p\n</h3><div markdown-text class="panel-body" id="torrent-description">'
                b'**Subtitles:** English, Indonesian, Malay</div>')
        page = trackers.FileListPage("PublicTracker2").page({"infoUrl": "https://public-tracker2.example/view/5"}, FakeWeb({"https://public-tracker2.example/view/5": html}))
        self.assertEqual(meta.parse_nfo(page.text).subs, ["english", "indonesian"])

    def test_pub3_gives_the_group_s_name(self):
        web = FakeWeb({"https://www.public-tracker3.example/detail/68202": fixture("pub3-68202.html")})
        page = trackers.DescriptionPage("PublicTracker3").page({"indexer": "PublicTracker3", "infoUrl": "https://www.public-tracker3.example/detail/68202"}, web)
        self.assertEqual(page.scene_name, "Dune.Prophecy.S01E06.FiNAL.MULTi.1080p.WEB.x264-FW")
        self.assertTrue(page.text.startswith("Dans un futur"))
        self.assertIsNone(page.files)

    def test_page_round_trips_through_the_cache(self):
        page = trackers.Page("A.B.C.D-GRP", "Audio: English", [{"path": "a.mkv", "size": 1}])
        self.assertEqual(trackers.Page.from_dict(json.loads(json.dumps(page.to_dict()))), page)


C411_ID = "5cb1fb42c8799e7651077ebb175e945d50f2a24c"


class C411Connector(unittest.TestCase):
    """C411's API, with the account's key: the release's name, NFO, presentation and files."""

    def connector(self, key="k3y", sleeps=None):
        return trackers.C411("C411", "", lambda: key,
                                 sleep=(sleeps.append if sleeps is not None else lambda s: None))

    def web(self, slug, name):
        return FakeWeb({f"https://c411.org/api/torrents/{slug}?apikey=k3y": fixture(name)})

    def page(self, fixture_name, slug="x-1"):
        r = {"indexer": "C411", "infoUrl": f"https://c411.org/torrents/{slug}"}
        return self.connector().page(r, self.web(slug, fixture_name))

    def test_a_season_pack(self):
        page = self.page("c411-3678.json", C411_ID)
        self.assertEqual(page.scene_name, "Severance.S02.MULTI.VFF.1080p.WEB.EAC3.5.1.H264-FW")
        self.assertEqual(len(page.files), 21)
        self.assertEqual(page.files[0], {"path": "Severance.S02E10.FiNAL.MULTi.1080p.WEB.H264-FW/"
                                                 "Severance.S02E10.FiNAL.MULTi.1080p.WEB.H264-FW.mkv", "size": 6976323680})
        streams = meta.parse_nfo(page.text)
        self.assertEqual((set(streams.audio), set(streams.subs)), ({"french", "english"}, {"french", "english"}))

    def test_the_nfo_without_its_frame(self):
        text = trackers._nfo_text(json.loads(fixture("c411-3678.json"))["metadata"]["nfoContent"])
        self.assertNotIn("\ufffd", text)
        self.assertIn("\nAUDiO #1\n", text)
        streams = meta.parse_nfo(text)
        self.assertEqual((set(streams.audio), set(streams.subs)), ({"french", "english"}, {"french", "english"}))

    def test_the_presentations_uploaders_use(self):
        cases = {"c411-3678.json": (["french", "english"], ["french", "english"]),    # tables, numbered rows, pictograms
                 "c411-6108.json": (["french", "english"], ["french", "english"]),    # headings, one track a line
                 "c411-31665.json": (["english"], ["english", "french"])}             # tables under pictures, "VFF"
        for name, (audio, subs) in cases.items():
            with self.subTest(name):
                streams = meta.parse_nfo(trackers._presentation_text(json.loads(fixture(name))["description"]))
                self.assertEqual((streams.audio, streams.subs), (audio, subs))

    def test_a_forced_subtitle_alone_does_not_count(self):
        table = ("<h3>💬 Sous-titre(s)</h3><table><tr><th>#</th><th>Langue</th><th>Format</th><th>Type</th></tr>"
                 "<tr><td>1</td><td><img src=x> Français</td><td>SRT</td><td>Forced</td></tr>"
                 "<tr><td>2</td><td><img src=x> Anglais</td><td>SRT</td><td>FULL</td></tr></table>")
        self.assertEqual(trackers._presentation_text(table), "Sous-titre(s)\nSous-titres\nFrançais | SRT | Forced\n"
                                                             "Anglais | SRT | FULL")
        web = FakeWeb({"https://c411.org/api/torrents/x-1?apikey=k3y":
                       json.dumps({"name": "A release", "description": table, "files": None}).encode()})
        page = self.connector().page({"infoUrl": "https://c411.org/torrents/x-1"}, web)
        self.assertEqual((page.scene_name, page.files), (None, None))
        self.assertEqual(meta.parse_nfo(page.text).subs, ["english"])

    def test_no_key_no_request(self):
        web = FakeWeb({})
        page = self.connector(key="").page({"indexer": "C411", "infoUrl": "https://c411.org/torrents/x-1"}, web)
        self.assertIsNone(page)
        self.assertEqual(web.calls, [])

    def test_one_request_a_second(self):
        sleeps = []
        c = self.connector(sleeps=sleeps)
        web = FakeWeb({f"https://c411.org/api/torrents/x-{n}?apikey=k3y": fixture("c411-6108.json") for n in (1, 2)})
        for n in (1, 2):
            c.page({"indexer": "C411", "infoUrl": f"https://c411.org/torrents/x-{n}"}, web)
        self.assertEqual(len(sleeps), 1)
        self.assertGreater(sleeps[0], 0.9)

    def test_only_with_a_key_among_the_connectors(self):
        self.assertFalse(any(isinstance(c, trackers.C411) for c in trackers.connectors(PAGE_TRACKERS)))
        asked = []
        got = trackers.connector_for({"indexer": "C411"},
                                     trackers.connectors(PAGE_TRACKERS, lambda indexer: asked.append(indexer) or "k"))
        self.assertIsInstance(got, trackers.C411)
        self.assertEqual((got.key(), asked), ("k", ["C411"]))

    def test_a_failure_never_shows_the_key(self):
        try:
            trackers.http_get("http://127.0.0.1:9/api/torrents/x?apikey=s3cret", timeout=2)
        except ClientError as e:
            self.assertNotIn("s3cret", str(e))


class ProwlarrKey(unittest.TestCase):
    """PrivateTracker's key comes from Prowlarr's indexer, which grab already reads with Prowlarr's own key."""

    def prowlarr(self, indexers, clock):
        from jellyboost_grab.prowlarr import Prowlarr
        p = Prowlarr("http://prowlarr", "/nowhere", clock=lambda: clock[0])
        p.calls = 0

        def get(path):
            p.calls += 1
            if isinstance(indexers, Exception):
                raise indexers
            return indexers
        p._get = get
        return p

    def test_the_indexer_s_key(self):
        clock = [0.0]
        p = self.prowlarr([{"name": "PublicTracker2", "definitionName": "publictracker2", "fields": []},
                           {"name": "PrivateTracker", "definitionName": "privatetracker",
                            "fields": [{"name": "definitionFile", "value": "privatetracker"}, {"name": "apikey", "value": "ptk_k"}]}],
                          clock)
        self.assertEqual(p.indexer_field("privatetracker", "apikey"), "ptk_k")
        self.assertEqual(p.indexer_field("PrivateTracker", "apikey"), "ptk_k")
        self.assertEqual(p.calls, 1)  # read once, kept 10 minutes
        clock[0] = 601
        p.indexer_field("privatetracker", "apikey")
        self.assertEqual(p.calls, 2)

    def test_the_indexer_s_hosts(self):
        clock = [0.0]
        p = self.prowlarr([{"name": "PublicTracker2", "definitionName": "publictracker2",
                            "indexerUrls": ["https://public-tracker2.example/", "https://www.mirror.example/"]}], clock)
        self.assertEqual(p.indexer_hosts("PublicTracker2"), ("public-tracker2.example", "mirror.example"))
        self.assertEqual(p.indexer_hosts("Other"), ())
        self.assertEqual(p.calls, 1)

    def test_a_hidden_or_missing_key_is_none(self):
        for indexers in ([{"definitionName": "privatetracker", "fields": [{"name": "apikey", "value": "********"}]}],
                         [{"definitionName": "privatetracker", "fields": [{"name": "apikey", "value": ""}]}],
                         [], ClientError("prowlarr indexer: HTTP 500")):
            with self.subTest(indexers):
                self.assertIsNone(self.prowlarr(indexers, [0.0]).indexer_field("privatetracker", "apikey"))


class ProwlarrQueries(unittest.TestCase):
    """Indexers match release names, which rarely carry accents: queries go without them."""

    def queries(self, names):
        from jellyboost_grab.choose import Target
        from jellyboost_grab.prowlarr import Prowlarr
        p = Prowlarr("http://prowlarr", "/nowhere")
        sent = []
        p.search = lambda q, cats: sent.append(q) or []
        p.search_target(Target("episode", names, "english", season=6))
        return sent

    def test_a_name_with_accents_goes_without_them_then_as_written(self):
        self.assertEqual(self.queries(["90 Day Fiancé"]), ["90 Day Fiance", "90 Day Fiancé"])
        self.assertEqual(self.queries(["Cœur de pierre", "Smørrebrød"]),
                         ["Coeur de pierre", "Cœur de pierre", "Smorrebrod", "Smørrebrød"])

    def test_a_name_without_accents_goes_once(self):
        self.assertEqual(self.queries(["The Wire"]), ["The Wire"])

    def test_names_that_differ_only_by_accents_count_once(self):
        self.assertEqual(self.queries(["90 Day Fiancé", "90 Day Fiance", "90 jours pour se marier"]),
                         ["90 Day Fiance", "90 Day Fiancé", "90 jours pour se marier"])

    def test_three_names_at_most(self):
        self.assertEqual(self.queries(["Amélie", "Le Fabuleux Destin d'Amélie Poulain", "Die fabelhafte Welt der Amélie",
                                       "Il favoloso mondo di Amélie"]),
                         ["Amelie", "Amélie", "Le Fabuleux Destin d'Amelie Poulain",
                          "Le Fabuleux Destin d'Amélie Poulain", "Die fabelhafte Welt der Amelie",
                          "Die fabelhafte Welt der Amélie"])

    def test_other_scripts_are_kept(self):
        from jellyboost_grab.prowlarr import query_text
        for name in ("進撃の巨人", "ガンダム", "Бригада", "오징어 게임"):
            with self.subTest(name):
                self.assertEqual(query_text(name), name)


class ApplyPage(unittest.TestCase):
    def cand(self, title):
        return Candidate(raw={"title": title}, release=parse(title))

    def test_scene_name_fills_the_group(self):
        c = self.cand("Dune: Prophecy S01E06 FINAL 2024 MULTI HDTV 1080p")
        apply_page(c, trackers.Page("Dune.Prophecy.S01E06.FiNAL.MULTi.1080p.WEB.x264-FW"))
        self.assertEqual(c.release.group, "FW")
        self.assertIn("release page: Dune.Prophecy.S01E06.FiNAL.MULTi.1080p.WEB.x264-FW", c.notes)

    def test_a_full_mediainfo_counts_as_an_nfo(self):
        c = self.cand("X.2024.1080p.WEB-GRP")
        apply_page(c, trackers.Page(None, "--Audio\nLanguage = English\nIncluded subtitles = English, French"))
        self.assertEqual((c.nfo.audio, c.nfo.subs), (["english"], ["english", "french"]))

    def test_subtitles_named_alone_count_as_present(self):
        c = self.cand("X.2024.1080p.WEB-GRP")
        apply_page(c, trackers.Page(None, "Subtitles: Indonesian, English"))
        self.assertIsNone(c.nfo)
        self.assertEqual(c.page_subs, ["indonesian", "english"])

    def test_page_files_stand_in_for_a_magnet_s(self):
        c = self.cand("X.2024.1080p.WEB-GRP")
        apply_page(c, trackers.Page(None, "", [{"path": "X.mkv", "size": 2 * GB}, {"path": "Subs/Indonesian.srt", "size": 9}]))
        self.assertEqual(meta.sidecar_subs(c.files), ["indonesian"])


class Search(unittest.TestCase):
    """A magnet from PublicTracker: its page tells the tracks the title does not."""

    def setUp(self):
        tiers.set_ladder("french", "english, french, indonesian")
        self.store, self.tid, self.ids = make_store(language="english")
        self.title = "A Couple of Lies S01E01 1080p WEB h264-GRACE"
        r = result(self.title, "PublicTracker", 5, 2 * GB, hash_="c" * 40)
        r["infoUrl"] = "https://public-tracker.example/description.php?id=9"
        self.results = [r]
        descr = ("A.Couple.of.Lies.S01E01.1080p.WEB.h264-GRACE\n--Audio\nLanguage = English\n"
                 "Included subtitles = English, French, Indonesian")
        self.web = FakeWeb({"https://api.public-tracker.example/t.php?id=9": json.dumps({"name": "A.Couple.of.Lies.S01E01.1080p.WEB.h264-GRACE",
                                                                          "descr": descr}).encode(),
                            "https://api.public-tracker.example/f.php?id=9": json.dumps([{"name": ["a.mkv"], "size": [2 * GB]}]).encode()})

    def tearDown(self):
        tiers.set_ladder("french", "english, french")

    def candidate(self, out):
        return out["decision"]["candidates"][0]

    def test_the_page_decides_the_estimate(self):
        s, _ = searcher(self.store, self.results, fetch_page=self.web, connectors=PUBLIC)
        c = self.candidate(s.decide(self.tid, 1, 1, reason="missing"))
        self.assertEqual(c["estimate"]["source"], "nfo")
        self.assertEqual(c["nfo"]["subs"], ["english", "french", "indonesian"])
        self.assertIn("release page: audio english; subtitles english, french, indonesian", c["notes"])

    def test_a_page_is_read_once(self):
        s, _ = searcher(self.store, self.results, fetch_page=self.web, connectors=PUBLIC)
        s.decide(self.tid, 1, 1, reason="missing")
        s.decide(self.tid, 1, 1, reason="missing", reuse=False)
        self.assertEqual(len([u for u in self.web.calls if "t.php" in u]), 1)

    def test_a_connector_that_breaks_never_fails_the_search(self):
        class Broken(trackers.JsonApi):
            def page(self, result, fetch):
                raise KeyError(0)
        s, _ = searcher(self.store, self.results, fetch_page=self.web, connectors=(Broken("PublicTracker", "https://x"),))
        out = s.decide(self.tid, 1, 1, reason="missing")
        self.assertNotEqual(out["outcome"], "error")
        self.assertIsNone(self.candidate(out)["nfo"])

    def test_a_tracker_that_fails_changes_nothing(self):
        s, _ = searcher(self.store, self.results, fetch_page=FakeWeb({}), connectors=PUBLIC)
        c = self.candidate(s.decide(self.tid, 1, 1, reason="missing"))
        self.assertIsNone(c["nfo"])
        self.assertEqual(c["estimate"]["source"], "title")

    def test_pages_off(self):
        conf = test_search.config.Conf()
        conf.page_reads = False
        s, _ = searcher(self.store, self.results, conf=conf, fetch_page=self.web, connectors=PUBLIC)
        s.decide(self.tid, 1, 1, reason="missing")
        self.assertEqual(self.web.calls, [])


class CountingConnector(trackers.Connector):
    """A tracker whose pages all list English audio and Indonesian subtitles; counts what it is asked."""

    def __init__(self, indexer, max_reads=40):
        self.name, self.indexers, self.max_reads, self.asked = indexer, (indexer.lower(),), max_reads, []

    def page(self, result, fetch):
        self.asked.append(result["title"])
        return trackers.Page(None, "Audio: English\nSubtitles: English, Indonesian")


class BroadReads(unittest.TestCase):
    """Pages are cheap next to probes: read for every candidate, per tracker, side by side, within a time budget."""

    def setUp(self):
        tiers.set_ladder("french", "english, french, indonesian")
        self.store, self.tid, self.ids = make_store(language="english")
        self.results = [result(f"A Couple of Lies S01E01 1080p WEB h264-G{n}", "Alpha" if n % 2 else "Beta", 5, 2 * GB,
                               hash_=f"{n:040d}") for n in range(12)]

    def tearDown(self):
        tiers.set_ladder("french", "english, french")

    def decide(self, connectors, **kw):
        s, _ = searcher(self.store, self.results, connectors=connectors, **kw)
        return s.decide(self.tid, 1, 1, reason="missing")

    def test_every_candidate_of_every_tracker_is_read(self):
        alpha, beta = CountingConnector("Alpha"), CountingConnector("Beta")
        out = self.decide((alpha, beta))
        self.assertEqual((len(alpha.asked), len(beta.asked)), (6, 6))
        self.assertEqual(out["decision"]["candidates"][0]["estimate"]["source"], "nfo")

    def test_each_tracker_has_its_own_limit(self):
        alpha, beta = CountingConnector("Alpha", max_reads=2), CountingConnector("Beta")
        self.decide((alpha, beta))
        self.assertEqual((len(alpha.asked), len(beta.asked)), (2, 6))

    def test_a_page_read_once_is_never_read_again(self):
        alpha, beta = CountingConnector("Alpha"), CountingConnector("Beta")
        self.decide((alpha, beta))
        again = CountingConnector("Alpha"), CountingConnector("Beta")
        out = self.decide(again)
        self.assertEqual([len(c.asked) for c in again], [0, 0])
        self.assertEqual(out["decision"]["candidates"][0]["estimate"]["source"], "nfo")

    def test_reading_stops_at_the_time_budget(self):
        conf = test_search.config.Conf()
        conf.page_seconds = 3
        ticks = iter(range(1000))
        alpha = CountingConnector("Alpha")
        self.decide((alpha,), conf=conf, monotonic=lambda: next(ticks))
        self.assertLess(len(alpha.asked), 6)


class NfoForms(unittest.TestCase):
    def test_a_mediainfo_id_line_is_no_indonesian(self):
        streams = meta.parse_nfo("Audio\nID : 2\nFormat : AAC\nLanguage : English\nText\nID : 3\nLanguage : French")
        self.assertEqual((streams.audio, streams.subs), (["english"], ["french"]))

    def test_french_presentations(self):
        streams = meta.parse_nfo("Langues\nIndonésien [AAC 2.0]\nSous-titres\nFrançais [Forcés]\nIndonésien [Complets]")
        self.assertEqual((streams.audio, streams.subs), (["indonesian"], ["indonesian"]))
        self.assertEqual(meta.parse_nfo("Langue : True French, Anglais\nSous-titre : True French").audio, ["french", "english"])

    def test_equals_sign_and_included_subtitles(self):
        streams = meta.parse_nfo("--Audio\nLanguage = Indonesian\nIncluded subtitles = English, Indonesian")
        self.assertEqual((streams.audio, streams.subs), (["indonesian"], ["english", "indonesian"]))

    def test_subtitle_files_named_in_any_ladder_language(self):
        files = [{"path": p, "size": 1} for p in ("Subs/Indonesian.srt", "Subs/2_English.srt", "x.fr.forced.srt", "X.2014-GRP.srt")]
        self.assertEqual(meta.sidecar_subs(files), ["indonesian", "english", "french"])


if __name__ == "__main__":
    unittest.main()
