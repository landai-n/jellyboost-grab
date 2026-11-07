import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service"))

from jellyboost_grab import config, tiers  # noqa: E402
from jellyboost_grab.settings import Settings, rank_again  # noqa: E402
from jellyboost_grab.store import Store  # noqa: E402


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.conf = config.Conf(max_downloads=3)
        self.settings = Settings(self.conf, self.store)

    def value(self, key):
        return next(s for s in self.settings.get()["settings"] if s["key"] == key)

    def test_a_change_applies_at_once_and_after_a_restart(self):
        self.settings.patch({"autoUpgrade": True, "maxDownloads": 5, "privateSeedHours": 240})
        self.assertEqual((self.conf.auto_upgrade, self.conf.max_downloads, self.conf.private_seed_hours), (True, 5, 240.0))
        conf = config.Conf(max_downloads=3)
        Settings(conf, self.store)
        self.assertEqual((conf.auto_upgrade, conf.max_downloads), (True, 5))
        self.assertTrue(self.value("maxDownloads")["overridden"])
        self.assertEqual(self.value("maxDownloads")["default"], 3)

    def test_null_goes_back_to_the_environment(self):
        self.settings.patch({"maxDownloads": 5})
        self.settings.patch({"maxDownloads": None})
        self.assertEqual(self.conf.max_downloads, 3)
        self.assertFalse(self.value("maxDownloads")["overridden"])

    def test_wrong_values_change_nothing(self):
        for body in ({"maxDownloads": 0}, {"maxDownloads": 2.5}, {"autoUpgrade": "yes"}, {"nope": 1},
                     {"maxDownloads": 4, "privateSeedRatio": "x"}):
            with self.assertRaises(ValueError, msg=body):
                self.settings.patch(body)
        self.assertEqual(self.conf.max_downloads, 3)

    def test_types(self):
        kinds = {s["key"]: s["type"] for s in self.settings.get()["settings"]}
        self.assertEqual((kinds["autoUpgrade"], kinds["maxDownloads"], kinds["privateSeedRatio"], kinds["privateIndexers"]),
                         ("bool", "int", "float", "text"))


class SecretSettings(unittest.TestCase):
    """PrivateTracker's API key: saved from the dashboard, never sent back."""

    def setUp(self):
        self.store = Store(":memory:")
        self.conf = config.Conf()
        self.settings = Settings(self.conf, self.store)

    def shown(self):
        return next(s for s in self.settings.get()["settings"] if s["key"] == "privateTrackerApiKey")

    def test_saved_but_never_shown(self):
        self.assertEqual((self.shown()["type"], self.shown()["isSet"]), ("secret", False))
        got = self.settings.patch({"privateTrackerApiKey": "ptk_s3cret"})
        self.assertEqual(self.conf.private_tracker_api_key, "ptk_s3cret")
        self.assertNotIn("s3cret", repr(got))
        self.assertEqual((self.shown()["value"], self.shown()["isSet"]), ("", True))
        events = self.store.q("SELECT data FROM events WHERE kind='settings'")
        self.assertNotIn("s3cret", repr(events))
        self.assertEqual(events[-1]["data"]["changed"], {"privateTrackerApiKey": "set"})

    def test_cleared(self):
        self.settings.patch({"privateTrackerApiKey": "ptk_s3cret"})
        self.settings.patch({"privateTrackerApiKey": None})
        self.assertEqual((self.conf.private_tracker_api_key, self.shown()["isSet"]), ("", False))


class LadderSettings(unittest.TestCase):
    def setUp(self):
        self.addCleanup(tiers.set_ladder, ("french",), ("english", "french"))
        self.store = Store(":memory:")
        self.conf = config.Conf()
        self.settings = Settings(self.conf, self.store)
        tid = self.store.upsert_title({"kind": "movie", "tmdb_id": 1, "name": "M", "original_language": "japanese",
                                       "wanted": 1, "source": "library"})
        self.fid = self.store.insert("files", {"title_id": tid, "path": "/lib/m.mkv", "state": "current",
                                               "origin": "library", "tier": 4,
                                               "streams": {"audio": ["japanese"], "subs": ["english"]}})

    def test_a_new_list_ranks_every_file_again(self):
        self.settings.patch({"dubLanguages": "fr, es"})
        self.assertEqual((tiers.DUBS, self.conf.dub_languages), (("french", "spanish"), "french, spanish"))
        self.assertEqual(self.store.get("files", self.fid)["tier"], 8)  # no French, Spanish audio, nor French subs
        conf = config.Conf()
        tiers.set_ladder(("french",), ("english", "french"))  # a restart: the stored lists come back
        Settings(conf, self.store)
        self.assertEqual(tiers.DUBS, ("french", "spanish"))
        self.settings.patch({"dubLanguages": None})
        self.assertEqual(self.store.get("files", self.fid)["tier"], 4)

    def test_lists_that_make_no_ladder_change_nothing(self):
        for body in ({"subLanguages": ""}, {"dubLanguages": "klingon"}, {"dubLanguages": "fr, de, it", "subLanguages": "en, fr, sv, da"}):
            with self.assertRaises(ValueError, msg=body):
                self.settings.patch(body)
        self.assertEqual(tiers.SUBS, ("english", "french"))

    def test_the_preview_moves_nothing(self):
        self.assertEqual(rank_again(self.store, dry=True)["floor"], 0)
        got = rank_again(self.store, tiers.make_ladder("french", "french"), dry=True)
        self.assertEqual((got["floor"], got["belowBest"]), (1, 1))  # without French subtitles: below the ladder
        self.assertEqual(self.store.get("files", self.fid)["tier"], 4)


if __name__ == "__main__":
    unittest.main()
