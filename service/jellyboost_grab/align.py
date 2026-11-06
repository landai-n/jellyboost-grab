"""The align worker's jobs folder (align/arr_align/serve.py): grab writes <id>.job.json, the worker answers
<id>.result.json. Both see the folder, the library and the downloads at the same paths."""
from __future__ import annotations

import json
import os
import time

ALIVE = 120  # seconds: a worker that has not rewritten worker.json for longer is down


class AlignJobs:
    def __init__(self, folder: str, clock=time.time):
        self.folder, self._clock = folder, clock

    def _path(self, jid: str, ext: str) -> str:
        return os.path.join(self.folder, jid + ext)

    def submit(self, jid: str, args: list[str]) -> None:
        os.makedirs(self.folder, exist_ok=True)
        tmp = self._path(jid, ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"args": args}, f)
        os.replace(tmp, self._path(jid, ".job.json"))

    def result(self, jid: str) -> dict | None:
        """The worker's answer {exit, result}, once; None while it is waiting or running."""
        path = self._path(jid, ".result.json")
        try:
            with open(path, encoding="utf-8") as f:
                answer = json.load(f)
        except (FileNotFoundError, ValueError):
            return None
        os.remove(path)
        return answer

    def cancel(self, jid: str) -> None:
        for ext in (".job.json", ".result.json"):
            try:
                os.remove(self._path(jid, ext))
            except FileNotFoundError:
                pass

    def worker(self) -> dict | None:
        """The worker's last heartbeat {at, version, alive}; None when it never started."""
        try:
            with open(os.path.join(self.folder, "worker.json"), encoding="utf-8") as f:
                beat = json.load(f)
        except (FileNotFoundError, ValueError):
            return None
        return {**beat, "alive": self._clock() - float(beat.get("at") or 0) < ALIVE}
