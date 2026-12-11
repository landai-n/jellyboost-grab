# jellyboost-grab: replacing Sonarr and Radarr

Status: design, nothing built. A service for Jellyboost only.

## Why

Sonarr and Radarr choose a release from its title, with scores that stand in for what we care about: whether everyone in the household can watch the file. A title cannot say which subtitles a release has, so the scores guess.

"A Couple of Lies" (Swedish) shows how that goes wrong:

| Release | Score | What it holds |
|---|---|---|
| `S01.MULTi.AD.1080p.WEB…-BYOR` (PrivateTracker) | 44, grabbed | Swedish and French audio; Swedish and French subtitles; no English subtitles (below the floor) |
| `S01E01.1080p.WEB.h264-GRACE` | 3 | Swedish and English audio; 35 subtitle languages, English and French included (T3) |

**Neither release is the best possible file.** The best file is the GRACE video with the French dub from BYOR added: Swedish, English and French audio, and subtitles in every household language. No release offers that file; only combining the two produces it.

arr-releases already corrects some of this after the download. It measures the file, walks to a better release, and adds a missing dub or subtitle from another source. But it has to do it through the arrs' API: interactive search, ManualImport, queue deletes, history polling and their logs. Half of its code works around tools built for another goal.

jellyboost-grab does the whole job with our rules from the start: choose, download, check, combine, import and upgrade. It has no UI, only an API, and Jellyboost is the interface.

## Scope

**Kept as they are:**
- **Prowlarr:** indexers, tracker definitions, FlareSolverr, cookies. jellyboost-grab searches through Prowlarr's API.
- **Deluge:** downloads, with its WireGuard variant.
- **Jellyfin/Jellyboost:** the library, the household's languages and all the UI.

**Replaced:**
- Sonarr and Radarr.
- arr-releases, which becomes part of jellyboost-grab. Its tiers, walk, stall watchdog, subtitle and dub steps (arr-align), and the Tiers API move over.

**Retired:** Jellyseerr. Requests go through Jellyboost Discover only, so no Sonarr/Radarr-compatible API is needed.

**Dropped:**
- The 4K ladder: 1080p only. The Radarr profile `4K-ORIGINAL+FRANCAIS` goes away.
- Anything the code doesn't use (from the API inventory): calendars, wanted/cutoff lists, import lists, collections, usenet, notifications other than telling Jellyfin, quality definitions and several profiles.

**Size:** 38 series (337 episode files) and 169 movies (126 files). Speed doesn't matter, so the design aims for simplicity and checks everything it can.

## Principles

1. **The goal is a file everyone in the household can watch.**
   - The household is the set of people Jellyboost knows, with the languages they understand (Settings → Langue).
   - What gets downloaded follows one ladder for the whole household, set by an administrator on grab's settings page: the dub languages (audio wanted) and the subtitle languages (the first one required), most important first. People's own languages decide what each of them is shown and played, and what the ladder should cover (grab warns about a household language the lists leave out), but never the downloads by themselves: one person's profile must not change what is replaced for everyone.
   - For each title, the **required tier** follows from that ladder and the original language (`tiers.py`). Today's lists: dub French; subtitles English, French.
   - The tiers stay as they are; what changes is that they're read from Jellyboost instead of being fixed.
2. **Tiers are measured, never guessed.** A file's tier comes from ffprobe and its sidecar files. A release's tier before download is an estimate with a confidence; the choice is made on the estimate, and the result is checked on the file.
3. **The current file is never removed without a measured better one.** This is the walk's rule, applied to the first download and to combined files.
4. **One video file per title** (MULTILINGUAL.md, decision 6). When no release reaches the required tier, the missing tracks are added to that file from other releases (combining, below), never kept as a second copy.
5. **Every decision is recorded with its reason:** why this release, why that one was rejected, what was combined from where. Jellyboost can show it, and we can fix the rules from real cases.

## Choosing a release

The Prowlarr search sends up to three of the title's names, each without accents and, when it has some, also as written (1.12.2). Indexers match the letters as typed: most release names carry no accents (PublicTracker5 answers "90 Day Fiancé" with 7 results, "90 Day Fiance" with 95), but some do, and PublicTracker's "90 Day Fiancé 2014 S06" pack is missing from the 100 results "90 Day Fiance" gets. Names in other scripts are sent as they are. Release titles are read with HTML entities decoded: PublicTracker's reach Prowlarr as "90 Day Fianc&amp;eacute;".

For each candidate from a Prowlarr search, step by step:

1. **Parse the title** with our own parser (`release.py`, standard library only): title and the alternative titles in parentheses, year, season and episodes, resolution, source, service, group. Then apply our language tags: `MULTi`, `VFF`, `VFQ`, `VFI`, `TRUEFRENCH`, `VOSTFR`, `SUBFRENCH`, `DUAL`, `DUBBED`, `NORDiC`… Reject releases for the wrong title, episode or resolution: 1080p, or 720p as a stand-in (1.12.2). A 720p release is kept only when no 1080p one is left (old seasons of reality shows: 90 Day Fiancé S06 exists only in 720p with seeders), never for an upgrade of a 1080p file. The 720p file is searched again on the NOTHING_BETTER interval even with upgrades off, and a 1080p release as good (same tier) replaces it: grab measures no picture size, so the resolution comes from the release and file names (`choose.sharper`).
2. **Estimate the tracks** from these sources, best first:
   - **The release's NFO or MediaInfo:** some releases carry an `.nfo` with a MediaInfo dump that lists every audio and subtitle track with its language. jellyboost-grab adds the torrent with only the `.nfo` selected (a few KB) and parses the `Audio #n` / `Text #n` blocks or the free-form "Langue(s) / Sous-titres" lines. It's nearly certain when present.
     - **How common it is:** for "A Couple of Lies", 1 of the 5 PrivateTracker torrents had an `.nfo` (Floppy), and none of BYOR's.
     - **Release pages:** the tracker page often shows the MediaInfo. Trackers whose pages answer a plain request have a connector (1.8.0, `trackers.py`), one per kind of site: an open tracker's JSON API (the description, where uploaders paste a MediaInfo summary, and the file list its magnets lack), a release page with a description and a file list, and a release page that gives the release name as its group wrote it (the site's own title has no group). C411's website needs a login, but its API gives a release's presentation with the account's key (the one Prowlarr searches with); uploaders list the tracks there ("Langue(s)", "Sous-titre(s)", in tables), next to the release's name, its NFO and its files (1.16.0). Which indexer is read with which kind is configuration (`JBG_PAGE_TRACKERS`, 1.15.0).
   - **The torrent's file list:** read from the `.torrent` before anything downloads. It shows subtitle files shipped next to the video (`Subs/English.srt`, `movie.fr.srt`), whether there is an NFO, and how many videos a pack holds. Magnet-only results (PublicTracker, PublicTracker4) have no file list until their metadata is fetched through Deluge.
   - **The first 20 MB of the video,** as a fallback, only when there is no NFO, the NFO has no track list, or it contradicts the title. The track list of an MKV is in its first megabytes (details below). Certain.
   - **What past releases showed:** every file we measured is recorded with its group, indexer and source (NF, AMZN, WEB…) and the tracks it held. After a few files, "GRACE WEB releases carry English and French subtitles" and "BYOR MULTi releases from PrivateTracker carry no English subtitles" become numbers. This decides which candidates are worth reading an NFO or probing for. It also stands in when neither is possible (no seeders).
   - **The title:** what it promises (MULTi means French audio; VOSTFR means French subtitles). This is all the arrs use.
3. **Expected tier = the tier of the estimated tracks, weighted by confidence.** The ranking is: expected tier, then confidence, then reliability (below), then source (WEB-DL ahead of re-encodes), then seeders (a dead torrent is no use), then size.

### What past releases taught us

Every release we see, download or measure leaves a trace, kept per release group, group and language class, service and indexer:
- **What it held:** the tracks of every measured file. It feeds the estimates above.
- **How it went:** grabbed, imported, failed, blocklisted, stalled (from the watchdog), and download speed.
- **Whether it was honest:** the tier its title (or NFO) promised against the tier measured. A group whose MULTi titles keep hiding missing English subtitles loses trust in its titles.
- **How it combined:** for donors, whether its dub or subtitles lined up with the base (same cut, same speed). That makes it a better or worse donor next time.

**Ranking:** "what it held" sets the expected tier. "How it went" adds a penalty (a group or indexer failing 30 % of the time or more ranks below an equal one). "Whether it was honest" decides how much the title alone is trusted. Below 3 files, nothing counts, and the title rules stand.

**From day one:** the first library scan measures every file already in the library with ffprobe and reads its release name from the file name. That makes "what it held" per group and language class available before the first search. Indexers and delivery counts start empty and grow from jellyboost-grab's own searches, downloads and measurements. Nothing is read from Sonarr or Radarr.
4. **Read the NFOs of the best few** (up to 5), probe those still unsure (up to 3), then choose. If the best single release is below the required tier, plan a combination (next section) before downloading anything.

All trackers are treated the same way: NFO reads, probes and in-order downloads (below) are allowed everywhere.

### Probing the first 20 MB

jellyboost-grab adds the torrent to Deluge paused, with only the main video file selected, and asks for the first pieces first. Once about 20 MB have arrived (enough for the track headers), it runs ffprobe on that part, then either:
- **continues** the download, if it's the chosen release; or
- **removes** it, keeping what it learned.

A season pack is probed on its first episode. MP4 can store its index at the end; such files are probed from the last pieces, else not probed at all.

## Combining releases to reach the required tier

When no single release reaches the household's required tier, jellyboost-grab builds the file from two sources: a **base release** for the video, plus the missing tracks taken from **donors**. This uses the subtitle and dub steps already built in arr-releases (arr-align: alass and ffsubsync for subtitles, GCC-PHAT offset curves for dubs). It now plans them before downloading instead of noticing afterwards.

**Planning:**
1. **The base** is the release with the best expected tier that can be completed. Ties go to the better video: source, then size, then seeders. In "A Couple of Lies" that is GRACE: original audio plus English and French subtitles.
2. **The missing tracks** are what separates the base from the required tier. For each one, the cheapest donor:
   - **Subtitles:** first a subtitle file (OpenSubtitles or Bazarr, hash match first), then a release that carries it, judged by its NFO.
   - **Audio (a dub):** a release whose NFO or probe shows it, preferably the same source and length as the base (WEB with WEB, same streaming service), since those line up best.
3. **The plan** is recorded and visible in Jellyboost before anything downloads. For example: "GRACE + French audio from BYOR → T1 for everyone".
4. **If no donor exists,** the base is imported alone. The title goes on the "cannot serve" list with what's missing, and is searched again weekly.

**Doing it:**
1. Download the base and import it as usual. People can watch it while the rest is done.
2. Download each donor; for a donor wanted for one track, download only its video file.
3. Line up each track with arr-align:
   - Dubs: `dub-check`, then `dub-merge`. A flat offset curve, or a known speed change that is flat once stretched, else rejected.
   - Subtitles: `subs-align`, with every check of the subtitle step.
4. Mux the accepted tracks into a new file with mkvmerge. Check that file: its duration, that every track decodes, and that the alignment holds at every quarter.
5. Swap it in through the safe swap. The previous file is kept aside for 30 days, and the "Out of sync" button in Jellyboost reverts any added track.
6. Remove the donor download once the result is accepted. A donor that fails is blocklisted for that track and the next one is tried.

**Limits and costs:**
- **It downloads more:** a donor is a full release, about 1 to 4 GB per movie or episode. It runs only when the household can't be served otherwise.
- **A different cut or edit** (extended, censored, other intros) gives a curve that isn't flat. The dub is then rejected, as today. A subtitle can still be lined up against the audio.
- **The combined file isn't the torrent's file,** so Deluge can't seed it from the library. The base's original stays in the download folder for seeding, as long as Deluge's seeding rules keep it.
- **Measuring first:** the subtitle and dub checks are built but not yet measured on our own films (arr-releases README, "Measuring"). Combining is switched on once those measurements pass, and its first runs keep the previous file until someone has watched a few minutes.

## Monitoring, searching, importing

- **The library comes from Jellyfin.** Jellyfin already knows every movie, series and episode, with its TMDB id and file path: 397 movie folders today, more than Radarr ever tracked. jellyboost-grab reads them through Jellyboost's service endpoints (its own token, no Jellyfin API key), measures each file with ffprobe, and keeps the result. A rescan every 6 hours, and after each import, picks up changes made by hand.
- **Requests come from Jellyboost Discover,** which calls jellyboost-grab's API instead of Radarr and Sonarr.

- **Metadata: TMDB only,** like Jellyfin and the multilingual work. It provides ids, original language, seasons and episodes, air dates and release dates. Series switch from TVDB ids to TMDB ids. Scene numbering (TheXEM) is left out until a series needs it.
- **What is wanted:** per movie, season and episode, a `wanted` flag. An archived or pruned title is `wanted = false`, the job monitoring does in the arrs today.
  - A requested movie or season is wanted.
  - A series already in the library follows its new episodes by default when TMDB lists it as still running ("Returning Series"); the API can turn that off.
  - Movies and episodes already in the library are kept, and upgraded when they're below the required tier.
- **Searching:**
  - when a title is added or requested;
  - when an episode airs or a movie comes out digitally (from the TMDB dates, with a delay so better releases have time to appear);
  - then with backoff (1 h, 6 h, 1 day, then weekly) while something is still missing or below the required tier;
  - later, Prowlarr's per-indexer RSS feeds matched against what is wanted. With 38 series, the timed searches are enough to start.
- **Download and import:**
  - Deluge with label `jellyboost-grab`.
  - When the download finishes, measure it. **If it's lower than expected,** it goes on the blocklist with the tracks it held (which feeds "past releases"), and the next candidate is tried.
  - A file must also last as long as expected: within 10% of the file it replaces, else of TMDB's runtime. A series' TMDB runtime is a typical episode, and TMDB lists double-length episodes at it too (90 Day Fiancé S06: 86-min files, 43 min on TMDB), so against it an episode may run up to 2.5 times longer (1.12.3). An episode whose file is rejected while others of the same pack get in is still missing and searched again on the backoff (1.12.3; it used to wait 30 days as "imported").
  - **Otherwise** it's **copied** into the library. Downloads are on another disk (`/mnt/downloads` on the NVMe, the library on the main volume), so hard links aren't possible; Deluge keeps seeding the original.
  - The layout stays as today, so Jellyfin sees no change: `series/<Title>/Season N/<release name>.mkv` and `movies/<Title> (<year>)/…`. Sidecar subtitles come along.
  - Jellyfin is then asked to scan that folder only.
- **Upgrades:** the walk, as today, now without a detour through the arrs. It runs on request, and also **automatically after an import that lands below the required tier.** It also runs when a household member adds a language, which raises the required tier.
- **Stall watchdog:** as today (dead, stalled or too slow, with the outage pauses). It now acts on jellyboost-grab's own downloads only. A missing item's download that is the only release left is **held**, not removed (1.13.0): it stays in Deluge, since its seeders may come back and peers behind routers reach us only on their next tracker announce (up to an hour), and it uses no download slot. Every hour the scheduler searches again; the first other release that brings all its episodes starts, and then the held one is removed and blocklisted. It is no longer held once it downloads well again. Before this, 90 Day Fiancé S06 (one release on PublicTracker) was removed and blocklisted after an hour without seeders, leaving nothing to download. Upgrades are removed as before: the file they would replace is there.
- **Removing and archiving:** a file is deleted only when Jellyboost asks (prune) or when a measured better file replaces it. Archive and restore use the same API.

## Watching while it downloads

A title being downloaded can be played before it finishes, as soon as enough of it has arrived and the download outpaces the playback.

**How it plays:**
1. **Download in order.** For a download someone wants to watch, Deluge downloads the pieces in order (`sequential_download`), starting with the first and last pieces (the MKV index).
2. **jellyboost-grab serves the file over HTTP** (`GET /stream/{download}/{file}`, with range requests). A range that hasn't arrived yet waits for it instead of returning zeros. A request far ahead of what's downloaded (a seek) moves those pieces to the front of the queue. Deluge's API offers sequential download and file priorities, but not "this piece now". That takes libtorrent's piece deadlines, through a small Deluge plugin; plugins are Python and run inside Deluge, so the VPN and the single client stay.
3. **Jellyfin sees an item at once:** a `.strm` file in the library pointing to that URL, in the title's usual folder. Every client can play it: direct play where the client can, otherwise Jellyfin remuxes or transcodes from the stream.
4. **On import, the real file replaces the `.strm`.** That makes a new Jellyfin item, so Jellyboost moves the watch state (played, position, favourite) from the placeholder to it. That's the same kind of transfer as an archive restore.

**When it's offered:**
- Only once the measured download rate beats the file's bitrate with a margin.
- Jellyboost's download card shows "Playable now" or "Playable in ~N min", from the rate, the bitrate and what has arrived.
- Playback near the end of what has arrived pauses to buffer rather than failing.

**Limits:**
- **A seek past what has arrived** waits for those pieces, from a few seconds to minutes depending on the seeders.
- **Only the base can be watched early.** Tracks combined in later appear once the combined file replaces it (the position is kept).
- **The release may still change.** It is the one chosen and checked. If its measured tier is lower than estimated, the walk may still replace it after the download, as for any file.
- **SyncPlay** works as long as everyone stays inside what has arrived. Otherwise the group waits for the slowest buffer, as it does today.

## API

JSON over HTTP with a bearer token, on the NAS only.

| Resource | Calls | Replaces |
|---|---|---|
| `titles` | `GET /titles?tmdb=`, `GET /titles/{id}`, `POST /titles` {tmdb, kind, seasons}, `PATCH /titles/{id}` {wanted, seasons} | movie, series, episode, lookup, editor, monitor |
| `files` | `GET /titles/{id}/files` (tracks, tier, what was combined from where), `DELETE /files/{id}`, `POST /titles/{id}/rescan` | moviefile, episodefile, Rescan* |
| `searches` | `POST /titles/{id}/search` {season?, episode?}, `GET /searches/{id}` (candidates with their estimates, sources and reasons, and the combination plan) | *Search commands, release |
| `downloads` | `GET /downloads` (progress, ETA, expected tier, role: base or donor), `DELETE /downloads/{id}` {blocklist} | queue, RefreshMonitoredDownloads |
| `walks` | as arr-releases today | arr-releases `/walks` |
| `tiers` | `GET /tiers`, `/tiers/summary`, `POST /lookup` {paths}, `/cannot-serve`, `/alignments`, `/revert` | arr-releases |
| `events` | `GET /events?after=<cursor>` (grabbed, imported, combined, upgraded, rejected, deleted) | history polling |
| `stream` | `GET /stream/{download}/{file}` (range requests that wait for pieces), `POST /downloads/{id}/watch` (download in order, create the `.strm`) | new |
| `health` | `GET /health` (Prowlarr, Deluge and the VPN, disk) | system/status |

**Household languages** are read from Jellyboost (`Jellyboost/Languages`), so jellyboost-grab knows the required tier without its own settings.

**Consumers to move:**
- **Jellyboost Discover** (ArrClient): requests, badges, progress. It becomes `titles` + `downloads` + `searches`. Its Radarr and Sonarr settings become one URL and token.
- **Jellyboost Archive** (ArrArchiveClient): matching, snapshots, unmonitor, delete, restore. It becomes `titles` + `files`. `ArrPathMap` goes away, because jellyboost-grab gives paths as Jellyfin sees them.
- **Jellyboost Releases and Archiverr:** already on the arr-releases API, which stays as it is.

## Build

- **Python, grown from arr-releases.** Its tiers, stall watchdog, Deluge client, subtitle and dub steps are reused (the parts that don't call the arrs), and so is the arr-align image for combining. Standard library only: the title parser, the `.torrent` reader and the NFO parser are ours.
- **Storage:** SQLite, holding:
  - titles, episodes, and files with their measured tracks;
  - releases seen, with their estimates, sources and results;
  - combination plans and results;
  - blocklist, downloads, decisions and events.
- **Deployment:** one container next to Deluge, with the media and the downloads mounted. ffprobe runs in the container (the image adds `ffmpeg`), and the library is mounted at `/media`, the path Jellyfin sees, so no path mapping is needed by default.
- **Another option, not chosen: inside Jellyboost (C#).** It would avoid a service and reuse its TMDB client and ffprobe. But every downloader change would restart the media server and stop playback, and it would mix our code into a fork that merges from upstream.
- **Rough size**, on top of what is reused:

  | Part | Lines |
  |---|---|
  | Parsing, estimating, NFO, probing, scheduler, import, API | about 3,000 |
  | Combining (planning, donors, mux and checks; the alignment exists already) | about 800 |
  | Watching while downloading (Deluge plugin, `/stream`, moving the watch state in Jellyboost) | about 800 |

## Rollout

No step depends on Sonarr or Radarr.

1. **Build and test** against fakes, then for real on the NAS with dry runs: search, choose and plan without downloading, reading the library from Jellyfin.
2. **Test downloads** into a scratch folder outside the library, on a few titles, to check the whole flow: choose, download, measure, reject or accept, copy, Jellyfin scan.
3. **Cut over:**
   - Jellyboost (Discover, Archive, Releases) switches to jellyboost-grab's API.
   - Sonarr, Radarr, Jellyseerr and arr-releases stop. Their containers and configs are kept for a month, for rollback only.
   - Anything the arrs wanted but never found is not carried over. The cut-over prints that list so it can be requested again in Discover.
4. **Combining**, switched on once the subtitle and dub checks pass their measurements on our films. Until then, plans are recorded but not carried out. Dubs passed (2026-11-05) and are carried out since 1.5.0 when "Add missing dubs" is on, for an asked upgrade with no better release. Subtitles passed with the onset rule (2026-11-06: 43 of 192 lined-up results accepted, none wrong) and are carried out since 1.7.0 when "Add missing subtitles" is on, the same way; the result is a subtitle file next to the video.
5. **Watching while downloading:** the Deluge plugin, `/stream`, the `.strm` placeholders and moving the watch state in Jellyboost.

## Risks

- **Parsing edge cases** that Sonarr has learned over years: anime, absolute numbering, daily shows, "S01E01E02" files, misnamed packs. Our library has little of that. Every release jellyboost-grab can't place is logged, never guessed.
- **NFOs that lie or are missing.** An NFO is checked against the file after download, like any estimate. One that disagrees lowers the trust in that group's NFOs.
- **TMDB vs scene numbering** for a few series: handled one series at a time with an override table.
- **Tracker rules:** NFO reads, probes and in-order downloads are used on every tracker, private ones included. If a tracker complains, a per-indexer switch can turn them off there.
- **Combining relies on the alignment checks.** A bad dub kept by mistake is the worst outcome. Hence the measurements first, the 30-day undo and the "Out of sync" button.
- **We maintain it.** No upstream fixes, so every indexer or parser change is ours to make.
