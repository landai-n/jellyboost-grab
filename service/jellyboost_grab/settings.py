"""Settings changed from Jellyboost's dashboard (GET/PATCH /settings): a few Conf fields, kept in the kv table as
`setting:<field>` and applied over the environment's value at start and on every change. The other fields stay
environment only (paths, services, secrets, and what is read once at start)."""
from __future__ import annotations

import json
from dataclasses import dataclass

from . import tiers
from .config import Conf

LADDER = ("dub_languages", "sub_languages")


@dataclass(frozen=True)
class Setting:
    field: str            # the Conf field
    key: str              # the API name
    group: str            # languages | downloads | upgrades | private | library
    label: str
    help: str
    min: float | None = None
    max: float | None = None
    unit: str | None = None
    secret: bool = False  # a key: saved, never sent back (GET says whether one is set)


SETTINGS = [
    Setting("dub_languages", "dubLanguages", "languages", "Dub languages",
            "Audio wanted in these languages, besides the original, most important first (comma-separated, for "
            "example: French). Can be empty."),
    Setting("sub_languages", "subLanguages", "languages", "Subtitle languages",
            "Subtitles wanted in these languages, most important first. The first one is required: a file without it "
            "is below the ladder unless the film is in a dub language (for example: English, French). Changing either "
            "list ranks every file again; files are still upgraded only when asked, unless automatic upgrades are on."),
    Setting("max_downloads", "maxDownloads", "downloads", "Downloads at once",
            "Full downloads running together (probes and NFO reads do not count).", 1, 20),
    Setting("auto_upgrade", "autoUpgrade", "upgrades", "Upgrade files automatically",
            "Off: a file in the library is replaced by a better release only when asked (Find a better version). "
            "On: every file below tier 1 is searched again on its own."),
    Setting("combine_dubs", "combineDubs", "upgrades", "Add missing dubs",
            "When a better version is asked for and no single release is better, download a release that has the "
            "missing audio (the original or a dub language), line its audio up with the file and add it as a track. The merged "
            "file replaces the old one only if it checks out; the old one stays in the undo folder."),
    Setting("combine_subs", "combineSubs", "upgrades", "Add missing subtitles",
            "When a better version is asked for and no single release is better, download a release that has the "
            "missing subtitles (a subtitle language of the tiers), line them up with the file and save them next to it. "
            "They are kept only if their timing checks out against the film's speech."),
    Setting("opensubtitles_api_key", "opensubtitlesApiKey", "upgrades", "OpenSubtitles API key",
            "With Add missing subtitles on, a missing subtitle language is looked for on the subtitle sites set up here "
            "(a subtitle made for this very file first), before any release is downloaded for it. The key of an API "
            "consumer of your opensubtitles.com account.", secret=True),
    Setting("opensubtitles_username", "opensubtitlesUsername", "upgrades", "OpenSubtitles user name",
            "The opensubtitles.com account the downloads count against (its daily quota)."),
    Setting("opensubtitles_password", "opensubtitlesPassword", "upgrades", "OpenSubtitles password",
            "The password of that account.", secret=True),
    Setting("subdl_api_key", "subdlApiKey", "upgrades", "Subdl API key",
            "Subdl is searched along with OpenSubtitles for a missing subtitle language (it has many Indonesian, "
            "Arabic and Asian subtitles). The key of your subdl.com account (free).", secret=True),
    Setting("private_indexers", "privateIndexers", "private", "Private trackers",
            "Prowlarr indexers with a ratio to keep, comma-separated. At equal quality a public release wins; an upgrade "
            "takes only a checked single release from them, never a season pack."),
    Setting("private_tracker_api_key", "privateTrackerApiKey", "private", "Private tracker API key",
            "Lets grab read a private tracker's release presentations (the tracks they list) for its candidates, on "
            "the tracker JBG_PAGE_TRACKERS reads with a keyed API. Leave empty to use the key of its Prowlarr indexer.",
            secret=True),
    Setting("private_seed_hours", "privateSeedHours", "private", "Minimum seeding time",
            "A download from a private tracker is never removed before it has seeded this long or reached the ratio "
            "below. After that it keeps seeding until Deluge's queue stops it (more torrents than Deluge's maximum "
            "of active seeds) or the downloads disk runs low.", 0, 24 * 365, "hours"),
    Setting("private_seed_ratio", "privateSeedRatio", "private", "Minimum ratio",
            "See the minimum seeding time: whichever comes first.", 0, 100),
    Setting("seed_min_free_gb", "seedMinFreeGb", "private", "Free space to keep on the downloads disk",
            "Below it, the oldest seeds that met their minimum are removed first.", 0, 100000, "GB"),
    Setting("follow_returning", "followReturning", "library", "Follow returning series",
            "Series found in the library whose TMDB status is Returning Series take new episodes as they air."),
    Setting("library_hours", "libraryHours", "library", "Library rescan", "Hours between two reads of the library.",
            1, 24 * 7, "hours"),
    Setting("undo_days", "undoDays", "library", "Keep replaced files",
            "Days a file replaced by an upgrade stays in the undo folder.", 0, 365, "days"),
]
BY_KEY = {s.key: s for s in SETTINGS}


def _type(value) -> str:
    return "bool" if isinstance(value, bool) else "int" if isinstance(value, int) else \
        "float" if isinstance(value, float) else "text"


def _coerce(s: Setting, kind: str, raw):
    if kind == "bool":
        if not isinstance(raw, bool):
            raise ValueError(f"{s.key} must be true or false")
        return raw
    if kind == "text":
        if not isinstance(raw, str) or len(raw) > 500:
            raise ValueError(f"{s.key} must be a text")
        return raw.strip()
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{s.key} must be a number")
    if kind == "int" and int(raw) != raw:
        raise ValueError(f"{s.key} must be a whole number")
    value = int(raw) if kind == "int" else float(raw)
    if (s.min is not None and value < s.min) or (s.max is not None and value > s.max):
        raise ValueError(f"{s.key} must be between {s.min:g} and {s.max:g}")
    return value


class Settings:
    def __init__(self, conf: Conf, store, on_ladder=None):
        self.conf, self.store = conf, store
        self.on_ladder = on_ladder or (lambda: rank_again(store))  # the ladder changed: every file ranked again
        self.defaults = {s.field: getattr(conf, s.field) for s in SETTINGS}  # the environment's values
        self.apply()

    def _stored(self) -> dict:
        out = {}
        for r in self.store.q("SELECT key, value FROM kv WHERE key LIKE 'setting:%'"):
            field = r["key"].split(":", 1)[1]
            if field in self.defaults:
                try:
                    out[field] = json.loads(r["value"])
                except ValueError:
                    pass
        return out

    def apply(self) -> None:
        stored = self._stored()
        for s in SETTINGS:
            value = self.defaults[s.field]
            if s.field in stored:
                try:
                    value = _coerce(s, _type(self.defaults[s.field]), stored[s.field])
                except ValueError:
                    pass  # a value saved by an older version that no longer fits: the default
            setattr(self.conf, s.field, value)
        try:
            changed = tiers.set_ladder(self.conf.dub_languages, self.conf.sub_languages)
        except ValueError:  # a value an older version accepted: the environment's lists
            changed = tiers.set_ladder(self.defaults["dub_languages"], self.defaults["sub_languages"])
        if changed:
            self.on_ladder()

    def get(self) -> dict:
        stored = self._stored()
        return {"settings": [self._shown(s, stored) for s in SETTINGS]}

    def _shown(self, s: Setting, stored: dict) -> dict:
        value, default = getattr(self.conf, s.field), self.defaults[s.field]
        out = {"key": s.key, "group": s.group, "type": "secret" if s.secret else _type(default),
               "value": "" if s.secret else value, "default": "" if s.secret else default,
               "overridden": s.field in stored, "label": s.label, "help": s.help, "min": s.min, "max": s.max,
               "unit": s.unit}
        if s.secret:
            out["isSet"] = bool(value)
        return out

    def patch(self, body: dict) -> dict:
        """{key: value | None (back to the default)}; all or nothing."""
        changes = {}
        for key, raw in body.items():
            s = BY_KEY.get(key)
            if s is None:
                raise ValueError(f"unknown setting {key}")
            changes[s] = None if raw is None else _coerce(s, _type(self.defaults[s.field]), raw)
        if any(s.field in LADDER for s in changes):  # the two lists make one ladder: checked together
            value = {f: next((v for s, v in changes.items() if s.field == f), getattr(self.conf, f)) for f in LADDER}
            value = {f: self.defaults[f] if v is None else v for f, v in value.items()}
            lad = tiers.make_ladder(value["dub_languages"], value["sub_languages"])
            for s in list(changes):
                if s.field in LADDER and changes[s] is not None:  # stored as the names tiers knows
                    changes[s] = ", ".join(lad.dubs if s.field == "dub_languages" else lad.subs)
        for s, value in changes.items():
            if value is None:
                self.store.x("DELETE FROM kv WHERE key=?", (f"setting:{s.field}",))
            else:
                self.store.kv_put(f"setting:{s.field}", json.dumps(value))
        if changes:
            self.apply()
            self.store.event("settings", None, changed={s.key: ("set" if v else "cleared") if s.secret else v
                                                         for s, v in changes.items()})
        return self.get()


def rank_again(store, ladder: tiers.Ladder | None = None, dry: bool = False) -> dict:
    """Every measured file's tier on the current ladder (or `ladder`), from its stored streams. Returns {files: whose
    tier changes, floor: files in the library below the ladder, belowBest: titles in the library below the best that
    exists}: the last two mean the same on any ladder, tier numbers do not. `dry` changes nothing (a preview)."""
    lad = ladder or tiers.current_ladder()
    moved, titles, floor, below = 0, set(), 0, set()
    rows = store.q("SELECT f.id, f.title_id, f.streams, f.tier, f.covers, f.state, t.original_language, t.dubs FROM files f"
                   " JOIN titles t ON t.id=f.title_id WHERE f.streams IS NOT NULL")
    for f in rows:
        st = f["streams"] or {}
        streams = tiers.Streams(audio=list(st.get("audio") or []), subs=list(st.get("subs") or []))
        tier = tiers.measure(streams, f["original_language"], lad).tier
        if f["state"] == "current":
            floor += tier >= lad.floor
            if (tiers.effective_of(tier, f, lad) or 0) > 1:
                below.add(f["title_id"])
        covers = tiers.covers(streams, f["original_language"])  # the household is the ladder's languages
        if not dry and covers != (f["covers"] or []) and tier == f["tier"]:
            store.update("files", f["id"], {"covers": covers})
        if tier == f["tier"]:
            continue
        moved += 1
        titles.add(f["title_id"])
        if not dry:
            store.update("files", f["id"], {"tier": tier, "covers": covers})
    if not dry and moved:
        store.event("ranked-again", None, files=moved, titles=len(titles))
    return {"files": moved, "titles": len(titles), "floor": floor, "belowBest": len(below)}
