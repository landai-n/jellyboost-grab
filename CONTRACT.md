# Contract between jellyboost-grab and Jellyboost

Two directions, one shared folder. The example requests and responses in `contract/` are the source of truth. grab's tests check its API against them; Jellyboost's CI checks its GrabClient and its service endpoints against the same files, at the version pinned in `jellyboost/grab.ref`.

## 1. The shared folder (discovery)

- **The volume:** `jellyboost-services`.
  - Jellyboost mounts all of it at `/jellyboost-services`.
  - grab mounts only its own subfolder, `jellyboost-grab`, at `/jellyboost-services/jellyboost-grab`.
- **grab writes `jellyboost-grab/service.json`** at start, and whenever its token or URL changes. It writes atomically (temporary name, then rename), mode 600:
  ```json
  {"name": "jellyboost-grab", "url": "http://127.0.0.1:7980", "token": "<random, 43 chars>", "version": "1.0.0"}
  ```
  `url` is where Jellyboost reaches grab (`JBG_ADVERTISE_URL`). `token` is used both ways (below).
- **Jellyboost reads every `*/service.json`** every 30 seconds. A folder whose `service.json` is gone, or whose token changed, invalidates the old token.

## 2. Jellyboost calls grab

`Authorization: Bearer <token>` on every call except `/health`. The API is the one in `BUILD.md`, section "D. API and process"; its examples are in `contract/grab-*.json`.

**Units.** `progress` is a percentage, 0 to 100. `eta` is in seconds, `rate` in bytes per second, and sizes (`size`, `sizeLeft`, a file's `size`) in bytes; `sizeLeft` is `size` minus what is done. Dates are ISO 8601.

## 3. grab calls Jellyboost (service endpoints)

- **Headers:** `X-Jellyboost-Service: jellyboost-grab` and `X-Jellyboost-Token: <token>`.
  - Custom headers rather than `Authorization`, which Jellyfin's own authentication reads.
  - The token must equal the one in that service's current `service.json`.
  - These endpoints accept nothing else, and the token is good for nothing else in Jellyboost.
- **The URL:** grab reaches Jellyboost at `JBG_JELLYBOOST_URL` (default `http://host.docker.internal:8096`).

| Call | Returns |
|---|---|
| `GET /Jellyboost/Services/Library?kind=movie\|series\|episode&seriesId=&startIndex=0&limit=500` | `{"items": [LibraryItem], "total": n}` |
| `POST /Jellyboost/Services/Scan` `{"paths": ["/media/series/X/Season 1"]}` | 204. Jellyfin scans those folders (`ILibraryMonitor` / provider refresh of the folder) |
| `GET /Jellyboost/Services/Languages` | `{"household": ["fr", "en"], "users": [{"metadataLanguage": "fr", "understood": ["fr", "en"]}]}` (no names or ids) |
| `GET /Jellyboost/Services/Tmdb` | `{"apiKey": "<TMDB plugin key, else Jellyfin's built-in key>"}` |
| `GET /Jellyboost/Services/Ping` | `{"name": "jellyboost-grab", "jellyboostVersion": "10.11.11-jb.N"}` |

- **`LibraryItem`:** `{"id": "<jellyfin item id, N format>", "kind": "movie|series|episode", "name", "originalTitle", "year", "path", "tmdbId", "imdbId", "tvdbId", "seriesId", "season", "episode"}`.
  - `path` is the path as Jellyfin sees it (`/media/...`). grab mounts the library at the same path.
  - Missing values are `null`.
  - Series have their folder as `path`; episodes and movies have the video file.
- **Errors:**

  | Status | Meaning |
  |---|---|
  | 401 | missing or wrong token |
  | 404 | unknown service name |
  | 400 | bad parameters |

  The body is `{"error": "..."}`.

## 4. Versions

grab's `version` follows semver. Jellyboost's Services page warns when the running version differs from the one in `grab.ref`. A breaking change to anything in this file bumps grab's major version and updates `contract/`.
