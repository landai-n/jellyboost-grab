import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service"))

from jellyboost_grab import tiers  # noqa: E402
from jellyboost_grab import importer  # noqa: E402
from jellyboost_grab.config import Conf  # noqa: E402
from jellyboost_grab.store import Store  # noqa: E402

TITLE = "Movie.2020.1080p.WEB-GRP"
FULL = {"audio": ["swedish", "french"], "subs": ["english", "french"]}      # T1 on the standard ladder
PLAIN = {"audio": ["swedish"], "subs": ["english"]}                         # T4


def put(path, data=b"x" * 100):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


class FakeJellyfin:
    def __init__(self):
        self.refreshed = []

    def refresh(self, paths):
        self.refreshed.append(list(paths))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.lib, self.dls = os.path.join(root, "lib"), os.path.join(root, "dl")
        os.makedirs(self.lib)
        self.conf = Conf(library=self.lib, library_jellyfin="/media", undo_dir=os.path.join(self.lib, ".undo"),
                         downloads_local=self.dls, downloads_deluge=self.dls)
        self.store = Store(":memory:")
        self.addCleanup(self.store.c.close)
        self.jf = FakeJellyfin()
        self.measures = {}
        self.imp = importer.Importer(self.conf, self.store, None, self.jf, measure=self.measure)
        self.movie = self.store.get("titles", self.store.upsert_title(
            {"kind": "movie", "tmdb_id": 1, "name": "Movie", "year": 2020, "original_language": "swedish"}))
        self.series = self.store.get("titles", self.store.upsert_title(
            {"kind": "series", "tmdb_id": 2, "name": "Show", "original_language": "swedish"}))
        self.eps = {n: self.store.upsert_episode(self.series["id"], 1, n, {"wanted": 1}) for n in (1, 2)}

    def measure(self, path, title, episode_id):
        m = self.measures.get(os.path.basename(path), {"streams": FULL})
        return {"streams": dict(m["streams"]), "duration": m.get("duration", 6000.0), "video": m.get("video", True)}

    def download(self, title, episode_ids, files, release=TITLE, likely=None):
        did = self.store.insert("downloads", {
            "title_id": title["id"], "episode_ids": episode_ids, "purpose": "missing", "grp": "GRP", "indexer": "idx",
            "info_hash": "abc", "release": {"title": release, "infoHash": "abc"}, "state": "completed", "added_at": "x",
            "expected": {"likelyTier": likely} if likely else None})
        saved = []
        for rel, kind in files:
            saved.append({"path": put(os.path.join(self.dls, release, rel)), "size": 100, "kind": kind})
        self.store.kv_put(f"dl:{did}:files", importer.dl.json.dumps(saved))
        return did

    def add_current(self, title, ep, path, streams, duration=6000.0, folder_files=()):
        put(path)
        for extra in folder_files:
            put(extra)
        tier = tiers.measure(tiers.Streams(**streams), title["original_language"]).tier
        return self.store.insert("files", {"title_id": title["id"], "episode_id": ep, "path": path, "size": 100,
                                          "streams": streams, "tier": tier, "duration": duration, "origin": "library",
                                          "state": "current", "scene_name": os.path.basename(path)})


class Run(Base):
    def test_missing_movie_imported_with_sidecar(self):
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video"), ("Subs/English.srt", "sub"), ("Subs/fr_forced.srt", "sub")],
                            likely=1)
        r = self.imp.run(did)
        self.assertEqual(r["state"], "imported")
        folder = os.path.join(self.lib, "movies", "Movie (2020) [tmdbid-1]")
        self.assertEqual(sorted(os.listdir(folder)), [f"{TITLE}.en.srt", f"{TITLE}.fr.forced.srt", f"{TITLE}.mkv"])
        f = self.store.current_file(self.movie["id"], None)
        self.assertEqual((f["path"], f["origin"], f["download_id"], f["tier"], f["scene_name"]),
                         (os.path.join(folder, f"{TITLE}.mkv"), "grab", did, 1, TITLE))
        self.assertEqual(self.store.get("downloads", did)["state"], "imported")
        self.assertEqual(self.jf.refreshed, [["/media/movies/Movie (2020) [tmdbid-1]"]])
        self.assertEqual(self.store.events()[-1]["kind"], "imported")
        rel = self.store.reliability("group")["group:grp"]
        self.assertEqual((rel["imported"], rel["honest"], rel["overpromised"]), (1, 1, 0))
        self.assertTrue(os.path.exists(os.path.join(self.dls, TITLE, f"{TITLE}.mkv")))  # copied, not moved

    def test_archived_meanwhile_is_rejected_and_the_library_left_alone(self):
        # Jellyboost archived the title at night while its upgrade downloaded
        class Lib:
            def archived_now(self, title_id, episode_ids=None):
                return True
        self.imp.library = Lib()
        did = self.download(self.movie, [], [(TITLE + ".mkv", "video")])
        out = self.imp.run(did)
        self.assertEqual(out["state"], "rejected")
        self.assertIn("archived meanwhile", self.store.get("downloads", did)["error"])
        self.assertEqual(os.listdir(self.lib), [])

    def test_overpromised(self):
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")], likely=1)
        self.measures[f"{TITLE}.mkv"] = {"streams": PLAIN}
        self.imp.run(did)
        self.assertEqual(self.store.reliability("group")["group:grp"]["overpromised"], 1)

    def test_sidecar_languages_count_for_the_tier(self):
        self.measures[f"{TITLE}.mkv"] = {"streams": {"audio": ["swedish", "french"], "subs": []}}
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video"), ("English.srt", "sub"), ("French.srt", "sub")])
        self.imp.run(did)
        self.assertEqual(self.store.current_file(self.movie["id"], None)["tier"], 1)

    def test_upgrade_moves_old_file_and_sidecars_to_undo(self):
        folder = os.path.join(self.lib, "movies", "Movie (2020)")
        old = os.path.join(folder, "Movie.2020.720p.HDTV-OLD.mkv")
        old_id = self.add_current(self.movie, None, old, PLAIN, folder_files=[old[:-3] + "en.srt"])
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.assertEqual(self.imp.run(did)["state"], "imported")
        undo = os.path.join(self.conf.undo_dir, str(old_id))
        self.assertEqual(sorted(os.listdir(undo)), ["Movie.2020.720p.HDTV-OLD.en.srt", "Movie.2020.720p.HDTV-OLD.mkv"])
        self.assertEqual(os.listdir(folder), [f"{TITLE}.mkv"])
        o = self.store.get("files", old_id)
        self.assertEqual((o["state"], o["undo_path"]), ("replaced", undo))
        self.assertTrue(o["replaced_at"])
        self.assertEqual(self.store.current_file(self.movie["id"], None)["origin"], "grab")
        self.assertEqual(self.store.events()[-1]["kind"], "upgraded")

    def test_same_path_replacement(self):
        folder = os.path.join(self.lib, "movies", "Movie (2020)")
        old = os.path.join(folder, f"{TITLE}.mkv")
        old_id = self.add_current(self.movie, None, old, PLAIN)
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.assertEqual(self.imp.run(did)["state"], "imported")
        self.assertTrue(os.path.exists(os.path.join(self.conf.undo_dir, str(old_id), f"{TITLE}.mkv")))
        self.assertEqual(self.store.get("files", old_id)["state"], "replaced")
        self.assertEqual(self.store.current_file(self.movie["id"], None)["path"], old)

    def test_not_better_is_rejected_and_blocklisted(self):
        folder = os.path.join(self.lib, "movies", "Movie (2020)")
        old = os.path.join(folder, "old.mkv")
        self.add_current(self.movie, None, old, FULL)
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.measures[f"{TITLE}.mkv"] = {"streams": PLAIN}
        r = self.imp.run(did)
        self.assertEqual(r["state"], "rejected")
        self.assertEqual(os.listdir(folder), ["old.mkv"])
        self.assertEqual(self.store.get("downloads", did)["state"], "rejected")
        self.assertIn("abc", self.store.blocked(self.movie["id"]))
        b = self.store.one("SELECT * FROM blocklist WHERE key='abc'")
        self.assertEqual(b["streams"], PLAIN | {})
        self.assertEqual(self.store.reliability("group")["group:grp"]["blocklisted"], 1)
        self.assertEqual(self.store.events()[-1]["kind"], "rejected")
        self.assertEqual(self.jf.refreshed, [])

    def test_wrong_duration_rejected(self):
        folder = os.path.join(self.lib, "movies", "Movie (2020)")
        self.add_current(self.movie, None, os.path.join(folder, "old.mkv"), PLAIN, duration=6000)
        self.measures[f"{TITLE}.mkv"] = {"streams": FULL, "duration": 5000.0}
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        r = self.imp.run(did)
        self.assertEqual(r["state"], "rejected")
        self.assertIn("duration", r["reason"])

    def test_long_episode_against_the_typical_runtime(self):
        # TMDB lists a double-length episode at the series' usual 43 min: an 86-min file is that episode
        self.store.update("titles", self.series["id"], {"runtime": 43})
        rel = "Show.S01E01.1080p.WEB-GRP"
        for minutes, state in ((86, "imported"), (120, "rejected"), (30, "rejected")):
            with self.subTest(minutes=minutes):
                self.store.x("DELETE FROM files")
                self.measures[f"{rel}.mkv"] = {"streams": FULL, "duration": minutes * 60.0}
                did = self.download(self.series, [self.eps[1]], [(f"{rel}.mkv", "video")], release=rel)
                self.assertEqual(self.imp.run(did)["state"], state)

    def test_long_movie_still_rejected_against_its_runtime(self):
        self.store.update("titles", self.movie["id"], {"runtime": 100})
        self.measures[f"{TITLE}.mkv"] = {"streams": FULL, "duration": 150 * 60.0}
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.assertEqual(self.imp.run(did)["state"], "rejected")

    def test_missing_item_accepts_any_file_with_video(self):
        self.measures[f"{TITLE}.mkv"] = {"streams": {"audio": ["english"], "subs": []}}
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.assertEqual(self.imp.run(did)["state"], "imported")

    def test_new_folders_carry_year_and_tmdb_id(self):
        """Jellyfin looks a tagged folder up by its TMDB id instead of guessing from the name."""
        self.store.update("titles", self.series["id"], {"year": 2026})
        series = self.store.get("titles", self.series["id"])
        self.assertEqual(self.imp.dest_dir(series, {"season": 1}, None),
                         os.path.join(self.lib, "series", "Show (2026) [tmdbid-2]", "Season 1"))
        self.assertEqual(self.imp.dest_dir(self.movie, None, None), os.path.join(self.lib, "movies", "Movie (2020) [tmdbid-1]"))

    def test_untagged_folder_already_there_is_kept(self):
        """A folder made before 1.14.0 is reused, never doubled by a tagged one."""
        self.store.update("titles", self.series["id"], {"year": 2026})
        series = self.store.get("titles", self.series["id"])
        os.makedirs(os.path.join(self.lib, "series", "Show", "Season 01"))
        os.makedirs(os.path.join(self.lib, "movies", "Movie (2020)"))
        self.assertEqual(self.imp.dest_dir(series, {"season": 1}, None), os.path.join(self.lib, "series", "Show", "Season 01"))
        self.assertEqual(self.imp.dest_dir(self.movie, None, None), os.path.join(self.lib, "movies", "Movie (2020)"))

    def test_no_video_stream_rejected(self):
        self.measures[f"{TITLE}.mkv"] = {"streams": FULL, "video": False}
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.assertEqual(self.imp.run(did)["state"], "rejected")

    def test_pack_imports_what_is_better_and_keeps_layout(self):
        s1 = os.path.join(self.lib, "series", "Show", "Season 1", "Show.S01E01.old.mkv")
        self.add_current(self.series, self.eps[1], s1, FULL)
        rel = "Show.S01.1080p.WEB-GRP"
        files = [(f"Show.S01E01.1080p.WEB-GRP.mkv", "video"), ("Show.S01E02.1080p.WEB-GRP.mkv", "video"),
                 ("Subs/Show.S01E02.1080p.WEB-GRP/2_French.srt", "sub")]
        did = self.download(self.series, [self.eps[1], self.eps[2]], files, release=rel)
        self.measures["Show.S01E01.1080p.WEB-GRP.mkv"] = {"streams": PLAIN}
        r = self.imp.run(did)
        self.assertEqual(r, {"state": "imported", "imported": 1, "rejected": 1})
        season = os.path.join(self.lib, "series", "Show", "Season 1")
        self.assertEqual(sorted(os.listdir(season)), ["Show.S01E01.old.mkv", "Show.S01E02.1080p.WEB-GRP.fr.srt",
                                                      "Show.S01E02.1080p.WEB-GRP.mkv"])
        self.assertEqual(self.store.current_file(self.series["id"], self.eps[2])["episode_id"], self.eps[2])
        self.assertEqual(self.store.get("downloads", did)["state"], "imported")
        self.assertEqual(self.store.blocked(self.series["id"]), set())
        self.assertEqual(len(self.store.get("downloads", did)["measured"]), 2)

    def season(self, streams1, streams2, group="OLD"):
        d = os.path.join(self.lib, "series", "Show", "Season 1")
        for n, st in ((1, streams1), (2, streams2)):
            self.add_current(self.series, self.eps[n], os.path.join(d, f"Show.S01E0{n}.1080p.WEB-{group}.mkv"), st)
        return d

    def upgrade(self, episode_ids, files, release, grp="GRP"):
        did = self.download(self.series, episode_ids, files, release=release)
        self.store.update("downloads", did, {"purpose": "upgrade", "grp": grp})
        return did

    def test_season_pack_upgrade_is_all_or_nothing(self):
        # E01 would get better, E02 worse: importing only E01 would split the season, so nothing is imported
        self.season(PLAIN, FULL)
        rel = "Show.S01.1080p.WEB-GRP"
        did = self.upgrade([self.eps[1], self.eps[2]], [("Show.S01E01.1080p.WEB-GRP.mkv", "video"),
                                                        ("Show.S01E02.1080p.WEB-GRP.mkv", "video")], rel)
        self.measures["Show.S01E02.1080p.WEB-GRP.mkv"] = {"streams": PLAIN}
        r = self.imp.run(did)
        self.assertEqual(r["state"], "rejected")
        self.assertIn("would not stay one release: S01E02", r["reason"])
        self.assertIn("OLD", self.store.current_file(self.series["id"], self.eps[1])["path"])

    def test_season_pack_upgrade_brings_the_equal_episodes_along(self):
        self.season(PLAIN, FULL)
        did = self.upgrade([self.eps[1], self.eps[2]], [("Show.S01E01.1080p.WEB-GRP.mkv", "video"),
                                                        ("Show.S01E02.1080p.WEB-GRP.mkv", "video")], "Show.S01.1080p.WEB-GRP")
        self.assertEqual(self.imp.run(did), {"state": "imported", "imported": 2, "rejected": 0})
        for n in (1, 2):
            self.assertIn("GRP", self.store.current_file(self.series["id"], self.eps[n])["path"])

    def test_an_upgrade_from_another_group_moves_the_season_and_the_rest_follows(self):
        self.season(PLAIN, FULL)
        self.store.x("INSERT INTO schedule (title_id, season, episode, next_at, attempts) VALUES (?, 1, 2, '2099-01-01', 0)",
                     (self.series["id"],))
        did = self.upgrade([self.eps[1]], [("Show.S01E01.1080p.WEB-GRP.mkv", "video")], "Show.S01E01.1080p.WEB-GRP")
        self.assertEqual(self.imp.run(did)["state"], "imported")
        self.assertEqual(self.store.kv_get(f"season:{self.series['id']}:1"), "grp")
        self.assertLess(self.store.one("SELECT next_at FROM schedule WHERE episode=2")["next_at"], "2099")
        # E02 is T1 already: GRP's E02 at the same tier is imported, for the season to be one release
        did = self.upgrade([self.eps[2]], [("Show.S01E02.1080p.WEB-GRP.mkv", "video")], "Show.S01E02.1080p.WEB-GRP")
        self.assertEqual(self.imp.run(did)["state"], "imported")
        self.assertIn("GRP", self.store.current_file(self.series["id"], self.eps[2])["path"])

    def test_series_folder_and_existing_season_dir(self):
        folder = os.path.join(self.lib, "series", "Show (Old)")
        os.makedirs(os.path.join(folder, "Season 01"))
        self.store.update("titles", self.series["id"], {"folder": folder})
        did = self.download(self.series, [self.eps[1]], [("Show.S01E01.1080p.WEB-GRP.mkv", "video")], release="Show.S01E01.1080p.WEB-GRP")
        self.imp.run(did)
        self.assertEqual(os.listdir(os.path.join(folder, "Season 01")), ["Show.S01E01.1080p.WEB-GRP.mkv"])
        self.assertEqual(self.jf.refreshed, [["/media/series/Show (Old)/Season 01"]])

    def test_unmappable_file_in_series_is_rejected(self):
        did = self.download(self.series, [self.eps[1], self.eps[2]], [("random.mkv", "video")])
        self.assertEqual(self.imp.run(did)["state"], "rejected")

    def test_single_wanted_episode_maps_odd_file_name(self):
        did = self.download(self.series, [self.eps[2]], [("whatever.1080p.mkv", "video")], release="Show.S01E02.1080p.WEB-GRP")
        self.assertEqual(self.imp.run(did)["state"], "imported")
        self.assertEqual(self.store.current_file(self.series["id"], self.eps[2])["scene_name"], "whatever.1080p")

    def test_obfuscated_movie_file_name_uses_release_title(self):
        did = self.download(self.movie, [], [("abc-mv.mkv", "video")])
        self.imp.run(did)
        self.assertEqual(self.store.current_file(self.movie["id"], None)["scene_name"], TITLE)

    def test_import_root(self):
        self.conf.import_root = os.path.join(self.tmp.name, "test-root")
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.imp.run(did)
        self.assertTrue(os.path.exists(os.path.join(self.conf.import_root, "movies", "Movie (2020) [tmdbid-1]", f"{TITLE}.mkv")))
        self.assertFalse(os.path.exists(os.path.join(self.lib, "movies")))
        self.assertEqual(self.jf.refreshed, [])

    def test_import_root_maps_title_folder(self):
        self.conf.import_root = os.path.join(self.tmp.name, "test-root")
        self.store.update("titles", self.movie["id"], {"folder": os.path.join(self.lib, "movies", "Movie Old")})
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.imp.run(did)
        self.assertTrue(os.path.exists(os.path.join(self.conf.import_root, "movies", "Movie Old", f"{TITLE}.mkv")))

    def test_dry_run(self):
        self.conf.dry_run = True
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.assertTrue(self.imp.run(did)["dryRun"])
        self.assertEqual(self.store.get("downloads", did)["state"], "completed")
        self.assertFalse(os.path.exists(os.path.join(self.lib, "movies")))

    def test_not_enough_space_fails_without_copy(self):
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        with mock.patch("shutil.disk_usage", return_value=mock.Mock(free=100)):
            r = self.imp.run(did)
        self.assertEqual(r["state"], "failed")
        self.assertIn("space", r["error"])
        self.assertEqual(self.store.get("downloads", did)["state"], "failed")
        self.assertEqual(self.store.q("SELECT * FROM files"), [])
        self.assertEqual(self.store.reliability("group")["group:grp"]["failed"], 1)

    def test_copy_error_leaves_current_file_and_no_temp(self):
        folder = os.path.join(self.lib, "movies", "Movie (2020)")
        old = os.path.join(folder, "old.mkv")
        self.add_current(self.movie, None, old, PLAIN)
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video"), ("English.srt", "sub")])
        real = importer.shutil.copyfile

        def flaky(src, dst):
            if src.endswith(".srt"):
                raise OSError("disk full")
            return real(src, dst)
        with mock.patch("shutil.copyfile", flaky):
            self.assertEqual(self.imp.run(did)["state"], "failed")
        self.assertEqual(os.listdir(folder), ["old.mkv"])
        self.assertEqual(self.store.current_file(self.movie["id"], None)["path"], old)

    def test_existing_unknown_file_is_not_overwritten(self):
        folder = os.path.join(self.lib, "movies", "Movie (2020)")
        put(os.path.join(folder, f"{TITLE}.mkv"), b"precious")
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.assertEqual(self.imp.run(did)["state"], "failed")
        with open(os.path.join(folder, f"{TITLE}.mkv"), "rb") as f:
            self.assertEqual(f.read(), b"precious")

    def test_measure_error_fails(self):
        def boom(*a):
            raise RuntimeError("ffprobe died")
        self.imp._measure = boom
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.assertEqual(self.imp.run(did)["state"], "failed")

    def test_only_completed_downloads(self):
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.store.update("downloads", did, {"state": "downloading"})
        with self.assertRaises(importer.ImportFailed):
            self.imp.run(did)

    def test_jellyfin_failure_does_not_fail_the_import(self):
        self.jf.refresh = mock.Mock(side_effect=RuntimeError("down"))
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.assertEqual(self.imp.run(did)["state"], "imported")


class Judge(unittest.TestCase):
    def cur(self, tier, streams):
        return {"tier": tier, "streams": streams}

    def test_as_good_in_1080p_replaces_a_720p_stand_in(self):
        new = tiers.Streams(audio=["swedish"], subs=["english"])
        self.assertIsNone(importer.judge(self.cur(3, {"audio": ["swedish"], "subs": ["english"]}), new, 3, "swedish", sharper=True))
        self.assertIn("not better", importer.judge(self.cur(3, {"audio": ["swedish"], "subs": ["english"]}), new, 4, "swedish",
                                                   sharper=True))

    def test_rules(self):
        new = tiers.Streams(audio=["swedish"], subs=["english"])
        self.assertIsNone(importer.judge(None, new, 6, "swedish"))
        self.assertIn("not better", importer.judge(self.cur(3, PLAIN), new, 3, "swedish"))
        self.assertIsNone(importer.judge(self.cur(4, {"audio": ["swedish"], "subs": []}), new, 3, "swedish"))
        # better tier but a household language is lost
        lossy = tiers.Streams(audio=["swedish"], subs=["english"])
        self.assertIn("lose french", importer.judge(self.cur(5, {"audio": ["swedish"], "subs": ["french"]}), lossy, 4, "swedish"))
        # below the floor, losing a language is allowed
        self.assertIsNone(importer.judge(self.cur(tiers.FLOOR, {"audio": ["swedish"], "subs": ["french"]}), lossy, 4, "swedish"))

    def test_names(self):
        self.assertEqual((importer.lang2("english"), importer.lang2("french"), importer.lang2("chinese")), ("en", "fr", "zh"))
        self.assertEqual(importer.clean('A: B/C?.'), "A BC")


class Undo(Base):
    def upgraded(self):
        folder = os.path.join(self.lib, "movies", "Movie (2020)")
        old = os.path.join(folder, "old.mkv")
        old_id = self.add_current(self.movie, None, old, PLAIN, folder_files=[os.path.join(folder, "old.en.srt")])
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.imp.run(did)
        return folder, old_id

    def test_restore_swaps_files_back(self):
        folder, old_id = self.upgraded()
        new = self.store.current_file(self.movie["id"], None)
        r = self.imp.restore(old_id)
        self.assertEqual(r["state"], "current")
        self.assertEqual(sorted(os.listdir(folder)), ["old.en.srt", "old.mkv"])
        self.assertEqual(self.store.get("files", new["id"])["state"], "replaced")
        self.assertTrue(os.path.exists(os.path.join(self.conf.undo_dir, str(new["id"]), f"{TITLE}.mkv")))
        self.assertFalse(os.path.exists(os.path.join(self.conf.undo_dir, str(old_id))))
        self.assertEqual(self.store.current_file(self.movie["id"], None)["id"], old_id)
        self.assertEqual(self.store.events()[-1]["kind"], "restored")

    def test_restore_when_gone(self):
        folder, old_id = self.upgraded()
        import shutil
        shutil.rmtree(os.path.join(self.conf.undo_dir, str(old_id)))
        with self.assertRaises(importer.RestoreError):
            self.imp.restore(old_id)
        with self.assertRaises(importer.RestoreError):
            self.imp.restore(self.store.current_file(self.movie["id"], None)["id"])

    def test_purge_old_undo_only(self):
        folder, old_id = self.upgraded()
        self.assertEqual(self.imp.purge_undo(), 0)
        old_at = (datetime.now(timezone.utc) - timedelta(days=self.conf.undo_days + 1)).isoformat(timespec="seconds")
        self.store.update("files", old_id, {"replaced_at": old_at})
        self.assertEqual(self.imp.purge_undo(), 1)
        self.assertFalse(os.path.exists(os.path.join(self.conf.undo_dir, str(old_id))))
        row = self.store.get("files", old_id)
        self.assertEqual((row["state"], row["undo_path"]), ("deleted", None))
        self.assertEqual(self.imp.purge_undo(), 0)


if __name__ == "__main__":
    unittest.main()


class Donor(Base):
    def test_a_rejected_upgrade_with_the_missing_audio_becomes_the_donor(self):
        # the file: Swedish audio, English and French subtitles (T3); the release: Swedish and French audio but French
        # subtitles only, below the floor as a whole, yet its French audio is what the file lacks
        self.conf.combine_dubs = True
        cur = self.add_current(self.movie, None, os.path.join(self.lib, "movies/Movie (2020)/old.mkv"),
                               {"audio": ["swedish"], "subs": ["english", "french"]})
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.store.update("downloads", did, {"purpose": "upgrade"})
        self.measures[f"{TITLE}.mkv"] = {"streams": {"audio": ["swedish", "french"], "subs": ["french"]}}
        r = self.imp.run(did)
        row = self.store.get("downloads", did)
        self.assertEqual((r["state"], row["state"], row["purpose"]), ("completed", "completed", "donor"))
        self.assertEqual(importer.json.loads(self.store.kv_get(f"dub:{did}")),
                         {"track": "audio", "language": "french", "fileId": cur, "reachesTier": 1})
        self.assertTrue(self.store.blocked(self.movie["id"]))  # never picked again as an upgrade

    def test_a_rejected_upgrade_with_the_missing_subtitles_becomes_a_subtitle_donor(self):
        # the file: Swedish audio and English subtitles (T4); the release has French subtitles but no English ones
        cur = self.add_current(self.movie, None, os.path.join(self.lib, "movies/Movie (2020)/old.mkv"), PLAIN)
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.store.update("downloads", did, {"purpose": "upgrade"})
        self.measures[f"{TITLE}.mkv"] = {"streams": {"audio": ["swedish"], "subs": ["french"]}}
        self.conf.combine_dubs = True  # only dubs on: nothing to take
        self.assertEqual(self.imp.run(did)["state"], "rejected")
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")], release=TITLE + "-2")
        self.store.update("downloads", did, {"purpose": "upgrade", "info_hash": "def"})
        self.conf.combine_subs = True
        self.assertEqual(self.imp.run(did)["state"], "completed")
        self.assertEqual(importer.json.loads(self.store.kv_get(f"dub:{did}")),
                         {"track": "subs", "language": "french", "fileId": cur, "reachesTier": 3})

    def test_a_private_trackers_release_is_never_a_donor(self):
        self.conf.combine_dubs, self.conf.private_indexers = True, "PrivateTracker"
        self.add_current(self.movie, None, os.path.join(self.lib, "movies/Movie (2020)/old.mkv"),
                         {"audio": ["swedish"], "subs": ["english", "french"]})
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.store.update("downloads", did, {"purpose": "upgrade", "indexer": "PrivateTracker"})
        self.measures[f"{TITLE}.mkv"] = {"streams": {"audio": ["swedish", "french"], "subs": ["french"]}}
        self.assertEqual(self.imp.run(did)["state"], "rejected")

    def test_without_dubs_it_is_rejected(self):
        self.add_current(self.movie, None, os.path.join(self.lib, "movies/Movie (2020)/old.mkv"),
                         {"audio": ["swedish"], "subs": ["english", "french"]})
        did = self.download(self.movie, [], [(f"{TITLE}.mkv", "video")])
        self.store.update("downloads", did, {"purpose": "upgrade"})
        self.measures[f"{TITLE}.mkv"] = {"streams": {"audio": ["swedish", "french"], "subs": ["french"]}}
        self.assertEqual(self.imp.run(did)["state"], "rejected")
