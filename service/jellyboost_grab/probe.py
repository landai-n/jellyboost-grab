"""ffprobe a file into Streams, duration and tier."""
from __future__ import annotations

import json
import logging
import os
import subprocess
from typing import Callable

from . import tiers

log = logging.getLogger("jbg.probe")


class ProbeError(Exception):
    pass


def ffprobe(path: str, timeout: float = 120, run: Callable = subprocess.run) -> dict:
    """{streams: Streams, duration: float|None, video: bool}; sidecar subtitle languages are added to subs."""
    cmd = ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:stream_tags=language,title:format=duration",
           "-of", "json", path]
    try:
        p = run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ProbeError(f"ffprobe timed out on {path}") from None
    except OSError as e:
        raise ProbeError(f"ffprobe not runnable: {e}") from None
    if p.returncode != 0:
        raise ProbeError(f"ffprobe failed ({p.returncode}) on {path}: {(p.stderr or '').strip()[:200]}")
    try:
        data = json.loads(p.stdout or "{}")
    except ValueError:
        raise ProbeError(f"ffprobe gave no JSON for {path}") from None
    streams = tiers.streams_from_ffprobe(data)
    folder, name = os.path.split(path)
    try:
        streams.subs += tiers.sidecar_langs(name, os.listdir(folder or "."))
    except OSError:
        pass
    try:
        duration = float((data.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        duration = None
    video = any(s.get("codec_type") == "video" for s in data.get("streams") or [])
    return {"streams": streams, "duration": duration, "video": video}


def measure(path: str, original_language: str | None, timeout: float = 120, run: Callable = subprocess.run) -> dict:
    """{streams, tier, label, covers, duration, video}"""
    r = ffprobe(path, timeout, run)
    t = tiers.measure(r["streams"], original_language).tier
    return {"streams": r["streams"], "tier": t, "label": tiers.label(t),
            "covers": tiers.covers(r["streams"], original_language), "duration": r["duration"], "video": r["video"]}
