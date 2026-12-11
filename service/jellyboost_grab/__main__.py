"""jellyboost-grab: the service and its CLI.

  python -m jellyboost_grab                                  run the service
  python -m jellyboost_grab sync                             read the library from Jellyboost once
  python -m jellyboost_grab search TITLE_ID [SEASON EPISODE] search now and print the decision (downloads nothing)
  python -m jellyboost_grab request movie|series TMDB_ID [SEASON...]   add a title and schedule its search
  python -m jellyboost_grab status                           counts and service checks
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
from dataclasses import dataclass

from .deluge import Deluge

from . import __version__, config, services, tiers, trackers
from .api import Api, search_json, serve
from .config import read_secret
from .nfo import NfoReader
from .prowlarr import Prowlarr
from .settings import Settings
from .store import Store

log = logging.getLogger("jellyboost-grab")


@dataclass
class Parts:
    conf: config.Conf
    store: Store
    jellyboost: object
    link: object
    degraded: list
    prowlarr: Prowlarr
    deluge: Deluge
    library: object
    downloads: object
    importer: object
    searcher: object
    scheduler: object
    settings: Settings

    def api(self) -> Api:
        return Api(self.conf, self.store, self.scheduler, self.searcher, self.downloads, self.importer, self.library,
                   jellyboost=self.link, prowlarr=self.prowlarr, deluge=self.deluge, degraded=self.degraded,
                   settings=self.settings)


def build(conf: config.Conf) -> Parts:
    # imported here so `--help` and the API tests don't need the other modules
    from .align import AlignJobs
    from .downloads import Downloads
    from .dubbing import Dubber
    from .importer import Importer
    from .jellyboost import Jellyboost, Link, TmdbKey
    from .library import Library
    from .scheduler import Scheduler
    from .search import Searcher
    from .tmdb import Tmdb

    degraded = []
    if not services.ensure_dirs(conf):
        # nowhere to download to: search and plans only
        log.warning("no downloads folder: degraded mode, search and plans only")
        degraded.append("downloads-folder")
        conf.dry_run, conf.nfo_reads, conf.probe_reads = True, False, False
    password = read_secret(conf.deluge_password_file)
    if not password:
        # no Deluge login: search and plans only, nothing is downloaded and nothing reads through Deluge
        log.warning("Deluge password missing or empty (%s): degraded mode, search and plans only",
                    conf.deluge_password_file)
        degraded.append("deluge-password")
        conf.dry_run, conf.nfo_reads, conf.probe_reads = True, False, False
    store = Store(conf.db)
    settings = Settings(conf, store)  # the dashboard's values over the environment's
    jellyboost = Jellyboost(conf.jellyboost_url, conf.token)
    key = TmdbKey(jellyboost, conf.tmdb_key)
    tmdb = Tmdb(key)
    deluge = Deluge(conf.deluge_url, password)
    prowlarr = Prowlarr(conf.prowlarr_url, conf.prowlarr_config_xml, conf.search_gap)
    nfo = NfoReader(deluge, conf.downloads_deluge + "/nfo", conf.downloads_local + "/nfo") if conf.nfo_reads else None
    library = Library(conf, store, jellyboost, tmdb)
    downloads = Downloads(conf, store, deluge)
    downloads.enabled = bool(password)
    importer = Importer(conf, store, library, jellyboost)
    # a keyed tracker API reads with the dashboard's key, else with the one its Prowlarr indexer holds
    page_key = lambda indexer: conf.private_tracker_api_key or prowlarr.indexer_field(indexer, "apikey") or ""  # noqa: E731
    connectors = trackers.connectors(conf.page_trackers, page_key)
    for c in connectors:  # a result an aggregator found on one of these sites is read too
        c.site_hosts = lambda indexer=c.name: prowlarr.indexer_hosts(indexer)
    store.secrets.update(prowlarr=lambda: prowlarr.key)
    store.secrets.update({f"page:{c.name}": c.key for c in connectors if isinstance(c, trackers.KeyedApi)})
    searcher = Searcher(conf, store, prowlarr, nfo, downloads, connectors=connectors)
    jobs = AlignJobs(os.path.join(conf.combine_dir, "jobs"))
    dubber = Dubber(conf, store, jobs, importer, library, searcher)
    scheduler = Scheduler(conf, store, searcher, downloads, importer, library, tmdb=tmdb, dubber=dubber)
    return Parts(conf, store, jellyboost, Link(jellyboost), degraded, prowlarr, deluge, library, downloads, importer,
                 searcher, scheduler, settings)


RETRY = 30  # seconds between two tries to reach Jellyboost


def background(parts: Parts, stop: threading.Event, retry: float = RETRY) -> threading.Thread:
    """Wait for Jellyboost to answer our token (retrying), then the first library sync, then the scheduler
    tick every conf.tick seconds until stopped. The API answers meanwhile."""
    def run():
        while not stop.is_set() and not parts.link.check():
            log.info("waiting for Jellyboost at %s (retry in %ss)", parts.conf.jellyboost_url, retry)
            try:
                services.sync_service_json(parts.conf)  # the folder may have been mounted late
            except OSError as e:
                log.error("service.json: %s", e)
            stop.wait(retry)
        if stop.is_set():
            return
        parts.link.seen = True
        log.info("Jellyboost %s answers", parts.jellyboost.version or "?")
        try:
            langs = parts.jellyboost.languages()
            log.info("tiers: dubs %s; subtitles %s", ", ".join(tiers.DUBS) or "none", ", ".join(tiers.SUBS))
            beyond = tiers.beyond_ladder(langs.get("household") or [])
            if beyond:  # the dashboard's lists decide; Jellyboost's household only tells what they may lack
                log.warning("Jellyboost's household languages not in the tier lists: %s", ", ".join(beyond))
        except Exception as e:  # noqa: BLE001
            log.warning("languages from Jellyboost: %s", e)
        try:
            fixed = parts.library.normalize_languages()
            if fixed:
                log.info("%d file(s) had a language variant renamed and their tier recomputed", fixed)
        except Exception:  # noqa: BLE001
            log.exception("language names")
        try:
            n = parts.store.redact_stored()
            if n:
                log.info("API keys taken out of %d stored search(es)", n)
        except Exception:  # noqa: BLE001
            log.exception("redacting stored searches")
        try:
            log.info("library sync: %s", parts.library.sync())
        except Exception:  # noqa: BLE001
            log.exception("first library sync failed")
        while not stop.is_set():
            try:
                parts.scheduler.tick()
            except Exception:  # noqa: BLE001 - the loop must never die
                log.exception("scheduler tick failed")
            stop.wait(parts.conf.tick)
    t = threading.Thread(target=run, name="scheduler", daemon=True)
    t.start()
    return t


def run_service() -> int:
    conf = config.load()
    log.info("jellyboost-grab %s", __version__)
    try:
        log.info("wrote %s", services.sync_service_json(conf))
    except OSError as e:
        log.error("cannot write service.json in %s: %s (retrying)", conf.services_dir, e)
    parts = build(conf)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    server = serve(parts.api(), conf.listen_host, conf.listen_port)
    log.info("listening on %s:%s%s", conf.listen_host, conf.listen_port, " (dry run)" if conf.dry_run else "")
    if conf.import_root:
        log.info("imports go to %s instead of the library", conf.import_root)
    worker = background(parts, stop)
    stop.wait()
    log.info("stopping")
    server.shutdown()
    server.server_close()
    worker.join(timeout=30)
    return 0


def run_cli(args: argparse.Namespace) -> int:
    parts = build(config.load())
    if args.cmd == "sync":
        out = parts.library.sync()
    elif args.cmd == "search":
        if (args.season is None) != (args.episode is None):
            sys.exit("give both SEASON and EPISODE, or neither")
        out = search_json(parts.searcher.decide(args.title_id, season=args.season, episode=args.episode,
                                                reason="manual"))
    elif args.cmd == "request":
        t = parts.scheduler.request(args.kind, args.tmdb_id, args.seasons, "cli")
        out = t if isinstance(t, dict) else {"id": t}
    else:
        out = parts.api().handle("GET", "/health")[1]
    print(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="jellyboost_grab", description=__doc__,
                                formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("sync", help="read the library from Jellyboost once")
    s = sub.add_parser("search", help="search now; downloads nothing")
    s.add_argument("title_id", type=int)
    s.add_argument("season", type=int, nargs="?")
    s.add_argument("episode", type=int, nargs="?")
    r = sub.add_parser("request", help="add a title and schedule its search")
    r.add_argument("kind", choices=["movie", "series"])
    r.add_argument("tmdb_id", type=int)
    r.add_argument("seasons", type=int, nargs="*")
    sub.add_parser("status", help="counts and service checks")
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = parser().parse_args(argv)
    return run_cli(args) if args.cmd else run_service()


if __name__ == "__main__":
    sys.exit(main())
