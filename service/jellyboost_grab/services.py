"""Discovery (CONTRACT.md section 1): service.json in the shared folder, written atomically, mode 600."""
from __future__ import annotations

import json
import logging
import os

from . import __version__

log = logging.getLogger("jellyboost-grab.services")

NAME = "jellyboost-grab"


def document(conf) -> dict:
    return {"name": NAME, "url": conf.advertise_url, "token": conf.token, "version": __version__}


def sync_service_json(conf) -> str:
    """Write service.json unless it already says the same; returns its path."""
    path = os.path.join(conf.services_dir, "service.json")
    try:
        with open(path, encoding="utf-8") as f:
            if json.load(f) == document(conf):
                return path
    except (OSError, ValueError):
        pass
    return write_service_json(conf)


def write_service_json(conf) -> str:
    """Write <services_dir>/service.json through a temporary name and a rename; returns its path."""
    folder = conf.services_dir
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "service.json")
    tmp = os.path.join(folder, f".service.json.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(document(conf), f)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def ensure_dirs(conf) -> bool:
    """The downloads folder and its probe/ and nfo/ subfolders, which this service creates.
    False when they can't be created (no downloads mount, as on staging)."""
    try:
        for sub in ("", "probe", "nfo", "combine", "combine/jobs"):
            os.makedirs(os.path.join(conf.downloads_local, sub) if sub else conf.downloads_local, exist_ok=True)
    except OSError as e:
        log.warning("cannot create the downloads folder %s: %s", conf.downloads_local, e)
        return False
    return True
