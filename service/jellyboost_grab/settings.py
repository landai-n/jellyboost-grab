"""Settings changed from Jellyboost's dashboard (GET/PATCH /settings): a few Conf fields, kept in the kv table as
`setting:<field>` and applied over the environment's value at start and on every change. The other fields stay
environment only (paths, services, secrets, and what is read once at start)."""
from __future__ import annotations

import json
from dataclasses import dataclass

from .config import Conf


@dataclass(frozen=True)
class Setting:
    field: str            # the Conf field
    key: str              # the API name
    group: str            # downloads | upgrades | private | library
    label: str
    help: str
    min: float | None = None
    max: float | None = None
    unit: str | None = None


SETTINGS = [
    Setting("max_downloads", "maxDownloads", "downloads", "Downloads at once",
            "Full downloads running together (probes and NFO reads do not count).", 1, 20),
    Setting("auto_upgrade", "autoUpgrade", "upgrades", "Upgrade files automatically",
            "Off: a file in the library is replaced by a better release only when asked (Find a better version). "
            "On: every file below tier 1 is searched again on its own."),
    Setting("combine_dubs", "combineDubs", "upgrades", "Add missing dubs",
            "When a better version is asked for and no single release is better, download a release that has the "
            "missing audio (the original or French), line its audio up with the file and add it as a track. The merged "
            "file replaces the old one only if it checks out; the old one stays in the undo folder."),
    Setting("private_indexers", "privateIndexers", "private", "Private trackers",
            "Prowlarr indexers with a ratio to keep, comma-separated. At equal quality a public release wins; an upgrade "
            "takes only a checked single release from them, never a season pack."),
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
    def __init__(self, conf: Conf, store):
        self.conf, self.store = conf, store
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

    def get(self) -> dict:
        stored = self._stored()
        return {"settings": [
            {"key": s.key, "group": s.group, "type": _type(self.defaults[s.field]), "value": getattr(self.conf, s.field),
             "default": self.defaults[s.field], "overridden": s.field in stored, "label": s.label, "help": s.help,
             "min": s.min, "max": s.max, "unit": s.unit} for s in SETTINGS]}

    def patch(self, body: dict) -> dict:
        """{key: value | None (back to the default)}; all or nothing."""
        changes = {}
        for key, raw in body.items():
            s = BY_KEY.get(key)
            if s is None:
                raise ValueError(f"unknown setting {key}")
            changes[s] = None if raw is None else _coerce(s, _type(self.defaults[s.field]), raw)
        for s, value in changes.items():
            if value is None:
                self.store.x("DELETE FROM kv WHERE key=?", (f"setting:{s.field}",))
            else:
                self.store.kv_put(f"setting:{s.field}", json.dumps(value))
        if changes:
            self.apply()
            self.store.event("settings", None, changed={s.key: v for s, v in changes.items()})
        return self.get()
