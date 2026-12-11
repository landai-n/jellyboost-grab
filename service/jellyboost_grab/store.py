"""sqlite store (WAL): the library, what is wanted, searches, downloads, history.

Rows come back as dicts; columns named in JSON_COLS are decoded. Components keep their own
queries next to their logic and use q()/x()/insert()/update() here."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from . import tiers

from . import estimate
from .release import parse

SCHEMA = """
CREATE TABLE IF NOT EXISTS titles (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL,            -- movie | series
  tmdb_id INTEGER NOT NULL, imdb_id TEXT, name TEXT NOT NULL, original_name TEXT,
  original_language TEXT,                                -- a tiers.lang_key ("swedish")
  year INTEGER, names TEXT,                              -- JSON: every known title (TMDB, original, alternative, French)
  status TEXT,                                           -- TMDB: Released, Returning Series, Ended…
  release_date TEXT,                                     -- movies: digital (else theatrical) release, ISO date
  runtime INTEGER,                                       -- minutes (movie; series: a typical episode)
  jellyfin_id TEXT, folder TEXT,                         -- local folder of the title in the library, once it has one
  wanted INTEGER NOT NULL DEFAULT 0,                     -- movie: wanted; series: follows new episodes
  source TEXT NOT NULL,                                  -- library | request
  requested_by TEXT, added_at TEXT NOT NULL, refreshed_at TEXT,
  UNIQUE (kind, tmdb_id)
);
CREATE TABLE IF NOT EXISTS episodes (
  id INTEGER PRIMARY KEY, title_id INTEGER NOT NULL REFERENCES titles(id),
  season INTEGER NOT NULL, episode INTEGER NOT NULL, name TEXT, air_date TEXT,
  wanted INTEGER NOT NULL DEFAULT 0, jellyfin_id TEXT,
  UNIQUE (title_id, season, episode)
);
CREATE TABLE IF NOT EXISTS files (
  id INTEGER PRIMARY KEY, title_id INTEGER NOT NULL, episode_id INTEGER,  -- episode_id NULL for a movie
  path TEXT NOT NULL,                                    -- local path
  size INTEGER, mtime REAL, scene_name TEXT,             -- the release name (file name without extension)
  streams TEXT, tier INTEGER, covers TEXT, duration REAL, measured_at TEXT,
  origin TEXT NOT NULL,                                  -- library | grab | combined
  download_id INTEGER,
  state TEXT NOT NULL DEFAULT 'current',                 -- current | replaced | deleted | archived (the title moved to /archives, off this disk)
  undo_path TEXT, replaced_at TEXT
);
CREATE INDEX IF NOT EXISTS files_item ON files(title_id, episode_id, state);
CREATE UNIQUE INDEX IF NOT EXISTS files_current_path ON files(path) WHERE state = 'current';
CREATE TABLE IF NOT EXISTS searches (
  id INTEGER PRIMARY KEY, title_id INTEGER NOT NULL, season INTEGER, episode INTEGER,
  at TEXT NOT NULL, reason TEXT,                         -- missing | upgrade | request | manual
  decision TEXT,                                         -- JSON: target, ranked candidates (top 20), pick, plan, counts
  outcome TEXT                                           -- downloading | nothing-better | no-results | dry-run | error
);
CREATE INDEX IF NOT EXISTS searches_item ON searches(title_id, season, episode);
CREATE TABLE IF NOT EXISTS downloads (
  id INTEGER PRIMARY KEY, title_id INTEGER NOT NULL, episode_ids TEXT,   -- JSON list; [] for a movie
  search_id INTEGER, purpose TEXT NOT NULL,              -- missing | upgrade | donor
  release TEXT NOT NULL,                                 -- JSON: the candidate (choose.Candidate.to_dict)
  info_hash TEXT, indexer TEXT, grp TEXT,
  state TEXT NOT NULL,                                   -- queued | downloading | completed | importing | imported | rejected | failed | removed
  progress REAL DEFAULT 0,                               -- ratio 0-1 (the API shows a percentage 0-100)
  rate REAL, eta INTEGER, size INTEGER,
  added_at TEXT NOT NULL, updated_at TEXT, finished_at TEXT,
  expected TEXT,                                         -- JSON: estimate.Estimate.to_dict
  measured TEXT,                                         -- JSON: per file {path, streams, tier, covers}
  error TEXT, replacements INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS downloads_state ON downloads(state);
CREATE TABLE IF NOT EXISTS blocklist (
  id INTEGER PRIMARY KEY, title_id INTEGER NOT NULL, key TEXT NOT NULL,  -- info hash, else release.norm(title)
  release_title TEXT, reason TEXT, streams TEXT, at TEXT NOT NULL,
  UNIQUE (title_id, key)
);
CREATE TABLE IF NOT EXISTS schedule (                    -- when to search an item again
  title_id INTEGER NOT NULL, season INTEGER NOT NULL, episode INTEGER NOT NULL,  -- -1, -1 for a movie
  next_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_at TEXT, last_outcome TEXT,
  PRIMARY KEY (title_id, season, episode)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL,
  -- added, requested, searched, grabbed, probed, imported, rejected, upgraded, failed, stalled, deleted, scanned
  title_id INTEGER, episode_id INTEGER, download_id INTEGER, data TEXT
);
CREATE TABLE IF NOT EXISTS reliability (                 -- key: group:<name> | indexer:<name>, lower case
  key TEXT PRIMARY KEY,
  grabbed INTEGER NOT NULL DEFAULT 0, imported INTEGER NOT NULL DEFAULT 0,
  failed INTEGER NOT NULL DEFAULT 0, blocklisted INTEGER NOT NULL DEFAULT 0, stalled INTEGER NOT NULL DEFAULT 0,
  honest INTEGER NOT NULL DEFAULT 0, overpromised INTEGER NOT NULL DEFAULT 0, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS torrents (key TEXT PRIMARY KEY, files TEXT, nfo TEXT, probe TEXT, page TEXT, fetched_at TEXT);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""
JSON_COLS = {"names", "streams", "covers", "decision", "episode_ids", "release", "expected", "measured", "data",
             "files", "nfo", "probe", "dubs", "page",
             "local_names"}
COUNTERS = ("grabbed", "imported", "failed", "blocklisted", "stalled", "honest", "overpromised")
MOVIE = -1  # season and episode of a movie in the schedule


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def at(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).isoformat(timespec="seconds")


def _enc(k: str, v):
    return json.dumps(v) if k in JSON_COLS and v is not None and not isinstance(v, str) else v


SECRET_COLS = {"decision"}  # holds Prowlarr's results: their download URLs carry Prowlarr's and PrivateTracker's API keys
_TOKEN = re.compile(r"@@secret:([a-z0-9_]+)@@")
_APIKEY = re.compile(r"((?:api_?key|token)=)([^&\s\"'@]{6,})", re.IGNORECASE)


class Store:
    def __init__(self, path: str):
        self.secrets: dict = {}  # name -> function giving a secret's current value (redact)
        if path != ":memory:":
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.c = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.c.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.c.execute("PRAGMA journal_mode=WAL")
            self.c.execute("PRAGMA foreign_keys=ON")
            self.c.executescript(SCHEMA)
            cols = {r[1] for r in self.c.execute("PRAGMA table_info(titles)")}
            if "runtime" not in cols:
                self.c.execute("ALTER TABLE titles ADD COLUMN runtime INTEGER")
            if "dubs" not in cols:
                # whether a dub exists, per dub language: {language: {"mark": "none" | "exists" | null (an
                # administrator's), "seen": "yes" | "none" | null (the searches')}} (tiers.dub_state)
                self.c.execute("ALTER TABLE titles ADD COLUMN dubs TEXT")
            if "local_names" not in cols:
                # the title in each language TMDB translates it to: {language: [titles]} (tmdb._local_names)
                self.c.execute("ALTER TABLE titles ADD COLUMN local_names TEXT")
            if "french_dub" in cols:  # 1.5.5 kept the French one in two columns
                for r in self.c.execute("SELECT id, french_dub, french_dub_seen FROM titles WHERE dubs IS NULL"
                                        " AND (french_dub IS NOT NULL OR french_dub_seen IS NOT NULL)").fetchall():
                    self.c.execute("UPDATE titles SET dubs=? WHERE id=?",
                                   (json.dumps({"french": {"mark": r[1], "seen": r[2]}}), r[0]))
                self.c.execute("UPDATE titles SET french_dub=NULL, french_dub_seen=NULL")
                self.c.commit()
            if "page" not in {r[1] for r in self.c.execute("PRAGMA table_info(torrents)")}:
                # what the tracker's release page said (trackers.Page.to_dict)
                self.c.execute("ALTER TABLE torrents ADD COLUMN page TEXT")
            if "upgrade_at" not in {r[1] for r in self.c.execute("PRAGMA table_info(schedule)")}:
                # when a better version was asked for (null: none asked; upgrades are searched only when asked)
                self.c.execute("ALTER TABLE schedule ADD COLUMN upgrade_at TEXT")

    # ---- secrets: never written to the database (Setting.secret is the dashboard's side of it)
    def redact(self, text):
        """`text` with every known secret (`self.secrets`: name -> function giving its current value) replaced by a
        placeholder that `unredact` turns back, and any other API key in a URL dropped."""
        if not isinstance(text, str):
            return text
        for name, value in self._secret_values():
            text = text.replace(value, f"@@secret:{name}@@")
        return _APIKEY.sub(lambda m: m.group(1) + "@@secret:unknown@@", text)

    def unredact(self, text: str) -> str:
        values = dict(self._secret_values())
        return _TOKEN.sub(lambda m: values.get(m.group(1), ""), text)

    def _secret_values(self) -> list[tuple[str, str]]:
        out = []
        for name, fn in self.secrets.items():
            try:
                v = fn() or ""
            except Exception:  # noqa: BLE001 - a secret that can't be read now is not written either way
                v = ""
            if len(v) >= 6:
                out.append((name, v))
        return out

    def redact_stored(self) -> int:
        """Redact what earlier versions stored (once: kv `secrets-redacted`). Returns the rows changed."""
        if self.kv_get("secrets-redacted") or not self.secrets or len(self._secret_values()) < len(self.secrets):
            return 0  # done, or a secret can't be read now (Prowlarr down): its values would be lost, so next start
        n = 0  # the raw text, not through q(): _row would put the keys back
        for r in self.c.execute("SELECT id, decision FROM searches WHERE decision IS NOT NULL").fetchall():
            red = self.redact(r[1])
            if red != r[1]:
                self.x("UPDATE searches SET decision=? WHERE id=?", (red, r[0]))
                n += 1
        self.kv_put("secrets-redacted", "1")
        return n

    # ---- generic
    def _row(self, r: sqlite3.Row) -> dict:
        d = dict(r)
        for k in SECRET_COLS & d.keys():
            if isinstance(d[k], str) and "@@secret:" in d[k]:
                d[k] = self.unredact(d[k])
        for k in JSON_COLS & d.keys():
            if isinstance(d[k], str):
                try:
                    d[k] = json.loads(d[k])
                except ValueError:
                    pass
        return d

    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self.lock:
            return [self._row(r) for r in self.c.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple = ()) -> dict | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql: str, args: tuple = ()) -> int:
        """Run a statement; returns the last row id (inserts) or the changed row count."""
        with self.lock:
            cur = self.c.execute(sql, args)
            self.c.commit()
            return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount

    def _encode(self, k: str, v):
        v = _enc(k, v)
        return self.redact(v) if k in SECRET_COLS else v

    def insert(self, table: str, row: dict) -> int:
        cols = list(row)
        return self.x(f"INSERT INTO {table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                      tuple(self._encode(k, row[k]) for k in cols))

    def update(self, table: str, row_id: int, fields: dict) -> None:
        if fields:
            sets = ",".join(f"{k}=?" for k in fields)
            self.x(f"UPDATE {table} SET {sets} WHERE id=?", (*(self._encode(k, v) for k, v in fields.items()), row_id))

    def get(self, table: str, row_id: int) -> dict | None:
        return self.one(f"SELECT * FROM {table} WHERE id=?", (row_id,))

    def kv_get(self, key: str) -> str | None:
        r = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return r["value"] if r else None

    def kv_put(self, key: str, value) -> None:
        self.x("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, str(value)))

    # ---- titles, episodes, files
    def title_by_tmdb(self, kind: str, tmdb_id: int) -> dict | None:
        return self.one("SELECT * FROM titles WHERE kind=? AND tmdb_id=?", (kind, tmdb_id))

    def upsert_title(self, row: dict) -> int:
        """Insert or update by (kind, tmdb_id); fields absent from row are kept. Returns the id."""
        old = self.title_by_tmdb(row["kind"], row["tmdb_id"])
        if old:
            self.update("titles", old["id"], {k: v for k, v in row.items() if k not in ("kind", "tmdb_id", "added_at")})
            return old["id"]
        return self.insert("titles", {"added_at": now(), "source": "library", **row})

    def upsert_episode(self, title_id: int, season: int, episode: int, fields: dict) -> int:
        old = self.one("SELECT id FROM episodes WHERE title_id=? AND season=? AND episode=?", (title_id, season, episode))
        if old:
            self.update("episodes", old["id"], fields)
            return old["id"]
        return self.insert("episodes", {"title_id": title_id, "season": season, "episode": episode, **fields})

    def current_file(self, title_id: int, episode_id: int | None) -> dict | None:
        if episode_id is None:
            return self.one("SELECT * FROM files WHERE title_id=? AND episode_id IS NULL AND state='current'", (title_id,))
        return self.one("SELECT * FROM files WHERE title_id=? AND episode_id=? AND state='current'", (title_id, episode_id))

    def archived_file(self, title_id: int, episode_id: int | None) -> dict | None:
        """The item's file on Jellyboost's archive disk, if it has one: the item is had, not missing."""
        if episode_id is None:
            return self.one("SELECT * FROM files WHERE title_id=? AND episode_id IS NULL AND state='archived'"
                            " ORDER BY id DESC LIMIT 1", (title_id,))
        return self.one("SELECT * FROM files WHERE title_id=? AND episode_id=? AND state='archived' ORDER BY id DESC LIMIT 1",
                        (title_id, episode_id))

    # ---- history
    def event(self, kind: str, title_id: int | None = None, episode_id: int | None = None,
              download_id: int | None = None, **data) -> int:
        return self.insert("events", {"at": now(), "kind": kind, "title_id": title_id, "episode_id": episode_id,
                                      "download_id": download_id, "data": data or None})

    def events(self, after: int = 0, limit: int = 200) -> list[dict]:
        return self.q("SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (after, limit))

    def bump(self, key: str, **counts: int) -> None:
        """Add to the reliability counters of 'group:<name>' or 'indexer:<name>'."""
        bad = set(counts) - set(COUNTERS)
        if bad:
            raise ValueError(f"unknown counters {bad}")
        key = key.lower()
        self.x("INSERT INTO reliability(key) VALUES(?) ON CONFLICT(key) DO NOTHING", (key,))
        sets = ",".join(f"{k}={k}+?" for k in counts)
        self.x(f"UPDATE reliability SET {sets}, updated_at=? WHERE key=?", (*counts.values(), now(), key))

    def reliability(self, kind: str | None = None) -> dict[str, dict]:
        rows = self.q("SELECT * FROM reliability" + (" WHERE key LIKE ?" if kind else ""), (f"{kind}:%",) if kind else ())
        return {r["key"]: {k: r[k] for k in COUNTERS} for r in rows}

    def blocked(self, title_id: int) -> set[str]:
        return {r["key"] for r in self.q("SELECT key FROM blocklist WHERE title_id=?", (title_id,))}

    def measured_rejects(self, title_id: int) -> dict[str, dict]:
        """{key: streams} of the title's releases blocklisted only for being no better once measured: still donors."""
        return {r["key"].lower(): r["streams"] for r in self.q(
            "SELECT key, streams FROM blocklist WHERE title_id=? AND reason LIKE 'not better%' AND streams IS NOT NULL",
            (title_id,))}

    def block(self, title_id: int, key: str, release_title: str | None, reason: str, streams: dict | None = None) -> None:
        self.x("INSERT INTO blocklist(title_id,key,release_title,reason,streams,at) VALUES(?,?,?,?,?,?)"
               " ON CONFLICT(title_id,key) DO UPDATE SET reason=excluded.reason, streams=excluded.streams, at=excluded.at",
               (title_id, key, release_title, reason, _enc("streams", streams), now()))

    def reject_for_item(self, title_id: int, episode_ids: list[int], keys: list[str]) -> None:
        """Leave a donor out for one item only (kv `donor-rejected:<title>`: {item: [keys]}): a season pack whose file
        for this episode did not fit, or a release align could not read."""
        rows = self._item_rejects(title_id)
        have = rows.setdefault(_item(episode_ids), [])
        have.extend(k.lower() for k in keys if k.lower() not in have)
        self.kv_put(f"donor-rejected:{title_id}", json.dumps(rows))

    def rejected_for_item(self, title_id: int, episode_ids: list[int]) -> set[str]:
        return set(self._item_rejects(title_id).get(_item(episode_ids)) or [])

    def _item_rejects(self, title_id: int) -> dict[str, list[str]]:
        raw = self.kv_get(f"donor-rejected:{title_id}")
        return json.loads(raw) if raw else {}

    # ---- priors: every measured file, current or replaced
    def priors_list(self) -> list[estimate.Prior]:
        out = []
        for r in self.q("SELECT f.scene_name, f.streams, t.original_language, d.indexer FROM files f"
                        " JOIN titles t ON t.id=f.title_id LEFT JOIN downloads d ON d.id=f.download_id"
                        " WHERE f.streams IS NOT NULL AND f.scene_name IS NOT NULL AND f.origin != 'combined'"):
            rel = parse(r["scene_name"])
            s = tiers.Streams(audio=r["streams"].get("audio", []), subs=r["streams"].get("subs", []))
            out.append(estimate.Prior(rel.group, rel.lang_class, rel.service, r["indexer"],
                                      estimate.features(s, r["original_language"]), rel.name))
        return out

    # ---- torrent cache (file list, NFO, header probe)
    def torrent_get(self, key: str) -> dict | None:
        return self.one("SELECT * FROM torrents WHERE key=?", (key,))

    def torrent_put(self, key: str, **fields) -> None:
        self.x("INSERT INTO torrents(key,fetched_at) VALUES(?,?) ON CONFLICT(key) DO NOTHING", (key, now()))
        if fields:
            sets = ",".join(f"{k}=?" for k in fields)
            self.x(f"UPDATE torrents SET {sets}, fetched_at=? WHERE key=?",
                   (*(_enc(k, v) for k, v in fields.items()), now(), key))


def _item(episode_ids: list[int]) -> str:
    return ",".join(str(e) for e in sorted(episode_ids)) or "movie"
