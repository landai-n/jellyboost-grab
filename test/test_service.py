import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service"))

from jellyboost_grab import __version__, config, services  # noqa: E402
from jellyboost_grab import __main__ as main  # noqa: E402


class ServiceJson(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conf = config.Conf(services_dir=os.path.join(self.tmp.name, "svc", "jellyboost-grab"), token="T" * 43,
                                advertise_url="http://127.0.0.1:7980")

    def test_written_atomically_mode_600(self):
        path = services.write_service_json(self.conf)
        self.assertEqual(json.load(open(path)), {"name": "jellyboost-grab", "url": "http://127.0.0.1:7980",
                                                 "token": "T" * 43, "version": __version__})
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(os.listdir(self.conf.services_dir), ["service.json"])  # no temporary file left

    def test_version_comes_from_the_package(self):
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+$")

    def test_rewritten_only_when_changed(self):
        path = services.sync_service_json(self.conf)
        before = os.stat(path).st_ino
        services.sync_service_json(self.conf)
        self.assertEqual(os.stat(path).st_ino, before)
        self.conf.advertise_url = "http://127.0.0.1:7990"
        services.sync_service_json(self.conf)
        self.assertEqual(json.load(open(path))["url"], "http://127.0.0.1:7990")

    def test_downloads_folders(self):
        self.conf.downloads_local = os.path.join(self.tmp.name, "dl", "jellyboost-grab")
        self.assertTrue(services.ensure_dirs(self.conf))
        self.assertTrue(all(os.path.isdir(os.path.join(self.conf.downloads_local, s)) for s in ("probe", "nfo")))

    def test_no_downloads_mount_is_not_fatal(self):
        blocker = os.path.join(self.tmp.name, "file")
        open(blocker, "w").close()
        self.conf.downloads_local = os.path.join(blocker, "jellyboost-grab")  # a path under a file can't be created
        self.assertFalse(services.ensure_dirs(self.conf))


class Settings(unittest.TestCase):
    def test_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            c = config.load({"JBG_TOKEN_FILE": os.path.join(d, "token")})
        self.assertEqual((c.listen_host, c.listen_port, c.library, c.library_jellyfin), ("0.0.0.0", 7980, "/media", "/media"))
        self.assertEqual((c.jellyboost_url, c.prowlarr_url, c.deluge_url),
                         ("http://host.docker.internal:8096", "http://host.docker.internal:9696",
                          "http://host.docker.internal:8112"))
        self.assertEqual((c.advertise_url, c.services_dir, c.tmdb_key),
                         ("http://127.0.0.1:7980", "/jellyboost-services/jellyboost-grab", ""))
        self.assertEqual(len(c.token), 43)

    def test_env(self):
        with tempfile.TemporaryDirectory() as d:
            c = config.load({"JBG_TOKEN_FILE": os.path.join(d, "token"), "JBG_LISTEN": "127.0.0.1:9000",
                             "JBG_ADVERTISE_URL": "http://x:1", "JBG_SERVICES_DIR": "/s", "JBG_TMDB_KEY": "K",
                             "JBG_JELLYBOOST_URL": "http://jb:8096"})
        self.assertEqual((c.listen_host, c.listen_port, c.advertise_url, c.services_dir, c.tmdb_key, c.jellyboost_url),
                         ("127.0.0.1", 9000, "http://x:1", "/s", "K", "http://jb:8096"))


class Startup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        r = self.tmp.name
        self.conf = config.Conf(db=":memory:", token="T" * 43, services_dir=os.path.join(r, "svc"),
                                deluge_password_file=os.path.join(r, "none"), downloads_local=os.path.join(r, "dl"),
                                downloads_deluge=os.path.join(r, "dl"), library=os.path.join(r, "lib"), tick=0.01)

    def test_no_deluge_password_is_degraded(self):
        parts = main.build(self.conf)
        self.addCleanup(parts.store.c.close)
        self.assertEqual(parts.degraded, ["deluge-password"])
        self.assertTrue(self.conf.dry_run and not self.conf.nfo_reads and not self.conf.probe_reads)
        h = parts.api().handle("GET", "/health")[1]
        self.assertEqual((h["degraded"], h["dryRun"]), (["deluge-password"], True))

    def test_password_present_is_not_degraded(self):
        with open(self.conf.deluge_password_file, "w") as f:
            f.write("pw\n")
        parts = main.build(self.conf)
        self.addCleanup(parts.store.c.close)
        self.assertEqual((parts.degraded, self.conf.dry_run), ([], False))

    def test_waits_for_jellyboost_then_starts_scheduler(self):
        parts = main.build(self.conf)
        self.addCleanup(parts.store.c.close)
        answers = [False, False, True]
        parts.jellyboost.ping = lambda: answers.pop(0) if answers else True
        parts.jellyboost.languages = lambda: {"household": ["fr", "en"], "users": []}
        parts.library = mock.Mock(sync=mock.Mock(return_value={}))
        ticks = threading.Event()
        parts.scheduler = mock.Mock(tick=mock.Mock(side_effect=lambda: ticks.set()))
        # while waiting: health says so and nothing has been scheduled
        self.assertEqual(parts.api().handle("GET", "/health")[1]["jellyboost"], "waiting")
        answers[:] = [False, False, True]
        stop = threading.Event()
        self.addCleanup(stop.set)
        main.background(parts, stop, retry=0.01)
        self.assertTrue(ticks.wait(5))
        parts.library.sync.assert_called_once()
        self.assertEqual(parts.link.status(), "ok")

    def test_scheduler_does_not_start_while_waiting(self):
        parts = main.build(self.conf)
        self.addCleanup(parts.store.c.close)
        parts.jellyboost.ping = lambda: False
        parts.scheduler = mock.Mock()
        stop = threading.Event()
        t = main.background(parts, stop, retry=0.01)
        stop.wait(0.2)
        stop.set()
        t.join(2)
        parts.scheduler.tick.assert_not_called()
        self.assertTrue(os.path.exists(os.path.join(self.conf.services_dir, "service.json")))  # retried while waiting


if __name__ == "__main__":
    unittest.main()
