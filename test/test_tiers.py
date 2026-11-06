import itertools
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service"))

from jellyboost_grab import tiers  # noqa: E402


def default_ladder(test: unittest.TestCase) -> None:
    test.addCleanup(tiers.set_ladder, ("french",), ("english", "french"))


def old_rank(streams: tiers.Streams, original_language: str) -> int:
    """The ladder before the dashboard's lists (grab 1.5.5), for the comparison."""
    orig = tiers.lang_key(original_language)
    audio = streams.audio
    only_und = len(audio) == 1 and audio[0] == "und"
    ladder = "french" if orig == "french" else "standard"
    has_orig = only_und or (orig not in ("", "und") and orig in audio)
    if orig in ("", "und"):
        has_orig = bool(audio)
    fr_audio = "french" in audio or (ladder == "french" and only_und)
    en, fr = "english" in streams.subs, "french" in streams.subs
    en_audio = "english" in audio or (orig == "english" and only_und)
    if ladder == "french":
        if not fr_audio:
            return 6
        return 1 if en and fr else 2 if en else 3 if fr else 4
    if not has_orig or not en:
        return 5 if en_audio else 6
    if fr_audio:
        return 1 if fr else 2
    return 3 if fr else 4


class Ladder(unittest.TestCase):
    def setUp(self):
        default_ladder(self)

    def test_the_default_lists_give_the_old_ladder(self):
        langs = ["english", "french", "japanese", "und"]
        for orig in ("english", "french", "japanese", "", "und"):
            for n in range(0, 4):
                for audio in itertools.combinations(langs, n):
                    for subs in itertools.chain.from_iterable(itertools.combinations(["english", "french"], k)
                                                              for k in range(3)):
                        s = tiers.Streams(audio=list(audio), subs=list(subs))
                        self.assertEqual(tiers.measure(s, orig).tier, old_rank(s, orig), (orig, audio, subs))
        self.assertEqual((tiers.LAST, tiers.FLOOR), (5, 6))

    def test_a_second_dub_language_adds_a_want(self):
        tiers.set_ladder(["french", "spanish"], ["english", "french"])
        self.assertEqual((tiers.LAST, tiers.FLOOR), (9, 10))
        m = lambda audio, subs, orig="japanese": tiers.measure(tiers.Streams(audio=audio, subs=subs), orig).tier  # noqa: E731
        self.assertEqual(m(["japanese", "french", "spanish"], ["english", "french"]), 1)
        self.assertEqual(m(["japanese", "french"], ["english", "french"]), 3)    # missing Spanish audio
        self.assertEqual(m(["japanese", "spanish"], ["english", "french"]), 5)   # missing French audio weighs more
        self.assertEqual(m(["japanese"], ["english"]), 8)
        self.assertEqual(m(["spanish", "french"], ["english", "french"], "spanish"), 1)  # a Spanish film: no Spanish dub
        self.assertEqual(m(["spanish"], ["english", "french"], "spanish"), 5)    # ... the French one is still wanted
        self.assertEqual(m(["japanese"], ["french"]), 10)                        # English subtitles are required

    def test_lists_are_checked(self):
        with self.assertRaises(ValueError):
            tiers.set_ladder(["french"], [])
        with self.assertRaises(ValueError):
            tiers.set_ladder(["klingon"], ["english"])
        with self.assertRaises(ValueError):
            tiers.set_ladder("fr, de, it, es", "en, fr, sv")
        tiers.set_ladder("fr", "en, fr")  # codes and a comma-separated text
        self.assertEqual((tiers.DUBS, tiers.SUBS), (("french",), ("english", "french")))

    def test_without_a_dub_its_tiers_are_out_of_reach(self):
        t = {"original_language": "english", "dubs": {"french": {"seen": "none"}}}
        self.assertEqual([tiers.effective_of(x, t) for x in (1, 2, 3, 4, 5, 6)], [1, 2, 1, 2, 5, 6])
        t["dubs"]["french"]["mark"] = "exists"  # the administrator knows better
        self.assertEqual(tiers.effective_of(3, t), 3)
        self.assertEqual(tiers.effective_of(3, {"original_language": "english"}), 3)

    def test_dubs_json_leaves_out_the_original_language(self):
        tiers.set_ladder(["french", "spanish"], ["english"])
        t = {"original_language": "spanish", "dubs": {"french": {"mark": "none", "seen": "yes"}}}
        self.assertEqual(tiers.dubs_json(t), [{"language": "french", "value": "none", "mark": "none", "seen": "yes"}])


class Household(unittest.TestCase):
    def setUp(self):
        default_ladder(self)

    def test_the_ladder_languages_are_the_household(self):
        self.assertEqual(tiers.HOUSEHOLD, ("french", "english"))
        tiers.set_ladder(["french"], ["english", "swedish"])
        self.assertEqual(tiers.HOUSEHOLD, ("french", "english", "swedish"))

    def test_jellyboost_languages_beyond_the_ladder_are_only_reported(self):
        self.assertEqual(tiers.beyond_ladder(["fr", "en", "sv"]), ("swedish",))
        s = tiers.Streams(audio=["french"], subs=["english"])
        self.assertEqual(tiers.covers(s, "french"), ["french", "english"])


class LangKey(unittest.TestCase):
    def test_a_region_after_the_language_is_the_language(self):
        self.assertEqual([tiers.lang_key(x) for x in ("French_Canadian", "French_Parisian", "fr-CA", "pt_BR", "eng", "xyz_1")],
                         ["french", "french", "french", "portuguese", "english", "xyz_1"])


if __name__ == "__main__":
    unittest.main()
