"""arr-align: line up a subtitle or a dub with a video file, and check the result.

Every command prints one JSON verdict on stdout ({"ok": true|false, ...}); the exit code
is 0 when the command ran (whatever the verdict) and 2 when it could not run (missing
file, unreadable media). arr-releases runs it with `docker run --rm` on the files.

  arr-align subs-align  --video V --sub S --out O [--ref R] [--lang fre] [--audio-lang eng]
                        (S may be another release's video: its text subtitle in --lang is taken)
  arr-align subs-check  --video V --sub S [--ref R]           (checks only, no lining up)
  arr-align dub-check   --kept K --dub D --ref-lang eng --dub-lang fre
  arr-align dub-merge   --kept K --dub D --out O --ref-lang eng --dub-lang fre --offset S
                        [--ratio Q --stretch tempo|rate --sample-rate N]
  arr-align merged-check --file M --ref-stream 0 --dub-stream 1
  arr-align harness     ...                                    (see harness.py)
  arr-align synth --out DIR                                    (synthetic test media)
  arr-align thresholds                                         (print the thresholds in use)
  arr-align serve --jobs DIR                                   (jellyboost-grab's worker: see serve.py)
Options: --thresholds FILE (JSON overrides)
"""
from __future__ import annotations

import argparse
import json
import sys

from . import VERSION, dub, harness, media, serve, subs, synth, thresholds


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="arr-align", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--thresholds")
    sp = p.add_subparsers(dest="cmd", required=True)
    for name in ("subs-align", "subs-check"):
        s = sp.add_parser(name)
        s.add_argument("--video", required=True)
        s.add_argument("--sub", required=True)
        s.add_argument("--out")
        s.add_argument("--ref")
        s.add_argument("--lang")
        s.add_argument("--audio-lang")
    s = sp.add_parser("dub-check")
    for a in ("--kept", "--dub"):
        s.add_argument(a, required=True)
    s.add_argument("--ref-lang")
    s.add_argument("--dub-lang")
    s.add_argument("--workdir")
    s.add_argument("--curve", action="store_true", help="keep the per-window curve in the output")
    s = sp.add_parser("dub-merge")
    for a in ("--kept", "--dub", "--out"):
        s.add_argument(a, required=True)
    s.add_argument("--ref-lang")
    s.add_argument("--dub-lang")
    s.add_argument("--offset", type=float, required=True)
    s.add_argument("--ratio", type=float, default=1.0)
    s.add_argument("--stretch", choices=["tempo", "rate"])
    s.add_argument("--sample-rate", type=int, default=48000)
    s.add_argument("--track-name")
    s.add_argument("--curve", action="store_true")
    s = sp.add_parser("merged-check")
    s.add_argument("--file", required=True)
    s.add_argument("--ref-stream", type=int, default=0)
    s.add_argument("--dub-stream", type=int, default=1)
    s.add_argument("--curve", action="store_true")
    s = sp.add_parser("synth")
    s.add_argument("--out", required=True)
    s.add_argument("--duration", type=float, default=420.0)
    s.add_argument("--seed", type=int, default=1)
    harness.add_args(sp.add_parser("harness"))
    s = sp.add_parser("serve")
    s.add_argument("--jobs", required=True)
    s.add_argument("--poll", type=float, default=5.0)
    sp.add_parser("thresholds")
    sp.add_parser("version")
    a = p.parse_args(argv)
    if a.cmd == "serve":
        serve.serve(a.jobs, a.poll)
        return 0
    T = thresholds.load(a.thresholds)
    try:
        if a.cmd == "subs-align":
            res = subs.subs_align(a.video, a.sub, a.out, T, a.ref, a.lang, a.audio_lang)
        elif a.cmd == "subs-check":
            res = subs.subs_align(a.video, a.sub, a.out, T, a.ref, a.lang, a.audio_lang, check_only=True)
        elif a.cmd == "dub-check":
            res = dub.dub_check(a.kept, a.dub, T, a.ref_lang, a.dub_lang, a.workdir)
        elif a.cmd == "dub-merge":
            res = dub.dub_merge(a.kept, a.dub, a.out, T, a.ref_lang, a.dub_lang, a.offset, a.ratio, a.stretch,
                                a.sample_rate, a.track_name)
        elif a.cmd == "merged-check":
            res = dub.merged_check(a.file, T, a.ref_stream, a.dub_stream)
        elif a.cmd == "synth":
            res = {"ok": True, **synth.make_set(a.out, a.duration, a.seed)}
        elif a.cmd == "harness":
            res = harness.run(a, T)
        elif a.cmd == "thresholds":
            res = T
        else:
            res = {"version": VERSION}
    except (media.MediaError, OSError) as e:
        print(json.dumps({"ok": False, "error": str(e), "command": a.cmd}))
        return 2
    if not getattr(a, "curve", True):
        _drop_curves(res)
    print(json.dumps(res, default=float))
    return 0


def _drop_curves(x) -> None:
    """The per-window curve is long; keep only its usable offsets unless --curve."""
    if isinstance(x, dict):
        x.pop("offsets", None)
        c = x.get("curve")
        if isinstance(c, dict) and "windows" in c:
            x["curve"] = {"duration": c.get("duration"), "centre": c.get("centre"),
                          "usable": [[w["t"], w["offset"]] for w in c["windows"] if w["usable"]]}
        for v in x.values():
            _drop_curves(v)


if __name__ == "__main__":
    sys.exit(main())
