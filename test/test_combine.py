import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service"))

from jellyboost_grab import combine, tiers  # noqa: E402
from jellyboost_grab import estimate as est  # noqa: E402
from jellyboost_grab.choose import Candidate  # noqa: E402
from jellyboost_grab.release import parse  # noqa: E402


def cand(title, audio, subs, lang="swedish", source="probe"):
    c = Candidate({"title": title, "infoHash": title.lower(), "size": 1}, parse(title))
    c.estimate = est.from_streams(tiers.Streams(audio=audio, subs=subs), lang, source)
    return c


class Plan(unittest.TestCase):
    def test_a_dub_from_a_donor(self):
        # DESIGN.md: GRACE's video and English subtitles, BYOR's French dub
        grace = cand("Show.S01E01.1080p.WEB.h264-GRACE", ["swedish", "english"], ["english", "french"])
        byor = cand("Show.S01E01.MULTi.1080p.WEB.EAC3-BYOR", ["swedish", "french"], ["french"])
        p = combine.plan(grace, [grace, byor], "swedish")
        self.assertEqual([(d["title"], d["tracks"], d["sameCut"]) for d in p["donors"]],
                         [(byor.raw["title"], ["fr_audio"], "likely")])
        self.assertEqual((p["likelyTier"], p["carriedOut"]), (1, False))
        self.assertEqual(p["base"]["likelyTier"], grace.estimate.likely_tier)

    def test_tier_1_needs_no_plan(self):
        best = cand("Show.S01E01.MULTi.1080p.WEB-A", ["swedish", "french"], ["english", "french"])
        other = cand("Show.S01E01.1080p.WEB-B", ["swedish"], ["english"])
        self.assertIsNone(combine.plan(best, [best, other], "swedish"))

    def test_no_donor_with_what_is_missing(self):
        base = cand("Show.S01E01.1080p.WEB-A", ["swedish"], ["english"])
        same = cand("Show.S01E01.720p.WEB-B", ["swedish"], ["english"])
        self.assertIsNone(combine.plan(base, [base, same], "swedish"))

    def test_two_donors_at_most(self):
        # a French-only file: the original audio and English subtitles come from elsewhere
        base = cand("Show.S01E01.FRENCH.1080p.BluRay-A", ["french"], [], lang="english")
        vo = cand("Show.S01E01.1080p.BluRay-B", ["english"], [], lang="english")
        subs = cand("Show.S01E01.1080p.WEB-C", ["english"], ["english"], lang="english")
        p = combine.plan(base, [base, vo, subs], "english")
        tracks = sorted(t for d in p["donors"] for t in d["tracks"])
        self.assertIn("en_subs", tracks)
        self.assertIn("orig", tracks)
        self.assertLessEqual(len(p["donors"]), combine.MAX_DONORS)
        self.assertLess(p["likelyTier"], base.estimate.likely_tier)

    def test_same_cut(self):
        a = cand("Film.2020.1080p.BluRay-A", ["swedish"], [])
        self.assertEqual(combine.same_cut(a, cand("Film.2020.2160p.Remux-B", ["french"], [])), "likely")
        self.assertEqual(combine.same_cut(a, cand("Film.2020.HDTV-C", ["french"], [])), "unknown")


if __name__ == "__main__":
    unittest.main()
