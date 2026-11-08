"""API keys never reach the database: search decisions hold Prowlarr's results, whose URLs carry Prowlarr's and
PrivateTracker's keys (the Carrie case study found 180 such rows)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service"))

from jellyboost_grab import search  # noqa: E402
from jellyboost_grab.store import Store  # noqa: E402

PROWLARR, PRIVATE = "prowlarrkey0123456789", "ptk_testkey_abcdef"


def decision():
    url = f"http://prowlarr:9696/12/download?apikey={PROWLARR}&link=abc"
    return {"queue": [{"raw": {"title": "Show.S01E05", "downloadUrl": url,
                               "guid": f"https://private-tracker.example/download/9?apikey={PRIVATE}"}}]}


class Redaction(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.store.secrets.update(prowlarr=lambda: PROWLARR, privatetracker=lambda: PRIVATE)

    def raw(self, sid):
        return self.store.c.execute("SELECT decision FROM searches WHERE id=?", (sid,)).fetchone()[0]

    def add(self, d):
        return self.store.insert("searches", {"title_id": 1, "season": 1, "episode": 5, "at": "x", "reason": "r",
                                              "decision": d, "outcome": "o"})

    def test_keys_are_placeholders_in_the_database_and_values_when_read(self):
        sid = self.add(decision())
        stored = self.raw(sid)
        self.assertNotIn(PROWLARR, stored)
        self.assertNotIn(PRIVATE, stored)
        self.assertIn("@@secret:prowlarr@@", stored)
        self.assertEqual(self.store.get("searches", sid)["decision"], decision())
        self.store.update("searches", sid, {"decision": decision()})
        self.assertNotIn(PRIVATE, self.raw(sid))

    def test_an_unknown_key_is_dropped(self):
        sid = self.add({"url": "https://other.example/x?api_key=zzzzzzzzzz&a=1"})
        self.assertNotIn("zzzzzzzzzz", self.raw(sid))

    def test_earlier_rows_are_redacted_once(self):
        self.store.c.execute("INSERT INTO searches(title_id,season,episode,at,reason,decision,outcome) "
                             "VALUES(1,1,5,'x','r',?,'o')", (search.json.dumps(decision()),))
        self.assertEqual(self.store.redact_stored(), 1)
        self.assertNotIn(PROWLARR, self.raw(1))
        self.assertEqual(self.store.redact_stored(), 0)

    def test_not_redacted_while_a_key_cannot_be_read(self):
        self.store.secrets["privatetracker"] = lambda: (_ for _ in ()).throw(OSError("Prowlarr down"))
        self.assertEqual(self.store.redact_stored(), 0)
        self.assertIsNone(self.store.kv_get("secrets-redacted"))


class RefusedSites(unittest.TestCase):
    def test_401_and_403_are_refusals(self):
        self.assertTrue(search._refused(Exception("api.subdl.com subtitles: HTTP 403: not_authorized")))
        self.assertTrue(search._refused(Exception("HTTP 401: unauthorized")))
        self.assertFalse(search._refused(Exception("HTTP 429: too many")))

    def test_a_refusing_site_shows_in_the_health(self):
        store = Store(":memory:")
        store.kv_put("subtitle-site:Subdl", search.json.dumps({"error": "HTTP 403: not_authorized", "at": "x"}))
        self.assertEqual(search.site_problems(store), ["Subdl: HTTP 403: not_authorized"])


if __name__ == "__main__":
    unittest.main()
