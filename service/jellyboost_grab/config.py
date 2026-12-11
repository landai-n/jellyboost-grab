"""Configuration from JBG_* environment variables (deploy passes an env file)."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass


@dataclass
class Conf:
    db: str = "/data/grab.db"
    listen_host: str = "0.0.0.0"  # inside the container; the host publishes the port on 127.0.0.1 only
    listen_port: int = 7980
    token_file: str = "/data/token"
    token: str = ""
    # ---- discovery (CONTRACT.md section 1)
    advertise_url: str = "http://127.0.0.1:7980"     # where Jellyboost reaches us
    services_dir: str = "/jellyboost-services/jellyboost-grab"
    # ---- services
    prowlarr_url: str = "http://host.docker.internal:9696"
    prowlarr_config_xml: str = "/config/prowlarr.xml"
    jellyboost_url: str = "http://host.docker.internal:8096"
    tmdb_key: str = ""                # optional override; normally the key comes from Jellyboost
    deluge_url: str = "http://host.docker.internal:8112"
    deluge_password_file: str = "/config/deluge.password"
    label: str = "jellyboost-grab"
    # ---- paths: the library as this service sees it, and as Jellyfin sees it
    library: str = "/media"           # the library is mounted at the path Jellyfin sees
    library_jellyfin: str = "/media"
    movies_dir: str = "movies"
    series_dir: str = "series"
    import_root: str = ""             # set: imports go there instead of the library (rollout test)
    undo_dir: str = "/media/.jellyboost-grab/undo"
    undo_days: int = 30
    # downloads: the same folder as Deluge and as this service see it
    downloads_deluge: str = "/downloads/jellyboost-grab"
    downloads_local: str = "/downloads/jellyboost-grab"
    # ---- behaviour
    dry_run: bool = False             # search, choose and plan; download nothing
    search_gap: float = 15            # seconds between two Prowlarr queries
    torrent_reads: bool = True        # read the .torrent file list of the best candidates
    nfo_reads: bool = True            # read NFOs through Deluge (NFO-only torrents)
    probe_reads: bool = True          # read the first 20 MB when nothing else tells
    max_torrent_reads: int = 8
    page_reads: bool = True           # read the trackers' release pages of the candidates (trackers.py)
    max_page_reads: int = 200         # pages fetched in one search, all trackers (each has its own limit too)
    page_seconds: float = 40          # time a search may spend reading pages; trackers are read side by side
    page_trackers: str = ""           # which indexers have a connector: "<indexer>=<kind>[ <API address>]", comma-separated
    max_nfo_reads: int = 5
    max_probes: int = 3
    probe_bytes: int = 20 * 1024 * 1024
    probe_timeout: int = 300
    probe_stall: int = 90             # a probe that gets no byte for this long gives up (no seeds, no metadata)
    max_downloads: int = 3            # downloads running at once (probes excluded)
    max_attempts: int = 4             # downloads tried per item and search round
    tick: float = 30                  # scheduler and download poll
    library_hours: float = 6
    tmdb_hours: float = 24
    follow_returning: bool = True     # series in the library follow new episodes when TMDB says "Returning Series"
    # ---- the tier ladder (tiers.set_ladder): audio wanted in the dub languages, subtitles in the subtitle languages,
    # the first of which is required; comma-separated language names or codes, most important first
    dub_languages: str = "french"
    sub_languages: str = "english, french"
    auto_upgrade: bool = False        # files below tier 1 are searched again on their own (else only when asked)
    # ---- dubs (combine.dub_plan): when an upgrade finds no better release, a donor's audio track is merged into the
    # file by the align worker (jellyboost-align serve), through a jobs folder both see at the same path
    combine_dubs: bool = False
    # ---- subtitles (combine.dub_plan too): a donor's subtitle in a missing language, lined up by the same worker
    # (subs-align), is written next to the file as <name>.<lang>.srt
    combine_subs: bool = False
    # OpenSubtitles (subtitles.py), a source of subtitle donors before releases; set on the dashboard
    opensubtitles_api_key: str = ""
    opensubtitles_username: str = ""
    opensubtitles_password: str = ""
    subdl_api_key: str = ""
    max_subtitle_tries: int = 3       # subtitles from the sites tried per missing language, best first
    combine_dir: str = "/downloads/jellyboost-grab/combine"   # merged files are written here; jobs/ inside
    align_hours: float = 6            # a job not answered in this time fails

    def donor_tracks(self) -> tuple[str, ...]:
        """What donors may give: "audio" (Add missing dubs), "subs" (Add missing subtitles)."""
        return tuple(k for k, on in (("audio", self.combine_dubs), ("subs", self.combine_subs)) if on)
    # ---- private trackers (ratio): a public release wins at equal quality, upgrades take checked single releases only,
    # and what is downloaded from them seeds at least until either minimum is reached, then until Deluge's queue stops it
    private_indexers: str = ""        # comma-separated Prowlarr indexer names
    private_tracker_api_key: str = ""  # a keyed tracker API's key (page_trackers), set on the dashboard; empty: Prowlarr's
    private_seed_ratio: float = 1.0
    private_seed_hours: float = 72
    seed_min_free_gb: float = 50      # below this on the downloads disk, the oldest seeds past their minimum go first
    # ---- stall watchdog (as arr-releases)
    grace: int = 600
    stall_min: int = 3600
    slow_window: int = 7200
    slow_rate: int = 100 * 1024
    max_eta: int = 48 * 3600
    max_replacements: int = 5
    wg_max_age: int = 180             # seconds without a WireGuard handshake before downloads pause (wireguard variant only)

    def private(self, indexer: str | None) -> bool:
        """Whether results of this indexer come from a private tracker (ratio rules)."""
        names = {n.strip().lower() for n in self.private_indexers.split(",") if n.strip()}
        return (indexer or "").strip().lower() in names

    def library_path(self, jellyfin_path: str) -> str:
        """A Jellyfin path (/media/series/X/…) as this service sees it (same path by default)."""
        return _swap(jellyfin_path, self.library_jellyfin, self.library)

    def jellyfin_path(self, local_path: str) -> str:
        return _swap(local_path, self.library, self.library_jellyfin)

    def deluge_to_local(self, path: str) -> str:
        return _swap(path, self.downloads_deluge, self.downloads_local)


def _swap(path: str, old: str, new: str) -> str:
    old, new = old.rstrip("/"), new.rstrip("/")
    if path == old or path.startswith(old + "/"):
        return new + path[len(old):]
    return path


def ensure_token(path: str) -> str:
    """The API token; a random one is created (mode 600) when the file is missing."""
    try:
        with open(path, encoding="utf-8") as f:
            token = f.read().strip()
        if token:
            return token
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    return token


def read_secret(path: str) -> str:
    """A secret from a file, or '' when the file is missing."""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except (FileNotFoundError, PermissionError, IsADirectoryError):
        return ""


def load(env: dict | None = None) -> Conf:
    env = os.environ if env is None else env
    conf = Conf()
    for name, default in Conf.__dataclass_fields__.items():
        key = "JBG_" + name.upper()
        if key not in env or name == "token":
            continue
        raw = env[key]
        value = getattr(conf, name)
        if isinstance(value, bool):
            setattr(conf, name, raw.strip().lower() in ("1", "true", "yes", "on"))
        elif isinstance(value, int):
            setattr(conf, name, int(raw))
        elif isinstance(value, float):
            setattr(conf, name, float(raw))
        else:
            setattr(conf, name, raw)
    listen = env.get("JBG_LISTEN")
    if listen:
        host, _, port = listen.rpartition(":")
        conf.listen_host, conf.listen_port = host or conf.listen_host, int(port)
    conf.token = ensure_token(conf.token_file)
    return conf
