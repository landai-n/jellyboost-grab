# jellyboost-grab: build contract

What each module owns and how they call each other. DESIGN.md says why; this file says how. Standard library only (Python 3.12), `unittest` with fakes, no network in tests. Small modules, type hints, `logging`, sparse comments.

## Already written (use them, don't rewrite)

| Module | What it does |
|---|---|
| `release.py` | `parse(title) -> Release`, `norm()`, `matches()`, `covers_episode()` |
| `meta.py` | `torrent_files(bytes)`, `videos()`, `nfo_files()`, `sidecar_subs()`, `parse_nfo(text) -> Streams` |
| `estimate.py` | `estimate(release, original_language, priors, indexer, file_subs, nfo)`, `from_streams()`, `features()`, `Prior` |
| `choose.py` | `Target`, `Candidate`, `screen()`, `apply_files()`, `attach_reliability()`, `rank()`, `pick()` |
| `combine.py` | `plan(base, others, original_language)`: the base release and up to 2 donors (the tracks each gives) that bring a search below tier 1 to its best expected tier; `same_cut()`. Plans are recorded in the search decision (`plan`, with `carriedOut: false`), never carried out yet (DESIGN.md rollout step 4) |
| `prowlarr.py` | `Prowlarr(url, config_xml, gap)`: `search()`, `search_target(target)`, `ping()`; `torrent_bytes(result)` |
| `nfo.py` | `NfoReader`: reads an NFO-only torrent through Deluge |
| `subtitles.py` | Subtitle sites (1.10.0): `Provider` (`search(ids, lang2, moviehash)`, `fetch(cand) -> (bytes, ext)`), `OpenSubtitles(key, user, password)` (ported from arr-releases), `Subdl(key)` (as Bazarr's provider reads api.subdl.com), `providers(conf)`, `file_hash()`, `rank()`, `unpack()`, `lang2()`. Podnapisi's domain no longer resolves: none for it |
| `trackers.py` | Tracker connectors (1.8.0): `connector_for(result, connectors)`, `Page` (scene name, description text, file list), `http_get()`. One per kind of site whose release pages answer a plain request (`KINDS`): `JsonApi` (an open tracker's `t.php`/`f.php`), `FileListPage`, `DescriptionPage`, and `C411` (1.16.0: C411's API, `https://c411.org/api/torrents/<info hash>` unless another address is given, with the account's key; the answer has `name`, `description` (HTML, tracks in tables: `_presentation_text`), `metadata.nfoContent` (`_nfo_text`) and `files` (`path` in parts, `length`): the dashboard's `private_tracker_api_key` (a secret setting: saved, never sent back), else the one its Prowlarr indexer holds (`Prowlarr.indexer_field`, read every 10 minutes); one request a second). `connectors(conf.page_trackers, key)` (1.15.0) sets them up from `JBG_PAGE_TRACKERS`, which names each indexer, its kind and its API's address; C411 only with a key reader. A result is matched by its indexer name, else by the host of its page among the site addresses Prowlarr lists for that indexer (`Prowlarr.indexer_hosts`, read every 10 minutes), so an aggregator's result pointing at one of these sites is read too |
| `config.py` | `Conf` (every setting, `JBG_*` variables), `load()`, `read_secret()`, path mapping helpers |
| `store.py` | the schema and `Store` (generic `q/one/x/insert/update/get`, titles, episodes, files, events, reliability, blocklist, priors, torrent cache) |
| `tiers.py` | `Streams`, `measure()`, `covers()`, `lost()`, `label()`, `lang_key()`, `sidecar_langs()`, `FLOOR`, `LAST`. Started as a copy of arr-releases (2026-11-05); since 1.6.0 the ladder is built from the dashboard's two lists (`set_ladder`, `make_ladder`, `describe`), and `HOUSEHOLD` is the ladder's languages. Jellyboost's household languages are only checked against them (`beyond_ladder`, a warning) |
| `deluge.py` | `Deluge` (JSON-RPC), `fetch_release()`, `ClientError`, `read_api_key()`. Copied from arr-releases' `clients.py` on 2026-11-05 |
| `jellyboost.py` | `Jellyboost` client for the service endpoints of CONTRACT.md section 3, `TmdbKey`, `Link` |
| `services.py` | writes `service.json` (CONTRACT.md section 1) and creates the downloads folders |

Nothing may import or call Sonarr, Radarr or arr-releases: this repository is self-contained, and `tiers.py` and `deluge.py` are vendored copies.

## Rules everyone applies

- **Required tier and "better".** A file serves the household when `tiers.covers()` returns both household languages. The goal is tier 1 (`tiers.measure`).
  - A **missing** item accepts any measured file with a video of the right length.
  - An **upgrade** accepts a file only when its measured tier is lower than the current one and `tiers.lost(current, new)` is empty, except when the current file is below the floor (`tier >= tiers.FLOOR`): then losing a language is allowed (rule confirmed by the user).
- **A season stays one release** (the group of its files):
  - A missing episode takes the season's group when its release is as good as the best.
  - An upgrade from another, better group moves the season: that group becomes its target (`kv season:<title>:<season>`), and the other episodes are searched again at once. They take the target's release when it is better, or as good and losing nothing, so the season ends up one release; one the target can't match stays as it is.
  - An upgrade by a season pack covers the whole season and is imported whole or not at all: no episode may get worse, and the equal ones come along.
- **Upgrades only when asked** (`conf.auto_upgrade` off, the default): a file in the library is replaced only after someone asked for a better version (`POST /titles/{id}/upgrade`, `schedule.upgrade_at`). An item asked for is searched once: the request ends when that search finds nothing better or no candidate is left, or when the file it brings is tier 1 (a better file still below tier 1 is searched again within the same request). A season moved by an asked upgrade has its other episodes asked too, so it stays one release. Missing items are always searched.
- **The ladder** (`conf.dub_languages`, `conf.sub_languages`, the Languages settings): two ordered lists. Required: the original audio and subtitles in the first subtitle language (a title in a dub language: its audio is enough). Wants, in order: audio in each dub language but the original's, then subtitles in each other subtitle language (all of them for a title in a dub language). Tier = 1 + the missing wants read as a binary number, the first want weighing most; with k wants, T1..T(2^k), then `LAST` (audio in the first subtitle language without its subtitles), then `FLOOR`. The defaults (dub: French; subtitles: English, French) give the ladder grab had before 1.6.0, file for file (`test_tiers`, and 0 of the 745 measured files on the NAS moved). The estimates' features follow (`estimate.feature_names`: `orig`, `<code>_audio` per dub language and the first subtitle language, `<code>_subs` per subtitle language; the French and English names are unchanged, so the group records keep counting). Release titles name a language beyond French and English in plain words (`release._LANG_WORDS`: GERMAN, iTA, NORDiC…), after the title part. Changing a list ranks every file again from its stored streams (`settings.rank_again`); `POST /settings/preview` counts what would move without saving (tier numbers differ between ladders: it counts files below the floor and titles below their best, now and then).
- **Whether a dub exists**, per dub language (`titles.dubs`: `{language: {mark, seen}}`; 1.5.5's French columns are migrated): every search notes it. A release of the title that names the language (French: MULTi or VF), or that audio in the file we have, says yes. For French only, five or more releases of the title without one say none, until one shows up: these indexers tag French releases, not others. An administrator's mark (`POST /titles/{id}/dub`, the Upgrades page) wins over what the searches saw. Without a dub, that language's audio wants count as met (`tiers.effective_of`; default ladder: T3/T4 count as T1/T2): a file at the best that exists is not upgraded, and `/titles` and `/lookup` give that `effectiveTier` (Jellyboost's better-version panel stays away from it).
- **Private trackers keep a ratio** (`conf.private_indexers`): a public release wins at equal quality; an upgrade takes from them only a single release with a grounded estimate, never a season pack. A finished download from them is never removed before it reached `private_seed_ratio` or `private_seed_hours` (whichever first); after that it seeds as long as Deluge seeds it, and is removed once Deluge queues it (more torrents than its `max_active_seeding`; new torrents go to the top) or pauses it. Below `seed_min_free_gb` free on the downloads disk, the oldest seeds past their minimum are removed first.
- **Dubs carried out** (`conf.combine_dubs`, `combine.dub_plan`, `dubbing.py`): when an asked upgrade finds nothing better alone, the search records a dub plan for the file in the library: up to three releases that likely carry an audio language the file lacks (the original, a dub language or the first subtitle language) whose addition lowers its tier. Best first: the tier reached, a checked estimate, the same kind of source, a public tracker, the smaller download (never a private tracker's release: its picture is what it is downloaded for, not one track). The first donor downloads (purpose 'donor', only the item's video); the align worker (`jellyboost-align serve`, a jobs folder in `conf.combine_dir/jobs`, no network) runs `dub-check` then `dub-merge` (its own merged-file check included); grab measures the merged file and swaps it in only when `importer.judge` accepts it (better, nothing lost), the old file in undo. A rejected donor makes way for the next one while the upgrade is still asked for (a cancelled upgrade starts none, and `cancel_upgrade` removes its running donors); the asked upgrade ends with the last. What a rejection leaves (1.12.0, the Carrie case): a verdict on a release holding only this item is blocklisted for the title; one on a release holding more (a season pack: its other episodes' files may fit theirs), or align failing to read what it was given (its `error`, not a `reason`: no such track, an unreadable file), leaves it out for this item only (`Store.reject_for_item`, kv `donor-rejected:<title>`); the library file changing meanwhile, or the worker not answering, leaves nothing. The `combine-failed` event keeps the fault, the scope and align's checks. Donors cost what their one file weighs (`combine.item_bytes`: the episode's file in the torrent's list, else a pack shared among the season's episodes), not the torrent. Two more ways in: an upgrade rejected once measured (no better as a whole; not from a private tracker) that carries an audio language the file lacks becomes the donor itself, without another download; and when an asked upgrade runs out of candidates, the dub plan recorded with its pick is tried before the request ends. A release blocklisted only for being no better once measured (`reason 'not better…'`, its streams kept) stays a donor, ranked as checked: its audio is known.
- **Subtitles carried out** (`conf.combine_subs`, the same plan and `dubbing.py`): the dub plan also lists releases that likely carry a subtitle language of the ladder the file lacks, when adding it lowers the tier (donor `track: "subs"`, ranked with the audio donors by the tier reached). Each kind only starts when its setting is on (`Conf.donor_tracks`). A subtitle donor's source is a text subtitle file of its torrent in that language, else its video: align's `subs-align --lang` takes the text stream in that language (not a forced one) and lines it up against the file's own subtitle (alass: the fullest one in another language, never a forced one, which carries only the foreign lines and would cut a full subtitle into hundreds of pieces; align 1.4.0), else its speech (ffsubsync), then checks it. The candidate's credits and adverts (sites, "subtitles by…", "diterjemahkan oleh…") are left out of the line-up. The speech check asks that lines start on speech clearly more often than the same subtitle shifted (`onset_contrast`); a line-up that is one shift (one piece) pairing at least 90 % of lines with the file's own subtitle within 100 ms waives that contrast (a film whose speech detection is blurry: Mockingjay's own subtitle reached only 0.36), but still needs as many starts on speech as the file's own subtitle, minus the margin (align 1.4.1). Below the contrast, a candidate also passes with at least `onset_contrast_floor` (0.08) when its contrast matches the file's own subtitle's, or it starts on speech clearly more often than that subtitle (align 1.5.0; Carrie's Indonesian subtitle: 0.146 contrast, 0.474 against the own subtitle's 0.348). Align knows every language of `tiers.LANG_CODES` (`test_align_langs` reads its table). When every check holds, the result is saved next to the file as `<name>.<code>.srt` (`importer.add_sidecar`; it follows the file to undo and through dub merges), the file is measured again and its row updated in place; kept only if the tier went down. An upgrade rejected once measured that carries such a subtitle becomes the donor itself, as for audio.
- **Release pages** (`conf.page_reads`, `conf.max_page_reads`, `conf.page_seconds`, `trackers.py`, `choose.apply_page`): a page is one small request where a probe is a download, so after the torrent file lists every candidate whose tracker has a connector and whose tracks are not known yet gets its release page read, before any probe (1.9.0). Cached pages (`torrents.page`, read once ever) are applied first; the rest queue per tracker in ranking order up to the connector's own `max_reads` (`json-api` 80, `c411` 30 at one a second, others 40) and `max_page_reads` in all; the trackers are read side by side, until `page_seconds`. The release name as its group wrote it fills the group, service and source the result's title lacks (so the group's record counts) and adds the languages it names; the page's file list stands in for a magnet's; a description that lists both audio and subtitle languages (a MediaInfo: `Language = English`, `Included subtitles = …`; a French presentation: `Langues` / `Sous-titres` headings then one track a line, `AUDIO 1….: Anglais`; forced-only subtitles do not count, `meta.parse_nfo`) counts as an NFO, and subtitle languages named alone count as present, like subtitle files. A page that fails changes nothing.
- **Probes** (`downloads.probe_header`): the first `probe_bytes` of the main video, read by ffprobe once they arrived and the file's start is written (a torrent writes pieces where they belong: 20 MB elsewhere in the file leaves its first bytes zeros, which ffprobe would call unreadable). A probe that gets no byte for `probe_stall` seconds (no seeds, metadata that never comes) gives up without a verdict, as one that runs past `probe_timeout`; only a readable start that ffprobe refuses is cached as unreadable.
- **Subtitles from subtitle sites** (`conf.opensubtitles_*`, `conf.subdl_api_key`, set on the dashboard; `subtitles.py`): with "Add missing subtitles" on and a site set up, the dub plan of an asked upgrade lists one subtitle donor per missing subtitle language of the ladder whose addition lowers the tier, before the release donors, even when the search found no release (outcome `nothing-better`). Starting it (`Searcher.grab_donor`) asks every site (TMDB id; an episode: the series' and its numbers; OpenSubtitles also the library file's hash), ranks their candidates together (a hash match first, then the closest release name, never a machine translation, no season pack), downloads the best (a zip is unpacked) and records a ready donor (a `completed` download of purpose `donor` whose file is that subtitle) that `dubbing.py` lines up and checks like a release's subtitle. A rejected one makes way for the next, up to `max_subtitle_tries` per language, then the release donors; a site whose daily quota is used up is left out for the rest of the request, as is one refusing its key (HTTP 401/403), which `health.degraded` names until it answers again (kv `subtitle-site:<name>`).
- **Settings from the dashboard** (`settings.py`): a few `Conf` fields (`GET /settings`) can be changed over the API; they are stored in `kv` (`setting:<field>`) and applied over the environment's value at start and at once on a change. A secret one (`Setting.secret`, PrivateTracker's API key) is listed with type `secret`, an empty value and `isSet`, and the settings event says only `set` or `cleared`.
- **No API key in the database** (1.12.0): search decisions hold Prowlarr's results, whose URLs carry Prowlarr's and a private tracker's keys. `Store.secrets` (set by `__main__`) names them; `searches.decision` is written with placeholders (`@@secret:prowlarr@@`) put back when read, and any other `apikey=`/`api_key=`/`token=` value is dropped. Rows of earlier versions are redacted once at start (kv `secrets-redacted`), when every key can be read.
- **The current file is never removed without a measured better one.** The replaced file moves to `conf.undo_dir` for `undo_days`, as `files.state='replaced'` with `undo_path`.
- **Library layout** (what Jellyfin expects): `movies/<Name> (<year>) [tmdbid-<id>]/<release name>.<ext>` and `series/<Name> (<year>) [tmdbid-<id>]/Season <N>/<release name>.<ext>` (1.14.0): the TMDB id in the folder name makes Jellyfin look the title up by id instead of guessing from the name, which once matched "100 Days of Deception" to Highlander. When the title already has a folder (`titles.folder`), use it; an untagged folder already on disk (`<Name> (<year>)`, or `<Name>` for a series) is reused, never doubled (`Importer.new_folder`). File names keep the release name; sidecar subtitles keep their language suffix (`<release name>.en.srt`).
- **Events:** every state change calls `store.event(kind, title_id, episode_id, download_id, **data)`.
- **Reliability:** `store.bump("group:<g>", grabbed=1)` and the same for `"indexer:<i>"`, on grab, import, failure, blocklist and stall. On import, `honest=1` when the measured tier ≤ the estimate's `likelyTier`, else `overpromised=1`.
- **Dry run** (`conf.dry_run`): searches, NFO reads, probes and plans run; nothing is added to Deluge for a full download, and nothing is copied or deleted in the library.
- **Import root** (`conf.import_root`): when set, imports go under it instead of `conf.library` (rollout test), and Jellyfin isn't asked to scan.

## Modules to build

### A. Library: `tmdb.py`, `jellyboost.py`, `probe.py`, `library.py`

- `tmdb.Tmdb(key)`: `key` is the API key or a function giving the current one. TMDB v3, about 10 requests a second, a 429 waits once.
  - `movie(tmdb_id)` returns `{tmdb_id, imdb_id, name, original_name, original_language (tiers.lang_key of the ISO code), year, names, local_names, status, release_date}`. `names` covers the title, original title, alternative titles and the French title from `translations`; `local_names` maps each language TMDB translates the title to (`tiers.lang_key`) to its titles, the language's home region first (fr-FR before fr-CA). `release_date` is the digital release from `release_dates` (type 4), else the theatrical one.
  - `tv(tmdb_id)` returns `{… same fields, seasons: [{season, episodes: [{episode, name, air_date}]}]}`, without season 0.
  - `find_tmdb(imdb_id=…, tvdb_id=…)` returns the TMDB id.
  - The key comes from Jellyboost (`GET /Jellyboost/Services/Tmdb`), cached and fetched again daily or when TMDB answers 401 (`jellyboost.TmdbKey`). `JBG_TMDB_KEY` overrides it.
- `jellyboost.Jellyboost(url, token)`: the service endpoints of CONTRACT.md section 3, with the headers `X-Jellyboost-Service` and `X-Jellyboost-Token`. No service holds a Jellyfin API key.
  - `movies()` / `series()` / `episodes(series_id)` page through `GET /Jellyboost/Services/Library` (`kind`, `seriesId`, `startIndex`, `limit`). They return `{id, name, original_title, year, path, tmdb_id, imdb_id, tvdb_id, series_id, season, episode}`. Paths are the ones Jellyfin sees (`/media/...`).
  - `refresh(paths)` calls `POST /Jellyboost/Services/Scan` with `{paths}`.
  - `languages()` (`GET /Languages`), `tmdb_key()` (`GET /Tmdb`) and `ping()` (`GET /Ping`; true when the answer names us).
  - `Link` tracks whether Jellyboost answers: `waiting` until the first answer, then `ok` or `down`.
- `probe.ffprobe(path) -> {streams: Streams, duration, video: bool}`: runs `ffprobe -show_entries stream=codec_type:stream_tags=language,title:format=duration -of json` with a timeout. Add `tiers.sidecar_langs` of the folder's subtitle files to `subs`. `probe.measure(path, original_language)` returns `{streams, tier, label, covers, duration}`.
- `library.Library(conf, store, jellyboost, tmdb)`:
  - `sync()` reads every movie, series and episode through Jellyboost, then for each:
    - upsert the title (TMDB data for new titles, refreshed every `conf.tmdb_hours`);
    - upsert its episodes from TMDB, plus the ones Jellyboost lists;
    - record the current file (state 'current', origin 'library'), measured with `probe` when it's new or its size/mtime changed;
    - mark files whose path vanished as 'deleted'.
  - Series in the library get `wanted=1` (follow new episodes) when `conf.follow_returning` is set and TMDB says "Returning Series". Episodes after the newest episode on disk are wanted.
  - `sync()` returns counts and emits `scanned`. It never deletes or moves anything on disk.
  - `measure_file(path, title, episode_id)` is exposed for the importer.

### B. Downloads and import: `downloads.py`, `importer.py`

- `downloads.Downloads(conf, store, deluge)`:
  - `start(title, episode_ids, candidate, purpose, search_id) -> download_id`:
    1. fetch the .torrent (`prowlarr.torrent_bytes`) or the magnet;
    2. add it to Deluge at `conf.downloads_deluge` with label `conf.label`;
    3. select only the video files of the wanted episodes (plus sidecar subtitles);
    4. record the row (state 'downloading') and bump `grabbed`.
    In dry run, raise `DryRun`.
  - `poll()` updates progress, rate, ETA and state from Deluge (`web.update_ui`); a finished torrent becomes 'completed'.
  - Stall watchdog: port the logic of `arr_releases/stall.py` (dead, stalled, too slow, outage pauses) to these downloads. A judged download is removed with its data, blocklisted, and bumps `stalled`; the scheduler then tries the next candidate.
  - `remove(download_id, blocklist: bool, reason)`.
  - `probe_header(candidate, title) -> Streams | None` downloads only the first `conf.probe_bytes` of the main video (file priorities plus first-pieces priority, in a probe folder under `downloads_deluge`), ffprobes the partial file, then always removes the torrent with its data. One at a time; timeout `conf.probe_timeout`. MP4 with the index at the end returns None. The result is cached in `store.torrent_put(key, probe=…)`.
- `importer.Importer(conf, store, library, jellyboost)`:
  - `run(download_id)` on a 'completed' download:
    1. map each video file to its episode (`release.parse` of the file name, else the only episode);
    2. measure it;
    3. check the duration against TMDB's or the current file's (±10 %);
    4. accept or reject per the rules above;
    5. copy into the layout through a temporary name, then rename;
    6. move the replaced file to undo and update `files`;
    7. ask Jellyboost to scan the folder (`POST /Jellyboost/Services/Scan`).
    It sets state 'imported' or 'rejected'. A rejected release goes on the blocklist with its measured streams. Errors set 'failed'.
  - `restore(file_id)` puts a replaced file back from undo, if it's still there.
  - `purge_undo()` deletes undo files older than `undo_days`.

### C. Searching and scheduling: `search.py`, `scheduler.py`

- `search.Searcher(conf, store, prowlarr, nfo_reader, downloads)`:
  - `decide(title_id, season=None, episode=None, reason) -> search dict`:
    1. build the `choose.Target` from the title and episode rows;
    2. `prowlarr.search_target`: the title, the original title and the title in each ladder language (`Target.local_names`, from `titles.local_names` in `tiers.HOUSEHOLD` order) always, other names up to `MAX_QUERIES`; then screen, dropping blocklisted keys;
    3. rank with `store.priors_list()` and reliability;
    4. for the top `max_torrent_reads`, read the .torrent file list (cached);
    5. for the top `max_nfo_reads` with an NFO, read it (`nfo_reader`, when `conf.nfo_reads`);
    6. for the top `max_probes` whose estimate is still unsure (source 'title' or 'prior' and p_all between 0.2 and 0.8), `downloads.probe_header` when `conf.probe_reads`;
    7. rank again, then pick.
  - The pick must be **expected better than the current file**: for an upgrade, the candidate's likely tier is below the current measured tier. Otherwise the outcome is 'nothing-better'.
  - It stores the search (top 20 candidates as `to_dict`, rejections counted, the pick and the reason), emits `searched`, and returns it.
- `scheduler.Scheduler(conf, store, searcher, downloads, importer, library)`:
  - `tick()` every `conf.tick`:
    1. `downloads.poll()` and the stall watchdog;
    2. import the completed downloads;
    3. walk the due items in `schedule`: wanted and missing, or below tier 1 with an upgrade asked for (or `auto_upgrade`), and not tried within backoff;
    4. search them and start the pick (at most `max_downloads` running);
    5. update the schedule.
  - Backoff: 1 h, 6 h, 1 day, then 7 days. After a 'nothing-better', 30 days. A new episode's first search waits until 6 hours after its air date. A movie waits until its `release_date`.
  - A rejected or stalled download leads to the next candidate of the same search (up to `max_attempts`) before falling back to backoff.
  - `request(kind, tmdb_id, seasons, requested_by) -> title`: create or update the title from TMDB, mark wanted, and schedule now. It's used by the API.
  - `ask_upgrade(title_id, season, episode)`, `cancel_upgrade(title_id, season)` and `stop(title_id, season, downloads)`: the dashboard's "Find a better version", its cancel, and "Stop" (nothing wanted, followed or searched any more, running downloads cancelled without blocklist; the files stay).
  - Library sync every `conf.library_hours`, and undo purge daily.

### D. API and process: `api.py`, `__main__.py`, Dockerfile, deploy

`api.Api(conf, store, scheduler, searcher, downloads, importer, library)`:
- JSON over `http.server.ThreadingHTTPServer`, with a `Authorization: Bearer` token (`hmac.compare_digest`) except on `/health`.
- Errors are `{error}` with 400, 401, 404 or 409.

| Call | Body / query | Returns |
|---|---|---|
| `GET /health` | | `{ok, jellyboost ("ok"\|"waiting"\|"down"), prowlarr, deluge, titles, files, downloadsActive, dryRun, degraded: [reason]}` |
| `GET /titles` | `kind`, `tmdb`, `wanted` | `[TitleSummary]` |
| `GET /titles/{id}` | | `Title`: summary plus `episodes` (`[{id, season, episode, name, airDate, wanted, file: FileSummary or null}]`), `seasons` (`[{season, wanted, episodes, aired, onDisk}]`), `downloads` (active), `schedule` |
| `POST /titles` | `{kind, tmdbId, seasons?: [n], follow?: bool, requestedBy?}` | `Title`; creates or updates, marks wanted, schedules a search now |
| `PATCH /titles/{id}` | `{wanted?, follow?, seasons?: {"1": true}, episodes?: {"<id>": false}}` | `Title`. Archive and prune set `wanted=false` here |
| `POST /titles/{id}/search` | `{season?, episode?, download?: bool}` | `Search` (with `downloadId`, the newest download started from it, else null); synchronous; `download=true` also starts the pick |
| `GET /searches/{id}`, `GET /searches?titleId=&plans=1` | `plans=1`: only searches with a combination plan | `Search` (with `plan`) / `[SearchSummary]` (`plan`: `{likelyLabel, gain, carriedOut, base, donors: [{title, tracks}]}` or null) |
| `GET /titles/{id}/files` | | `[FileSummary]`, current and replaced |
| `DELETE /files/{id}` | `?keep=1` only forgets it | deletes the file and its sidecars from disk, `state='deleted'`, item unwanted |
| `POST /files/{id}/restore` | | puts a replaced file back from undo |
| `POST /titles/{id}/rescan` | | first re-reads the title from Jellyboost's Library (`library.sync_title`: a file that came back, e.g. restored from `/archives`, has its old row reactivated as `current`), then re-measures the title's files from disk |
| `POST /lookup` | `{paths: [Jellyfin paths]}` | `[{path, titleId, episodeId, fileId, tier, tierLabel, streams, covers}]` |
| `GET /downloads` | `state=active\|all`, `titleId` | `[Download]`: id, titleId, episodeIds, purpose, title, indexer, state, progress, size, sizeLeft, rate, eta, expected tier label. `progress` is 0-100 (the store keeps a 0-1 ratio), `sizeLeft = size - done`; see CONTRACT.md §2 |
| `DELETE /downloads/{id}` | `?blocklist=1` | removes it |
| `GET /events` | `after`, `limit`; or `latest=n`: the newest n | `[Event]`, oldest first |
| `GET /settings`, `PATCH /settings` | PATCH: `{key: value or null}` (null: back to the environment's) | `{settings: [{key, group, type, value, default, overridden, label, help, min, max, unit}]}` |
| `GET /seeding` | | `{deluge: {connected, maxActiveSeeding, seeding, queued, freeGb, minFreeGb} or null, torrents: [{downloadId, titleId, titleName, episodes, release, indexer, private, state, ratio, seedingHours, size, uploaded, addedAt, minimumMet, status}]}`: finished downloads still in Deluge |
| `DELETE /seeding/{downloadId}` | | removes the torrent and its data now (409 when the download is not finished) |
| `GET /wanted` | | `[{titleId, kind, name, year, tmdbId, requestedBy, source, follow, missing, upgrades, downloads, nextAt, lastAt, lastOutcome, seasons: [{season, missing, upgrades}]}]` |
| `POST /titles/{id}/stop` | `{season?, downloads?: true}` | `Title` plus `cancelledDownloads` |
| `POST /titles/{id}/upgrade`, `DELETE /titles/{id}/upgrade` | POST `{season?, episode?, requestedBy?}`; DELETE `?season=` | `{items}`; 409 when nothing is below tier 1 (or below the best that exists) |
| `POST /titles/{id}/dub` | `{language, mark: "none" \| "exists" \| null}` | the title; drops the upgrades asked for what does not exist. `POST /titles/{id}/french-dub` `{mark}` (1.5.5) is the same for French |
| `POST /settings/preview` | `{dubLanguages?, subLanguages?}` | `{files, titles, floor, floorNow, belowBest, belowBestNow, ladder}`; 400 for lists that make no ladder. `GET`/`PATCH /settings` also answer `ladder`: the tiers, what each needs |
| `GET /reliability` | `kind=group\|indexer` | `{key: counts}` |
| `GET /priors` | `group` | per group and class: n and feature rates |

- `TitleSummary`: `{id, kind, tmdbId, imdbId, name, year, originalLanguage, status, releaseDate, available, wanted, source, hasFile, tier, tierLabel, episodes: {total, aired, onDisk, wanted}, searching, downloading, addedAt, requestedBy}`.
- `FileSummary`: `{id, path (Jellyfin path), size, sceneName, streams, tier, tierLabel, covers, state (current, replaced or archived), measuredAt, episodeId, origin (library, grab or combined), replacedAt}`.
- Library sync skips items whose path is not under `JBG_LIBRARY` (archived items on another disk): counted as `outside`, never measured, never marked deleted. Their current rows, if the file is gone from here, become `archived`.
- `available` is true when a movie's `release_date` is today or earlier, or when a series has an aired episode.

`__main__.py`:
- `python -m jellyboost_grab` loads the config, the store and the clients. It runs the first library sync in the background, then the scheduler thread and the API, and stops cleanly on SIGTERM.
- CLI: `sync`, `search <titleId> [season episode]`, `request movie|series <tmdbId> [seasons…]`, `status`.

Container (see README.md; discovery and the calls to Jellyboost are in CONTRACT.md):
- Base `python:3.12.7-slim` plus `ffmpeg`, running as uid:gid 1001:1002 (the owner of the library and of Deluge's files).
- Mounts: the library at `/media` (read-write, the path Jellyfin sees, so `JBG_LIBRARY` and `JBG_LIBRARY_JELLYFIN` are both `/media`), the host's `/mnt/downloads` at `/downloads` (the service creates `/downloads/jellyboost-grab`, `probe/` and `nfo/`), Prowlarr's `config.xml` (read-only) at `/config/prowlarr.xml`, Deluge's web password (read-only) at `/config/deluge.password`, its own folder of the `jellyboost-services` volume at `/jellyboost-services/jellyboost-grab`, and the data volume at `/data`.
- Bridge network with the port published on `127.0.0.1` only; it listens on `0.0.0.0:7980` inside (`JBG_LISTEN`). Jellyboost, Prowlarr and Deluge are reached at `host.docker.internal`.
- At start: create the downloads folders, write `service.json`, then wait until Jellyboost answers `Ping` with our token (retry every 30 seconds; `/health` says `"jellyboost": "waiting"` and the scheduler doesn't start; the API answers meanwhile).
- No Deluge password: degraded mode (searches and plans only, as a dry run), reported in `/health` as `degraded: ["deluge-password"]`.
