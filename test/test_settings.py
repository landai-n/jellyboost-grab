import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service"))

from jellyboost_grab import config  # noqa: E402
from jellyboost_grab.settings import Settings  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
