"""arr-align serve: the worker of jellyboost-grab. It runs the commands grab drops in a jobs folder, one at a time, so the
container needs no network and grab no Docker access.

  <jobs>/<id>.job.json      {"args": ["dub-check", "--kept", ...]}   written by grab (atomically)
  <id>.running              while it runs (a worker that restarts answers it with an error)
  <id>.result.json          {"exit": 0|2, "result": {...verdict...}}  written atomically, read and removed by grab
  worker.json               {"at": unix time, "version"}: rewritten every poll, grab's sign of life
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import threading
import time

from . import VERSION


def _write(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, default=float)
    os.replace(tmp, path)


def run_job(args: list[str]) -> dict:
    """One command, its verdict as it would print it."""
    from . import cli  # imported here: cli imports this module

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            code = cli.main(args)
        except SystemExit as e:  # argparse
            code = int(e.code or 2)
    text = out.getvalue().strip().splitlines()
    try:
        result = json.loads(text[-1]) if text else {"ok": False, "error": "no output"}
    except ValueError:
        result = {"ok": False, "error": "unreadable output: " + text[-1][:200]}
    return {"exit": code, "result": result}


def once(jobs: str) -> str | None:
    """Run the oldest waiting job; returns its id, or None when there was none."""
    waiting = sorted((os.path.getmtime(os.path.join(jobs, n)), n) for n in os.listdir(jobs) if n.endswith(".job.json"))
    if not waiting:
        return None
    name = waiting[0][1]
    jid = name[:-len(".job.json")]
    running = os.path.join(jobs, jid + ".running")
    try:
        os.replace(os.path.join(jobs, name), running)
    except FileNotFoundError:
        return None  # taken back by grab
    try:
        with open(running, encoding="utf-8") as f:
            args = json.load(f)["args"]
        answer = run_job([str(a) for a in args])
    except Exception as e:  # noqa: BLE001 - a bad job must not stop the worker
        answer = {"exit": 2, "result": {"ok": False, "error": f"{type(e).__name__}: {e}"}}
    _write(os.path.join(jobs, jid + ".result.json"), answer)
    os.remove(running)
    return jid


def serve(jobs: str, poll: float = 5.0, forever: bool = True) -> None:
    os.makedirs(jobs, exist_ok=True)
    for n in os.listdir(jobs):  # left by a worker that stopped in the middle
        if n.endswith(".running"):
            jid = n[:-len(".running")]
            _write(os.path.join(jobs, jid + ".result.json"),
                   {"exit": 2, "result": {"ok": False, "error": "the align worker restarted during the job"}})
            os.remove(os.path.join(jobs, n))
    beat = os.path.join(jobs, "worker.json")
    _write(beat, {"at": time.time(), "version": VERSION})
    if forever:  # also during a long merge
        def heartbeat():
            while True:
                time.sleep(poll)
                _write(beat, {"at": time.time(), "version": VERSION})
        threading.Thread(target=heartbeat, name="heartbeat", daemon=True).start()
    while True:
        if once(jobs) is None:
            if not forever:
                return
            time.sleep(poll)
