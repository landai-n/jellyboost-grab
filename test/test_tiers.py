import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service"))

from jellyboost_grab import tiers  # noqa: E402


class Household(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, tiers, "HOUSEHOLD", tiers.HOUSEHOLD)

    def test_codes_from_jellyboost(self):
        self.assertEqual(tiers.set_household(["en", "fr"]), ())
        self.assertEqual(tiers.HOUSEHOLD, ("english", "french"))

    def test_empty_keeps_the_current_one(self):
        tiers.set_household([])
        self.assertEqual(tiers.HOUSEHOLD, ("french", "english"))

    def test_a_language_the_ladders_dont_rank_counts_for_coverage(self):
        self.assertEqual(tiers.set_household(["fr", "en", "sv"]), ("swedish",))
        s = tiers.Streams(audio=["french"], subs=["english"])
        self.assertEqual(tiers.covers(s, "french"), ["french", "english"])
        self.assertEqual(tiers.lost(tiers.Streams(audio=["swedish"], subs=["french", "english"]), s, "swedish"),
                         ["swedish"])


if __name__ == "__main__":
    unittest.main()


class LangKey(unittest.TestCase):
    def test_a_region_after_the_language_is_the_language(self):
        self.assertEqual([tiers.lang_key(x) for x in ("French_Canadian", "French_Parisian", "fr-CA", "pt_BR", "eng", "xyz_1")],
                         ["french", "french", "french", "portuguese", "english", "xyz_1"])

