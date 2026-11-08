import os
import sys
import unittest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service"))

from jellyboost_grab import tiers  # noqa: E402
from jellyboost_grab import choose, estimate, meta  # noqa: E402
from jellyboost_grab.release import MULTI, PLAIN, VF, VOSTFR, matches, parse  # noqa: E402

GB = 1024 ** 3


class Parse(unittest.TestCase):
    def test_episode(self):
        r = parse("A.Couple.of.Lies.S01E01.1080p.WEB.h264-GRACE[Site.example]")
        self.assertEqual((r.name, r.season, r.episodes, r.resolution, r.source, r.group, r.lang_class),
                         ("a couple of lies", 1, [1], 1080, "web", "GRACE", PLAIN))

    def test_season_pack(self):
        r = parse("A.Couple.of.Lies.S01.MULTi.AD.1080p.WEB.EAC3.5.1.AV1-BYOR")
        self.assertEqual((r.name, r.season, r.episodes, r.lang_class, r.group, r.audio_description),
                         ("a couple of lies", 1, [], MULTI, "BYOR", True))
        self.assertTrue(r.pack)

    def test_html_entities_are_decoded(self):
        # PublicTracker's titles reach Prowlarr this way
        r = parse("90 Day Fianc&eacute; 2014 S06 720p WEB x264 [i_c]")
        self.assertEqual((r.name, r.season, r.resolution), ("90 day fiance", 6, 720))
        self.assertTrue(r.pack)
        self.assertTrue(matches(r, ["90 Day Fiancé"]))
        self.assertEqual(parse("Law &amp; Order S01E01 1080p WEB").name, "law and order")

    def test_alternative_title_in_parentheses(self):
        r = parse("A.Couple.Of.Lies.S01e02.Vostfr.Nf.Web.X264 (Trouble échange)")
        self.assertEqual((r.name, r.alt_names, r.lang_class, r.service), ("a couple of lies", ["trouble echange"], VOSTFR, "NF"))
        self.assertTrue(matches(parse("Trouble.Echange.S01.Nf.Web.X264 (A Couple Of Lies)"), ["A Couple of Lies"]))

    def test_movie(self):
        r = parse("Mon beau-père et moi (2000) BluRay 1080p HEVC/x265/10bit | MULTi VFi 5.1 EAC3 - VO 5.1 EAC3 - ASKO (Meet the Parents)")
        self.assertEqual((r.year, r.resolution, r.source, r.lang_class), (2000, 1080, "bluray", MULTI))
        self.assertTrue(matches(r, ["Meet the Parents"], 2000))
        self.assertFalse(matches(r, ["Meet the Parents"], 2010))

    def test_french_and_numbers(self):
        self.assertEqual(parse("Lies Between Friends 2022 FRENCH 1080p WEB H264-FW").lang_class, VF)
        r = parse("1917.2019.1080p.BluRay.x264-SPARKS")
        self.assertEqual((r.name, r.year), ("1917", 2019))
        self.assertTrue(parse("Movie.2020.HDCAM.x264").bad)

    def test_every_ladder_language_is_read_in_titles(self):
        from jellyboost_grab import release
        ladder = set(tiers.LANG_CODES) - {"french", "spanish (latino)", "portuguese (brazil)"}
        self.assertEqual(ladder - set(release._LANG_WORDS), set())
        r = parse("The.Hunger.Games.Mockingjay.Part.1.2014.1080p.BluRay.x264.Sub.Indo-GRP")
        self.assertEqual(r.sub_languages, ["indonesian"])
        self.assertEqual(parse("Movie.2014.1080p.WEB-DL.Indonesian.Subs.x264-GRP").sub_languages, ["indonesian"])
        self.assertEqual(parse("Movie.2014.1080p.WEB-DL.Thai.Greek.Subtitles-GRP").audio_languages, ["thai"])
        self.assertIn("greek", parse("Movie.2014.1080p.WEB-DL.Thai.Greek.Subtitles-GRP").sub_languages)

    def test_multi_episode(self):
        self.assertEqual(parse("Show.S02E03E04.1080p.WEB-DL-X").episodes, [3, 4])
        self.assertEqual(parse("Show 2x05 1080p HDTV").episodes, [5])


class Meta(unittest.TestCase):
    def test_torrent_files(self):
        data = (b"d4:infod5:filesld6:lengthi5001e4:pathl5:a.nfoeed6:lengthi900e4:pathl4:Subs11:English.srteed6:lengthi"
                b"951353776e4:pathl5:a.mkveee4:name1:x12:piece lengthi8eee")
        files = meta.torrent_files(data)
        self.assertEqual([f["path"] for f in files], ["a.nfo", "Subs/English.srt", "a.mkv"])
        self.assertEqual(meta.sidecar_subs(files), ["english"])
        self.assertEqual(len(meta.nfo_files(files)), 1)
        self.assertEqual(len(meta.videos(files)), 1)

    def test_sidecar_names(self):
        files = [{"path": p, "size": 1} for p in ("Movie.2020.fr.srt", "Subs/2_English.srt", "Movie.eng.forced.srt", "cover.jpg")]
        self.assertEqual(meta.sidecar_subs(files), ["french", "english"])

    def test_mediainfo_nfo(self):
        nfo = """General
Complete name : A.mkv
Audio #1
Format : E-AC-3
Language : French
Audio #2
Language : Swedish
Text #1
Language : French
Title : Forced
Text #2
Language : English
"""
        s = meta.parse_nfo(nfo)
        self.assertEqual((s.audio, s.subs), (["french", "swedish"], ["french", "english"]))

    def test_free_form_nfo(self):
        nfo = """ ║  Langue(s) ......: Français, Anglais
 ║  Sous-titres ....: Français (forcés), Anglais
"""
        s = meta.parse_nfo(nfo)
        self.assertEqual((s.audio, s.subs), (["french", "english"], ["french", "english"]))
        self.assertIsNone(meta.parse_nfo("Greetings to all our friends"))


def prior(group, cls, streams, lang="Swedish", service=None, indexer=None):
    return estimate.Prior(group, cls, service, indexer, estimate.features(streams, lang))


BYOR = tiers.Streams(audio=["french", "swedish"], subs=["french", "swedish"])
GRACE = tiers.Streams(audio=["swedish", "english"], subs=["english", "french", "swedish"])


class Estimates(unittest.TestCase):
    def test_title_only(self):
        e = estimate.estimate(parse("X.S01.MULTi.1080p.WEB-G"), "Swedish")
        self.assertGreater(e.p["fr_audio"], 0.9)
        self.assertEqual(e.source, "title")

    def test_priors_learn_a_group(self):
        priors = [prior("BYOR", MULTI, BYOR) for _ in range(4)]
        e = estimate.estimate(parse("Y.S01.MULTi.AD.1080p.WEB-BYOR"), "Swedish", priors)
        self.assertLess(e.p["en_subs"], 0.15)
        self.assertEqual(e.likely_tier, tiers.FLOOR)
        self.assertEqual(e.source, "prior")

    def test_same_release_beats_the_group(self):
        # BYOR usually ships English subtitles, but not in this season: its other episodes tell
        priors = [prior("BYOR", MULTI, GRACE) for _ in range(5)]
        priors += [estimate.Prior("BYOR", MULTI, None, None, estimate.features(BYOR, "Swedish"), "a couple of lies")
                   for _ in range(3)]
        e = estimate.estimate(parse("A.Couple.of.Lies.S01.MULTi.AD.1080p.WEB.EAC3.5.1.AV1-BYOR"), "Swedish", priors)
        self.assertLess(e.p["en_subs"], 0.5)
        self.assertIn("title+group", e.evidence)

    def test_a_title_naming_indonesian_subs_makes_them_likely(self):
        tiers.set_ladder("french", "english, french, indonesian")
        try:
            named = estimate.estimate(parse("Movie.2014.1080p.BluRay.x264.Sub.Indo-GRP"), "English")
            plain = estimate.estimate(parse("Movie.2014.1080p.BluRay.x264-GRP"), "English")
            self.assertGreaterEqual(named.p["id_subs"], 0.8)
            self.assertLess(plain.p["id_subs"], 0.5)
        finally:
            tiers.set_ladder("french", "english, french")

    def test_nfo_wins(self):
        e = estimate.estimate(parse("Y.S01.MULTi.1080p.WEB-BYOR"), "Swedish", nfo=GRACE)
        self.assertEqual((e.source, e.likely_tier), ("nfo", 3))

    def test_original_french(self):
        e = estimate.from_streams(tiers.Streams(audio=["french"], subs=["english", "french"]), "French", "file")
        self.assertEqual((e.likely_tier, e.expected_tier, e.p_all), (1, 1.0, 1.0))


class Choose(unittest.TestCase):
    def target(self):
        return choose.Target("episode", ["A Couple of Lies"], "Swedish", season=1, episode=1, season_episodes=4)

    def results(self):
        return [
            {"title": "A.Couple.of.Lies.S01.MULTi.AD.1080p.WEB.EAC3.5.1.AV1-BYOR", "indexer": "PrivateTracker", "seeders": 32, "size": int(4.3 * GB)},
            {"title": "A Couple of Lies S01E01 1080p WEB h264-GRACE", "indexer": "PublicTracker", "seeders": 5, "size": 2136323135},
            {"title": "A Couple of Lies S01E01 720p HEVC x265-MeGusta", "indexer": "PublicTracker", "seeders": 7, "size": 668622245},
            {"title": "A Couple of Lies S01E02 1080p WEB h264-GRACE", "indexer": "PublicTracker", "seeders": 18, "size": 1773794884},
            {"title": "X-Files S01 (1993) WEB 1080p MULTi VFF", "indexer": "PrivateTracker", "seeders": 34, "size": 27 * GB},
            {"title": "A Couple of Lies S01E01 1080p HEVC x265-MeGusta", "indexer": "PublicTracker", "seeders": 0, "size": 837958404},
        ]

    def test_screening(self):
        cands = [choose.screen(r, self.target()) for r in self.results()]
        self.assertEqual([c.rejected for c in cands],
                         [None, None, None, "another episode", "another title", "no seeders"])  # 720p: hold_fallback

    def test_720p_only_when_no_1080p_is_left(self):
        cands = [choose.screen(r, self.target()) for r in self.results()]
        choose.hold_fallback(cands, allowed=True)
        self.assertEqual(cands[2].rejected, "720p resolution: a 1080p release exists")
        alone = [choose.screen(self.results()[2], self.target())]
        choose.hold_fallback(alone, allowed=True)
        self.assertIsNone(alone[0].rejected)
        self.assertIn("720p: no 1080p release found", alone[0].notes)
        alone = [choose.screen(self.results()[2], self.target())]
        choose.hold_fallback(alone, allowed=False)  # an upgrade of a 1080p file
        self.assertEqual(alone[0].rejected, "720p resolution")

    def test_other_resolutions_stay_rejected(self):
        for title, why in (("A Couple of Lies S01E01 2160p WEB h265-X", "2160p resolution"),
                           ("A Couple of Lies S01E01 480p WEB x264-X", "480p resolution"),
                           ("A Couple of Lies S01E01 WEB x264-X", "unknown resolution")):
            with self.subTest(title):
                raw = {"title": title, "indexer": "x", "seeders": 5, "size": GB}
                self.assertEqual(choose.screen(raw, self.target()).rejected, why)

    def test_720p_ranks_after_1080p(self):
        ranked = choose.rank([choose.screen(r, self.target()) for r in self.results()[1:3]], self.target(), [])
        self.assertEqual([c.release.resolution for c in ranked], [1080, 720])

    def test_sharper(self):
        self.assertTrue(choose.sharper(1080, "A.Couple.of.Lies.S01E01.720p.WEB.h264-X"))
        self.assertFalse(choose.sharper(1080, "A.Couple.of.Lies.S01E01.1080p.WEB.h264-X"))
        self.assertFalse(choose.sharper(720, "A.Couple.of.Lies.S01E01.720p.WEB.h264-X"))
        self.assertFalse(choose.sharper(1080, "A Couple of Lies - S01E01"))  # a renamed file says nothing
        self.assertFalse(choose.sharper(1080, None))

    def test_a_program_posing_as_an_episode_is_rejected(self):
        # seen in Sonarr's queue on live
        raw = {"title": "A Couple of Lies S01E01 The Life 1080p WEB H264-FLUX.exe", "indexer": "x", "seeders": 50, "size": 1500 * 1024 * 1024}
        self.assertEqual(choose.screen(raw, self.target()).rejected, "not a video (fake)")

    def test_without_priors_the_title_wins(self):
        # what Sonarr does: MULTi promises the French dub, nothing says the subtitles are missing
        ranked = choose.rank([choose.screen(r, self.target()) for r in self.results()], self.target(), [])
        self.assertIn("BYOR", choose.pick(ranked).raw["title"])

    def test_known_good_beats_an_unknown_class_average(self):
        # staging, 2026-11-05: an unknown MULTi group (no history) rode the class average to "T1" over GRACE at T3
        multi_files = [prior("X%d" % i, MULTI, tiers.Streams(audio=["french", "swedish"], subs=["english", "french"]))
                       for i in range(40)]
        # one GRACE file of this very title: the strongest evidence there is
        grace = [estimate.Prior("GRACE", PLAIN, None, None, estimate.features(GRACE, "Swedish"), "a couple of lies"),
                 prior("GRACE", PLAIN, GRACE)]
        results = [
            {"title": "Trouble.Echange.S01.MULTi.VFF.1080p.WEB.EAC3.5.1.H265-GL0P", "indexer": "PrivateTracker", "seeders": 20, "size": int(4 * GB)},
            {"title": "A Couple of Lies S01E01 1080p WEB h264-GRACE", "indexer": "PublicTracker", "seeders": 5, "size": 2136323135},
        ]
        target = choose.Target("episode", ["A Couple of Lies", "Trouble echange"], "Swedish", season=1, episode=1,
                               season_episodes=4)
        ranked = choose.rank([choose.screen(r, target) for r in results], target, multi_files + grace)
        gl0p = next(c for c in ranked if "GL0P" in c.raw["title"])
        self.assertFalse(gl0p.estimate.grounded)
        self.assertIn("GRACE", choose.pick(ranked).raw["title"])

    def test_with_priors_grace_wins(self):
        priors = [prior("BYOR", MULTI, BYOR) for _ in range(3)] + [prior("GRACE", PLAIN, GRACE) for _ in range(3)]
        ranked = choose.rank([choose.screen(r, self.target()) for r in self.results()], self.target(), priors)
        best = choose.pick(ranked)
        self.assertIn("GRACE", best.raw["title"])
        self.assertEqual(best.estimate.likely_tier, 3)


if __name__ == "__main__":
    unittest.main()
