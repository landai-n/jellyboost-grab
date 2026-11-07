import json
import os
import sys
import unittest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service"))
sys.path.insert(0, HERE)

import test_importer  # noqa: E402
from jellyboost_grab import choose, combine, estimate as est  # noqa: E402
from jellyboost_grab.align import AlignJobs  # noqa: E402
from jellyboost_grab.dubbing import Dubber  # noqa: E402
from jellyboost_grab.release import parse  # noqa: E402

PLAIN = test_importer.PLAIN  # Swedish audio, English subtitles: T4
DUBBED = {"audio": ["swedish", "french"], "subs": ["english"]}  # T2


def cand(title, p, grounded=True, size=2 * 10 ** 9, indexer="idx"):
    c = choose.Candidate({"title": title, "indexer": indexer, "size": size, "infoHash": title}, parse(title))
    full = {"orig": 0.1, "fr_audio": 0.1, "en_audio": 0.1, "en_subs": 0.1, "fr_subs": 0.1, **p}
    c.estimate = est.Estimate(full, 4.0, 4, 0.1, "nfo" if grounded else "title")
    return c


class Plan(unittest.TestCase):
    current = {"id": 9, "streams": PLAIN, "tier": 4, "scene_name": "Movie.2020.1080p.WEB-GRP"}

    def test_a_release_with_the_missing_french_audio_is_the_donor(self):
        p = combine.dub_plan(self.current, [cand("Movie.2020.1080p.WEB-X", {}),
                                            cand("Movie.2020.MULTi.1080p.WEB-Y", {"fr_audio": 0.9})], "swedish")
        self.assertEqual([(d["title"], d["language"], d["reachesTier"]) for d in p["donors"]],
                         [("Movie.2020.MULTi.1080p.WEB-Y", "french", 2)])

    def test_checked_same_source_public_and_small_come_first(self):
        donors = [cand("Movie.2020.MULTi.1080p.BluRay-A", {"fr_audio": 0.9}),
                  cand("Movie.2020.MULTi.1080p.WEB-B", {"fr_audio": 0.9}, size=9 * 10 ** 9),
                  cand("Movie.2020.MULTi.1080p.WEB-C", {"fr_audio": 0.9}, indexer="PrivateTracker"),
                  cand("Movie.2020.MULTi.1080p.WEB-D", {"fr_audio": 0.9}, grounded=False)]
        p = combine.dub_plan(self.current, donors, "swedish")
        self.assertEqual([d["title"][-1] for d in p["donors"]], ["C", "B", "A"])  # C is smaller than B

    def test_a_release_with_the_missing_subtitles_is_a_donor_after_the_dubs(self):
        p = combine.dub_plan(self.current, [cand("Movie.2020.VOSTFR.1080p.WEB-S", {"fr_subs": 0.9}),
                                            cand("Movie.2020.MULTi.1080p.WEB-Y", {"fr_audio": 0.9})], "swedish")
        self.assertEqual([(d["title"][-1], d["track"], d["language"], d["reachesTier"]) for d in p["donors"]],
                         [("Y", "audio", "french", 2), ("S", "subs", "french", 3)])
        p = combine.dub_plan(self.current, [cand("Movie.2020.MULTi.1080p.WEB-Y", {"fr_audio": 0.9})], "swedish",
                             kinds=("subs",))
        self.assertIsNone(p)

    def test_nothing_when_no_audio_would_help(self):
        full = {**self.current, "streams": test_importer.FULL, "tier": 1}
        self.assertIsNone(combine.dub_plan(full, [cand("M.2020.MULTi-Y", {"fr_audio": 0.9})], "swedish"))
        self.assertIsNone(combine.dub_plan(self.current, [cand("M.2020-Y", {"fr_audio": 0.2})], "swedish"))


class FakeJobs:
    def __init__(self):
        self.submitted, self.answers, self.cancelled = [], {}, []

    def submit(self, jid, args):
        self.submitted.append((jid, args))

    def result(self, jid):
        return self.answers.pop(jid, None)

    def cancel(self, jid):
        self.cancelled.append(jid)


class FakeSearcher:
    def __init__(self):
        self.next = []

    def grab_donor(self, search_id, episode_ids):
        self.next.append((search_id, episode_ids))
        return None


class DubberBase(test_importer.Base):
    """The dubber over a T4 file (Swedish audio, English subtitles in a file next to it)."""
    def setUp(self):
        super().setUp()
        self.conf.combine_dir = os.path.join(self.tmp.name, "combine")
        self.jobs, self.searcher, self.done = FakeJobs(), FakeSearcher(), []
        lib = type("L", (), {"measure_file": lambda s, path, title, ep: self.measure(path, title, ep)})()
        self.dub = Dubber(self.conf, self.store, self.jobs, self.imp, lib, self.searcher,
                          on_done=lambda tid, eps: self.done.append((tid, eps)), clock=lambda: 1000.0)
        self.path = os.path.join(self.lib, "movies/Movie (2020)/Movie.2020.1080p.WEB-GRP.mkv")
        self.fid = self.add_current(self.movie, None, self.path, PLAIN,
                                    folder_files=[self.path[:-4] + ".en.srt"])

    def state(self):
        return self.store.get("downloads", self.did)["state"]


class Flow(DubberBase):
    def setUp(self):
        super().setUp()
        self.did = self.download(self.movie, [], [("Movie.2020.MULTi.1080p.WEB-Y.mkv", "video")],
                                 release="Movie.2020.MULTi.1080p.WEB-Y")
        self.store.update("downloads", self.did, {"purpose": "donor", "search_id": 5})
        self.store.kv_put(f"dub:{self.did}", json.dumps({"language": "french", "fileId": self.fid, "reachesTier": 2}))

    def test_check_merge_measure_and_swap(self):
        self.dub.step()
        (jid, args), = self.jobs.submitted
        self.assertEqual((self.state(), args[:3], args[-4:]), ("importing", ["dub-check", "--kept", self.path],
                                                                ["--ref-lang", "swedish", "--dub-lang", "french"]))
        self.dub.step()  # no answer yet
        self.assertEqual(len(self.jobs.submitted), 1)
        self.jobs.answers[jid] = {"exit": 0, "result": {"ok": True, "decision": "merge", "offset": 1.25, "ratio": 1.0}}
        self.dub.step()
        jid2, args2 = self.jobs.submitted[1]
        out = args2[args2.index("--out") + 1]
        self.assertEqual(args2[args2.index("--offset") + 1], "1.25")
        test_importer.put(out, b"merged")
        self.measures[os.path.basename(out)] = {"streams": DUBBED}
        self.jobs.answers[jid2] = {"exit": 0, "result": {"ok": True}}
        self.dub.step()
        self.assertEqual(self.state(), "imported")
        new = self.store.current_file(self.movie["id"], None)
        self.assertEqual((new["path"], new["tier"], new["origin"]), (self.path, 2, "combined"))
        self.assertEqual(open(self.path, "rb").read(), b"merged")
        self.assertTrue(os.path.exists(self.path[:-4] + ".en.srt"))  # the subtitle file stays next to it
        self.assertEqual(self.store.get("files", self.fid)["state"], "replaced")
        self.assertEqual(self.done, [(self.movie["id"], [])])
        self.assertFalse(os.path.exists(os.path.dirname(out)))
        restored = self.imp.restore(self.fid)  # the old file comes back with its subtitle file
        self.assertEqual(restored["state"], "current")
        self.assertTrue(os.path.exists(self.path[:-4] + ".en.srt"))

    def test_a_rejected_check_blocklists_the_donor_and_tries_the_next(self):
        self.dub.step()
        jid = self.jobs.submitted[0][0]
        self.jobs.answers[jid] = {"exit": 0, "result": {"ok": False, "reason": "the offset jumps: a different cut"}}
        self.dub.step()
        self.assertEqual(self.state(), "rejected")
        self.assertIn("different cut", self.store.get("downloads", self.did)["error"])
        self.assertTrue(self.store.blocked(self.movie["id"]))
        self.assertEqual(self.searcher.next, [(5, [])])
        self.assertEqual(self.done, [(self.movie["id"], [])])  # no donor left: the upgrade asked for is over
        self.assertEqual(self.store.current_file(self.movie["id"], None)["id"], self.fid)

    def test_a_merged_file_no_better_is_not_swapped(self):
        self.dub.step()
        self.jobs.answers[self.jobs.submitted[0][0]] = {"exit": 0, "result": {"ok": True, "offset": 0.0}}
        self.dub.step()
        jid2, args2 = self.jobs.submitted[1]
        out = args2[args2.index("--out") + 1]
        test_importer.put(out, b"merged")
        self.measures[os.path.basename(out)] = {"streams": PLAIN}  # the French track did not show up
        self.jobs.answers[jid2] = {"exit": 0, "result": {"ok": True}}
        self.dub.step()
        self.assertEqual(self.state(), "rejected")
        self.assertEqual(self.store.current_file(self.movie["id"], None)["id"], self.fid)

    def test_the_worker_not_answering_fails_the_donor(self):
        self.dub.step()
        self.dub._clock = lambda: 1000.0 + self.conf.align_hours * 3600 + 1
        self.dub.step()
        self.assertIn("did not answer", self.store.get("downloads", self.did)["error"])

    def test_the_file_changing_meanwhile_fails_the_donor(self):
        self.store.update("files", self.fid, {"state": "replaced"})
        self.dub.step()
        self.assertEqual(self.state(), "rejected")
        self.assertEqual(self.jobs.submitted, [])


class SubsFlow(DubberBase):
    """A subtitle donor: its French subtitle lined up and saved next to the file."""
    def setUp(self):
        super().setUp()
        self.did = self.download(self.movie, [], [("Movie.2020.VOSTFR.1080p.WEB-S.mkv", "video"),
                                                  ("Subs/French.srt", "sub")], release="Movie.2020.VOSTFR.1080p.WEB-S")
        self.store.update("downloads", self.did, {"purpose": "donor", "search_id": 5})
        self.store.kv_put(f"dub:{self.did}", json.dumps({"track": "subs", "language": "french", "fileId": self.fid,
                                                          "reachesTier": 3}))

    def answer(self, streams, ok=True):
        self.dub.step()
        (jid, args), = self.jobs.submitted
        out = args[args.index("--out") + 1]
        test_importer.put(out, b"1\n00:00:01,000 --> 00:00:02,000\nBonjour\n")
        self.measures[os.path.basename(self.path)] = {"streams": streams}
        self.jobs.answers[jid] = {"exit": 0, "result": {"ok": ok, "method": "alass", "shift": 2.0, "reason": "off"}}
        self.dub.step()
        return args

    def test_lined_up_and_saved_next_to_the_file(self):
        args = self.answer({"audio": ["swedish"], "subs": ["english", "french"]})
        self.assertEqual(args[:5], ["subs-align", "--video", self.path, "--sub", args[4]])
        self.assertTrue(args[4].endswith("Subs/French.srt"))  # the torrent's subtitle file, not the video
        self.assertEqual(args[-2:], ["--lang", "french"])
        self.assertEqual(self.state(), "imported")
        side = self.path[:-4] + ".fr.srt"
        self.assertIn(b"Bonjour", open(side, "rb").read())
        f = self.store.get("files", self.fid)
        self.assertEqual((f["state"], f["tier"], f["streams"]["subs"]), ("current", 3, ["english", "french"]))
        ev = self.store.q("SELECT * FROM events WHERE kind='combined'")[0]["data"]
        self.assertEqual((ev["track"], ev["language"], ev["path"], ev["check"]["method"]), ("subs", "french", side, "alass"))
        self.assertEqual(self.done, [(self.movie["id"], [])])

    def test_a_subtitle_that_does_not_line_up_is_not_saved(self):
        self.answer({"audio": ["swedish"], "subs": ["english"]}, ok=False)
        self.assertEqual(self.state(), "rejected")
        self.assertFalse(os.path.exists(self.path[:-4] + ".fr.srt"))
        self.assertEqual(self.searcher.next, [(5, [])])

    def test_no_better_with_it_removes_it(self):
        self.answer({"audio": ["swedish"], "subs": ["english"]})  # the French subtitle did not count
        self.assertEqual(self.state(), "rejected")
        self.assertFalse(os.path.exists(self.path[:-4] + ".fr.srt"))
        self.assertEqual(self.store.get("files", self.fid)["tier"], 4)

    def test_without_a_subtitle_file_the_video_is_the_source(self):
        os.remove([f["path"] for f in importer_files(self.store, self.did) if f["kind"] == "sub"][0])
        self.dub.step()
        (_, args), = self.jobs.submitted
        self.assertTrue(args[4].endswith("Movie.2020.VOSTFR.1080p.WEB-S.mkv"))


def importer_files(store, did):
    return json.loads(store.kv_get(f"dl:{did}:files"))


class Jobs(unittest.TestCase):
    def test_submit_result_and_heartbeat(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            jobs = AlignJobs(d, clock=lambda: 1000.0)
            self.assertIsNone(jobs.worker())
            jobs.submit("a", ["version"])
            self.assertEqual(json.load(open(os.path.join(d, "a.job.json"))), {"args": ["version"]})
            self.assertIsNone(jobs.result("a"))
            json.dump({"exit": 0, "result": {"ok": True}}, open(os.path.join(d, "a.result.json"), "w"))
            self.assertEqual(jobs.result("a")["exit"], 0)
            self.assertIsNone(jobs.result("a"))  # read once
            json.dump({"at": 950.0, "version": "1.1.0"}, open(os.path.join(d, "worker.json"), "w"))
            self.assertTrue(jobs.worker()["alive"])
            json.dump({"at": 700.0, "version": "1.1.0"}, open(os.path.join(d, "worker.json"), "w"))
            self.assertFalse(jobs.worker()["alive"])


if __name__ == "__main__":
    unittest.main()
