# jellyboost-grab

A service that finds, downloads, checks and imports the releases that serve the household's languages best, for Jellyboost. It replaces Sonarr and Radarr (see [DESIGN.md](DESIGN.md); the module contract is [BUILD.md](BUILD.md)). Jellyboost asks it for titles over its HTTP API; it reads the library from Jellyboost, searches through Prowlarr, downloads with Deluge, measures the result with ffprobe, and imports it in the layout Jellyfin already uses. A file below tier 1 is upgraded when someone asks for a better version (Jellyboost's dashboard), or always with `autoUpgrade`.

Python, standard library only, one container (plus ffmpeg for ffprobe). The repository also holds `align/`, the alignment worker (`jellyboost-align`: ffsubsync, alass, mkvmerge), a separate image with no network.

- **Library:** Jellyboost's service endpoints, measured with ffprobe. A rescan every 6 hours.
- **Metadata:** TMDB, with the key Jellyboost gives. **Search:** Prowlarr. **Downloads:** Deluge (label `jellyboost-grab`).
- **Safe by default:** with `JBG_DRY_RUN=1` it searches, reads NFOs, probes and plans, but adds no full download and copies or deletes nothing in the library. The replaced file of an upgrade is kept 30 days in `.jellyboost-grab/undo`.
- **No secrets of Jellyfin:** it holds no Jellyfin API key, only its own token.

## How Jellyboost discovers it

CONTRACT.md is the source of truth for both directions. In short:

1. grab mounts its own folder of the `jellyboost-services` volume at `/jellyboost-services/jellyboost-grab` and writes `service.json` there at start (atomically, mode 600): `{name, url, token, version}`. The token is created once and kept in the data volume (`/data/token`); `url` is `JBG_ADVERTISE_URL`.
2. Jellyboost reads every `*/service.json` every 30 seconds, calls grab with `Authorization: Bearer <token>`, and accepts the same token, in `X-Jellyboost-Token`, on its `/Jellyboost/Services/*` endpoints.
3. Until Jellyboost answers `Ping` with that token, `/health` reports `"jellyboost": "waiting"`, the scheduler doesn't start, and grab retries every 30 seconds. The API answers meanwhile.

## Configuration

Settings are `JBG_*` environment variables (all in `service/jellyboost_grab/config.py`). Those marked ★ can also be changed from Jellyboost's dashboard (Jellyboost > Grab settings, `PATCH /settings`): the dashboard's value is kept in grab's database and wins over the variable until it is reset. The ones that matter:

| Variable | Default | |
| --- | --- | --- |
| `JBG_LISTEN` | `0.0.0.0:7980` | Inside the container. Publish the port on `127.0.0.1` only: the bridge network and the port mapping are the isolation. |
| `JBG_ADVERTISE_URL` | `http://127.0.0.1:7980` | Where Jellyboost reaches grab (written to `service.json`). |
| `JBG_SERVICES_DIR` | `/jellyboost-services/jellyboost-grab` | Where `service.json` goes. |
| `JBG_JELLYBOOST_URL` | `http://host.docker.internal:8096` | |
| `JBG_PROWLARR_URL` | `http://host.docker.internal:9696` | Its key is read from `JBG_PROWLARR_CONFIG_XML` (`/config/prowlarr.xml`, read-only). |
| `JBG_DELUGE_URL` | `http://host.docker.internal:8112` | Web UI. Password in `JBG_DELUGE_PASSWORD_FILE` (`/config/deluge.password`). |
| `JBG_LIBRARY`, `JBG_LIBRARY_JELLYFIN` | `/media`, `/media` | The library as grab and as Jellyfin see it. Both are `/media`: the container mounts the library at the path Jellyfin uses. |
| `JBG_DOWNLOADS_LOCAL`, `JBG_DOWNLOADS_DELUGE` | `/downloads/jellyboost-grab` | The downloads as grab and as Deluge see them. Created (with `probe/` and `nfo/`) by grab. |
| `JBG_DB`, `JBG_TOKEN_FILE` | `/data/grab.db`, `/data/token` | The data volume. |
| `JBG_TMDB_KEY` | empty | Optional override. Normally the key comes from Jellyboost (`GET /Jellyboost/Services/Tmdb`), is cached, and is fetched again daily or when TMDB answers 401. |
| `JBG_DRY_RUN` | `0` | `1`: search, plan, download nothing. |
| `JBG_AUTO_UPGRADE` ★ | `0` | `1`: every file below tier 1 is searched again on its own. Off, a file is replaced only after "Find a better version". |
| `JBG_COMBINE_DUBS` ★ | `0` | `1`: when a better version is asked for and no release is better alone, add the missing audio from another release (the align worker lines it up and checks it). |
| `JBG_OPENSUBTITLES_API_KEY` ★, `JBG_OPENSUBTITLES_USERNAME` ★, `JBG_OPENSUBTITLES_PASSWORD` ★ | empty | Set on the dashboard (the key and the password are never shown back). With "Add missing subtitles" on, a missing subtitle language is looked for on the subtitle sites set up before any release: the key of an API consumer of your opensubtitles.com account (opensubtitles.com/en/consumers), and the account the downloads count against. |
| `JBG_SUBDL_API_KEY` ★ | empty | Subdl, searched with OpenSubtitles (many Indonesian, Arabic and Asian subtitles): the free key of your subdl.com account. Set on the dashboard, never shown back. |
| `JBG_COMBINE_DIR` | `/downloads/jellyboost-grab/combine` | Merged files and the align worker's `jobs/` folder; the worker mounts the library and the downloads at grab's paths. |
| `JBG_PRIVATE_INDEXERS` ★ | empty | Prowlarr indexers of private trackers (comma-separated). At equal quality a public release wins there; an upgrade takes only a checked single release from them (NFO, probe or the group's record; no season pack). |
| `JBG_PRIVATE_SEED_RATIO` / `JBG_PRIVATE_SEED_HOURS` ★ | `1.0` / `72` | The minimum: a private download is never removed before it reaches either. After that it keeps seeding until Deluge's queue stops it (more than Deluge's `max_active_seeding` torrents) or Deluge pauses it. |
| `JBG_SEED_MIN_FREE_GB` ★ | `50` | Below this free on the downloads disk, the oldest seeds past their minimum are removed. |
| `JBG_IMPORT_ROOT` | empty | Imports go there instead of the library (rollout test). |
| `JBG_PAGE_READS`, `JBG_MAX_PAGE_READS`, `JBG_PAGE_SECONDS` | `1`, `200`, `40` | Read the release page of every candidate on trackers with a connector (`JBG_PAGE_TRACKERS`) before any probe: the group's own release name, the file list, a MediaInfo. Each tracker has its own limit per search; trackers are read side by side for at most `JBG_PAGE_SECONDS`. |
| `JBG_PROBE_TIMEOUT`, `JBG_PROBE_STALL` | `300`, `90` | A probe gives up (no verdict, tried another day) after this long, or after this long without a byte. |
| `JBG_PAGE_TRACKERS` | empty | Which Prowlarr indexers have their release pages read, and how: comma-separated `<indexer>=<kind>`, followed by the API's address for `json-api` (`My Tracker=json-api https://api.tracker.example, Other=file-list, C411=c411`). Kinds (`trackers.KINDS`): `json-api` (an open tracker's JSON API, `t.php`/`f.php`), `file-list` (a `/view/<id>` page with a description and a file list), `description` (a `/detail/<id>` page whose description starts with the release name), `c411` (C411's API with the account's key: the release's name, NFO, presentation and files; an address after the kind replaces `https://c411.org/api/torrents`). Empty: no page is read. |
| `JBG_PRIVATE_TRACKER_API_KEY` ★ | empty | The API key of the `c411` tracker of `JBG_PAGE_TRACKERS`. Normally left empty: grab takes the key of that tracker's Prowlarr indexer. Set on the dashboard only to use another one; the dashboard never shows it back. |
| `JBG_MAX_DOWNLOADS` ★, `JBG_LIBRARY_HOURS` ★, `JBG_UNDO_DAYS` ★, `JBG_FOLLOW_RETURNING` ★, `JBG_TICK`, `JBG_SEARCH_GAP` | see `config.py` | |

Mounts: the library at `/media` (rw), the host's `/mnt/downloads` at `/downloads` (rw), Prowlarr's `config.xml` at `/config/prowlarr.xml` (ro), the Deluge password file at `/config/deluge.password` (ro), grab's own folder of the services volume, and a data volume at `/data`. The image runs as `1001:1002`, the owner of the library and of Deluge's files. `/mnt/downloads` must let that user create `jellyboost-grab` in it (or create the folder once, owned by 1001:1002).

## The one manual secret

Deluge's web password, in a file mounted read-only at `/config/deluge.password`. We don't change Deluge's configuration. Without it grab runs **degraded**: searches and plans only (it behaves as a dry run, reads no NFOs and probes nothing through Deluge), and `/health` says so: `"degraded": ["deluge-password"]`.

## Development

Standard library only; Python 3.12 or later.

```bash
python3 -m unittest discover -s test          # grab, including the contract tests
docker build -t jellyboost-grab .
docker build -t jellyboost-align align
docker run --rm --entrypoint python3 jellyboost-align -m unittest discover -s /opt/arr-align/test   # align's tests need its image
```

The align worker runs as `jellyboost-align serve --jobs /downloads/jellyboost-grab/combine/jobs`, with no network, the library and the downloads mounted at grab's paths (`/media`, `/downloads/jellyboost-grab`) and the same user. `/health` shows its heartbeat (`align`).

Tests use fakes and need no network. Modules import only each other: `tiers.py` and `deluge.py` are copies from arr-releases (2026-11-05), and nothing imports `arr_releases`.

### Alignment measurements

Combining is carried out only once align's checks pass on our own films (DESIGN.md, rollout step 4): no false accept, then a useful success rate. `arr-align harness --merge` on 18 library files with original and French audio (11 movies, 7 episodes; English, Japanese, Spanish, Korean, Norwegian and Swedish originals; Blu-ray, WEB and HDTV), 2026-11-05, full report in `align/measurements-2026-11-05.json`:

| | Cases | False accepts | Unfixable rejected | Fixable accepted | Error (median, p90) |
|---|---|---|---|---|---|
| Dubs | 108 | 0 | 36/36 (cut scene, wrong title) | 55/72 (76 %): delay 14/18, advance 14/18, MULTi delay 13/18, PAL 14/18 | 10 ms, 25 ms (tolerance 40) |
| Subtitles | 110 | 0 | 44/44 | 2/66 (3 %): even the right subtitle, unchanged, passes 1/11 | 49 ms |

- **Dubs pass:** they can be combined (merged and checked in the merged file). Re-measured 2026-11-06 on 19 sources (114 cases, `align/measurements-2026-11-06-dubs.json`) with the merged-file check allowing isolated windows (at most 3 % of them, within 80 ms, median within 15 ms; a real misalignment moves them all): no false accept, unfixable 38/38 rejected, fixable 67/76 (88 %), error median 5 ms, p90 16 ms. No case used the allowance; the nearest, Shrek, has one window at 92 ms and stays rejected.
- **Subtitles, retuned on 65 sources (2026-11-06):** pairing with the other language's subtitle and the speech overlap did not tell right from wrong (two translations split lines differently; an aligner maximises the overlap), so they are recorded only. The verdict is now: lines starting on speech onsets beat the same subtitle shifted by `onset_contrast` 0.15 and are within `onset_margin` 0.04 of the file's own subtitle, every quarter of the film covered, at most 4 pieces. On 65 sources (453 cases): no false accept (0/127 wrong subtitles, 0/65 subtitles 2 s off left unaligned); the right subtitle unchanged passes 25/65; alass results accepted 43/192 (delay 16, PAL 15, cut scene 12), every one within 166 ms of the truth (median 4 ms; tolerance 250). Reports: `align/measurements-2026-11-06-subs*.json`. Two thirds of alass's results are rejected, rightly: most are scrambled (tens of pieces, minutes off). Grab does not take subtitle donors yet.

## Release

Set `__version__` in `service/jellyboost_grab/__init__.py`, commit, then tag `vX.Y.Z` with the same version. CI tests, builds and pushes `ghcr.io/landai-n/jellyboost-grab:X.Y.Z` and `ghcr.io/landai-n/jellyboost-align:X.Y.Z` (it refuses a tag that differs from `__version__`). The stack is deployed from the environment repository, not from here. Jellyboost's `grab.ref` pins the version.

## The contract

[CONTRACT.md](CONTRACT.md) says what grab and Jellyboost expect of each other. The examples in `contract/` are its source of truth, for both sides:

- `grab-<name>.json`: `{"request": {...}, "response": {"status": n, "body": ...}}`, one per call of the API in BUILD.md section D (plus two errors). `test/test_contract.py` runs the real `Api` with fakes and checks each response has the fixture's shape: the same keys and JSON types, recursively; a list's elements match some element of the fixture's list; a null on either side matches any type; a fixture value `"*"` matches anything; other values may differ.
- `jellyboost-<name>.json`: the service endpoints of CONTRACT.md section 3. The test sends the client's requests to a local server that answers with these fixtures, and checks `jellyboost.py` parses them.

`python3 test/test_contract.py --write` regenerates the `grab-*` fixtures. A breaking change to a fixture bumps the major version.

## API

JSON over HTTP, `Authorization: Bearer <token>` on every call except `/health`. The token is created on first start:

```bash
TOKEN=$(docker exec jellyboost-grab cat /data/token)   # the same token as in service.json
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:7980/titles?kind=movie
```

Errors are `{"error": "..."}` with 400, 401, 404, 405, 409 (500 for a bug).

| Call | Body / query | Returns |
| --- | --- | --- |
| `GET /health` | | `{ok, jellyboost, prowlarr, deluge, titles, files, downloadsActive, dryRun, degraded}` |
| `GET /titles` | `kind`, `tmdb`, `wanted` | `[TitleSummary]` |
| `GET /titles/{id}` | | `Title`: summary, `episodes`, `seasons`, `downloads`, `schedule` |
| `POST /titles` | `{kind, tmdbId, seasons?, follow?, requestedBy?}` | `Title`; creates or updates, marks wanted, searches now |
| `PATCH /titles/{id}` | `{wanted?, follow?, seasons?: {"1": true}, episodes?: {"<id>": false}}` | `Title`. `wanted` on a series applies to all its episodes; `follow` only to new episodes |
| `POST /titles/{id}/search` | `{season?, episode?, download?}` | `Search`; synchronous; `download` also starts the pick (never in dry run) |
| `GET /searches/{id}`, `GET /searches?titleId=` | | `Search` / `[SearchSummary]` |
| `GET /titles/{id}/files` | | `[FileSummary]`, current and replaced |
| `DELETE /files/{id}` | `?keep=1` only forgets it | deletes the file and its subtitle sidecars, item unwanted (409 in dry run unless `keep=1`) |
| `POST /files/{id}/restore` | | puts a replaced file back from undo |
| `POST /titles/{id}/rescan` | | re-measures the title's files from disk |
| `POST /lookup` | `{paths: [Jellyfin paths]}` | `[{path, titleId, episodeId, fileId, tier, tierLabel, streams, covers}]` |
| `GET /downloads` | `state=active\|all`, `titleId` | `[Download]` |
| `DELETE /downloads/{id}` | `?blocklist=1` | removes it |
| `GET /events` | `after`, `limit` | `[Event]` |
| `GET /settings`, `PATCH /settings` | `{key: value or null}` | the settings marked ★, with defaults and help |
| `GET /seeding`, `DELETE /seeding/{downloadId}` | | finished downloads still seeding, Deluge's queue; stop one now |
| `GET /wanted` | | titles with something missing, an upgrade asked for, or a download running |
| `POST /titles/{id}/stop` | `{season?, downloads?}` | stops wanting, following and searching; cancels its downloads |
| `POST`/`DELETE /titles/{id}/upgrade` | `{season?, episode?}` | asks for (cancels) a better version of the files below tier 1 (below the best that exists, without a dub) |
| `POST /titles/{id}/dub` | `{language, mark: "none" \| "exists" \| null}` | marks whether a dub exists in a dub language; null lets the searches decide. Answers the title (`/french-dub` `{mark}`: the same for French, 1.5.5) |
| `POST /settings/preview` | `{dubLanguages?, subLanguages?}` | what new tier lists would change, without saving them |
| `GET /reliability` | `kind=group\|indexer` | `{key: counts}` |
| `GET /priors` | `group` | per group and class: `n` and feature rates |

## CLI

The CLI runs inside the container, with the same settings as the service:

```bash
docker exec jellyboost-grab python -m jellyboost_grab status
docker exec jellyboost-grab python -m jellyboost_grab sync
docker exec jellyboost-grab python -m jellyboost_grab search 12            # a movie, or a series
docker exec jellyboost-grab python -m jellyboost_grab search 34 1 2        # season 1 episode 2
docker exec jellyboost-grab python -m jellyboost_grab request series 1399 1 2   # TMDB id, seasons
docker exec jellyboost-grab python -m jellyboost_grab request movie 603
docker logs -f jellyboost-grab
```

`search` prints the decision and downloads nothing.
