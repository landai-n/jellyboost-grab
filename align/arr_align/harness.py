"""Measurement harness: ground truth from files that already have both languages.

For each source file with an original and a dub audio track, and/or text subtitles in
two languages, it removes the one in the target language, damages a copy on purpose,
runs the same checks the walk runs and compares with the truth:

  dubs       delay (+2.5 s), advance (-1.2 s), MULTi delay (same-language reference),
             pal (25/23.976 speed-up)            -> fixable: must be accepted, within 40 ms
             cut (30 s scene removed), wrong (another source's dub)
                                                 -> not fixable: must be rejected
  subtitles  exact (the truth itself, checks only) -> must be accepted
             shift2s as-is (checks only), wrong episode (as-is and lined up)
                                                 -> must be rejected
             shift2s, pal, cut (an extra 30 s scene) lined up -> fixable: accepted within 250 ms
             each lined-up case with the existing subtitle (alass) and without (ffsubsync)

A false accept is an unfixable case accepted, or a fixable one accepted with an error
above the tolerance. It must stay at 0; the thresholds are tuned until it does.

  arr-align harness --work /work --report /work/report.json SOURCE.mkv [SOURCE.mkv ...]
  arr-align harness --work /work --synthetic 3        # self-test on generated media
"""
from __future__ import annotations

import json
import os
import random
import shutil
import time

import numpy as np

from . import dub, media, subs, synth

PAL = 25 / (24000 / 1001)


def add_args(s) -> None:
    s.add_argument("sources", nargs="*", help="files with an original and a dub track, and/or subtitles in both languages")
    s.add_argument("--sources-from", help="a text file with one source path per line")
    s.add_argument("--work", required=True, help="scratch directory (damaged copies are written here)")
    s.add_argument("--report", help="write the full JSON report here")
    s.add_argument("--synthetic", type=int, default=0, help="generate this many synthetic sources instead")
    s.add_argument("--duration", type=float, default=420.0, help="synthetic film length (s)")
    s.add_argument("--orig-lang", help="the original audio language (default: the first audio not in --dub-lang)")
    s.add_argument("--dub-lang", default="fre")
    s.add_argument("--ref-sub-lang", default="eng")
    s.add_argument("--merge", action="store_true", help="also merge accepted dubs and check the merged file "
                                                         "(writes a full copy of the film per case)")
    s.add_argument("--only", choices=["dubs", "subs"])
    s.add_argument("--sub-modes", default="check,align", help="subtitle cases to run: check, align or both")
    s.add_argument("--no-ffsubsync", action="store_true", help="skip the audio-only subtitle cases")
    s.add_argument("--limit", type=int, default=0)
    s.add_argument("--seed", type=int, default=1)


def _enc(src: str, n: int, out: str, af: str | None) -> None:
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src, "-map", f"0:a:{n}", "-vn", "-sn", "-dn"]
    if af:
        cmd += ["-af", af]
    media.run(cmd + ["-ac", "2", "-c:a", "ac3", "-b:a", "448k", out])


def _enc2(src: str, ns: list[int], out: str, af: str | None, langs: list[str]) -> None:
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src]
    for n in ns:
        cmd += ["-map", f"0:a:{n}"]
    if af:
        cmd += ["-af", af]
    for i, lang in enumerate(langs):
        cmd += [f"-metadata:s:a:{i}", f"language={lang}"]
    media.run(cmd + ["-ac", "2", "-c:a", "ac3", "-b:a", "448k", out])


def dub_cases(src: str, other: str | None, a, T: dict, work: str) -> list[dict]:
    info = media.probe(src)
    dn = media.find_audio(info, a.dub_lang)
    aud = media.streams(info, "audio")
    on = media.find_audio(info, a.orig_lang) if a.orig_lang else next((s["n"] for s in aud if s["n"] != dn), None)
    if dn is None or on is None or on == dn:
        return []
    olang = aud[on]["lang"]
    dur = media.duration(info) or float(info["format"]["duration"])
    cut_at = round(dur * 0.4, 1)
    sr = int(next((s.get("sample_rate") for s in info["streams"] if s.get("codec_type") == "audio"), 48000) or 48000)
    plan = [
        ("delay", True, 2.5, "adelay=2500:all=1", None),
        ("advance", True, -1.2, "atrim=start=1.2,asetpts=PTS-STARTPTS", None),
        ("multi-delay", True, 2.5, "adelay=2500:all=1", "multi"),
        ("pal", True, 0.0, f"asetrate={sr * PAL:.3f},aresample={sr}", None),
        ("cut", False, None, f"aselect='not(between(t,{cut_at},{cut_at + 30}))',asetpts=N/SR/TB", None),
    ]
    out = []
    for name, fixable, expect, af, kind in plan:
        path = os.path.join(work, f"dub-{name}.mka")
        if kind == "multi":
            _enc2(src, [on, dn], path, af, [olang, "fre"])
        else:
            _enc(src, dn, path, af)
            media.run(["mkvpropedit", path, "--edit", "track:a1", "--set", f"language={a.dub_lang}"])
        out.append(_run_dub(src, path, name, fixable, expect, olang, a, T, work))
        os.remove(path)
    if other:
        oi = media.probe(other)
        odn = media.find_audio(oi, a.dub_lang)
        if odn is not None:
            path = os.path.join(work, "dub-wrong.mka")
            _enc(other, odn, path, None)
            media.run(["mkvpropedit", path, "--edit", "track:a1", "--set", f"language={a.dub_lang}"])
            out.append(_run_dub(src, path, "wrong", False, None, olang, a, T, work))
            os.remove(path)
    return out


def _run_dub(src, path, name, fixable, expect, olang, a, T, work) -> dict:
    t0 = time.time()
    row = {"kind": "dub", "source": src, "damage": name, "fixable": fixable}
    try:
        v = dub.dub_check(src, path, T, olang, a.dub_lang, work)
    except media.MediaError as e:
        return {**row, "accepted": False, "error": str(e), "seconds": round(time.time() - t0, 1)}
    row.update(accepted=v["ok"], shape=v["shape"]["shape"], decision=v["decision"], reason=v.get("reason"),
               usable=f"{v['shape']['usable']}/{v['shape']['windows']}")
    if v["ok"]:
        row.update(offset=v["offset"], ratio=v["ratio"], stretch=v["stretch"])
        if expect is not None:
            row["error_ms"] = round(abs(v["offset"] - expect) * 1000, 1)
        if a.merge:
            outp = os.path.join(work, f"merged-{name}.mkv")
            m = dub.dub_merge(src, path, outp, T, olang, a.dub_lang, v["offset"], v["ratio"], v["stretch"],
                              v.get("sampleRate", 48000))
            row.update(merged=m["ok"], merged_worst_ms=round(m["check"]["worst"] * 1000, 1),
                       merged_reason=m.get("reason"), merged_median_ms=None if m["check"].get("median") is None
                       else round(m["check"]["median"] * 1000, 1), merged_offsets=m["check"].get("offsets"),
                       merged_outliers=m["check"].get("outliers", 0))
            row["accepted"] = m["ok"]
            if m["ok"]:
                # the dub's error: the offset found, and the merged file's median (isolated windows are allowed)
                row["error_ms"] = max(row.get("error_ms", 0), abs(row["merged_median_ms"] or 0))
                os.remove(outp)
    row["seconds"] = round(time.time() - t0, 1)
    return row


def _sub_streams(src: str, work: str) -> dict[str, str]:
    """Text subtitles of a source by language: embedded streams, then sidecars."""
    out: dict[str, str] = {}
    info = media.probe(src)
    for s in media.streams(info, "subtitle"):
        if s["codec"] in media.TEXT_SUBS and s["lang"] not in out:
            p = os.path.join(work, f"src-{s['lang']}.srt")
            media.extract_sub(src, s["n"], p)
            out[s["lang"]] = p
    base, d = os.path.splitext(os.path.basename(src))[0], os.path.dirname(src)
    for n in sorted(os.listdir(d or ".")):
        if n.startswith(base + ".") and n.lower().endswith(".srt"):
            lang = media.lang3(n[len(base) + 1:-4].split(".")[0])
            out.setdefault(lang, os.path.join(d, n))
    return out


def sub_cases(src: str, other: str | None, a, T: dict, work: str) -> list[dict]:
    have = _sub_streams(src, work)
    tl, rl = media.lang3(a.dub_lang), media.lang3(a.ref_sub_lang)
    if tl not in have or rl not in have:
        return []
    truth = subs.parse_srt(have[tl])
    if len(truth) < 20:
        return []
    ref = have[rl]
    dur = media.duration(media.probe(src))
    cut_at = dur * 0.4
    damaged = {
        "exact": [dict(x) for x in truth],
        "shift2s": [{**x, "start": x["start"] + 2, "end": x["end"] + 2} for x in truth],
        "pal": [{**x, "start": x["start"] / PAL, "end": x["end"] / PAL} for x in truth],
        "cut": [{**x, "start": x["start"] + (30 if x["start"] > cut_at else 0), "end": x["end"] + (30 if x["start"] > cut_at else 0)} for x in truth],
    }
    plan = [("exact", "check", True), ("shift2s", "check", False), ("shift2s", "align", True), ("pal", "align", True),
            ("cut", "align", True)]
    if other:
        os.makedirs(os.path.join(work, "other"), exist_ok=True)
        oth = _sub_streams(other, os.path.join(work, "other"))
        if tl in oth:
            damaged["wrong"] = subs.parse_srt(oth[tl])
            plan += [("wrong", "check", False), ("wrong", "align", False)]
    modes = set(a.sub_modes.split(","))
    plan = [p for p in plan if p[1] in modes]
    out = []
    for name, mode, fixable in plan:
        cand = os.path.join(work, f"cand-{name}.srt")
        subs.write_srt(damaged[name], cand)
        refs = [("alass", ref)] if mode == "align" else [("check", ref)]
        if mode == "align" and not a.no_ffsubsync and name != "cut":
            refs.append(("ffsubsync", None))
        for method, r in refs:
            t0 = time.time()
            row = {"kind": "sub", "source": src, "damage": name, "mode": method, "fixable": fixable}
            alig = os.path.join(work, f"aligned-{name}-{method}.srt")
            try:
                v = subs.subs_align(src, cand, alig, T, ref=r, lang=a.dub_lang, check_only=(mode == "check"),
                                    no_ref=(r is None), keep_unchecked=True)
            except media.MediaError as e:
                out.append({**row, "accepted": False, "error": str(e)})
                continue
            row.update(accepted=v["ok"], reason=v.get("reason"), seconds=round(time.time() - t0, 1))
            row["checks"] = _scores(v.get("checks") or {})  # the numbers behind the verdict, to tune the thresholds
            if name != "wrong" and (v["ok"] or mode == "align") and (mode != "align" or os.path.exists(alig)):
                # every result's error, accepted or not: the truth the thresholds are tuned against
                got = subs.parse_srt(alig) if mode == "align" else damaged[name]
                if len(got) == len(truth):
                    row["error_ms"] = round(float(np.median([abs(g["start"] - t["start"]) for g, t in zip(got, truth)])) * 1000, 1)
                else:
                    row["error_ms"] = None
            if os.path.exists(alig):
                os.remove(alig)
            out.append(row)
    return out


def _scores(c: dict) -> dict:
    """The subtitle check's numbers, without the per-piece detail."""
    out = {"lines": c.get("lines"), "coverage": (c.get("coverage") or {}).get("ok"),
           "pieces": (c.get("pieces") or {}).get("count"), "speech": c.get("speech")}
    if c.get("pairing"):
        out["pairing"] = {k: c["pairing"].get(k) for k in ("fraction", "medianGap", "ok")}
    return out


def _synthetic(a, work: str) -> list[str]:
    out = []
    for i in range(a.synthetic):
        d = os.path.join(work, f"synth-{i}")
        os.makedirs(d, exist_ok=True)
        f = synth.film(d, "s", a.duration, a.seed + 11 * i)
        synth.write_audio(f["orig"], os.path.join(d, "o.flac"))
        synth.write_audio(f["fre"], os.path.join(d, "f.flac"))
        synth.srt(f["sched"], os.path.join(d, "en.srt"), i, jitter=0.05)
        synth.srt(f["sched"], os.path.join(d, "fr.srt"), i + 1, jitter=0.08, merge_every=7)
        p = os.path.join(d, f"film-{i}.mkv")
        synth.mux(p, a.duration, [(os.path.join(d, "o.flac"), "eng"), (os.path.join(d, "f.flac"), "fre")],
                  subs=[(os.path.join(d, "en.srt"), "eng"), (os.path.join(d, "fr.srt"), "fre")])
        out.append(p)
    return out


def summarize(rows: list[dict], T: dict) -> dict:
    out: dict = {}
    for kind, tol in (("dub", T["merged_tolerance_s"] * 1000), ("sub", T["pair_median_s"] * 1000)):
        rs = [r for r in rows if r["kind"] == kind]
        if not rs:
            continue
        fix = [r for r in rs if r["fixable"]]
        bad = [r for r in rs if not r["fixable"] and r.get("accepted")]
        wrong_fix = [r for r in fix if r.get("accepted") and r.get("error_ms") is not None and r["error_ms"] > tol]
        ok = [r for r in fix if r.get("accepted") and r not in wrong_fix]
        errs = sorted(r["error_ms"] for r in ok if r.get("error_ms") is not None)
        out[kind] = {
            "cases": len(rs), "fixable": len(fix), "accepted": len(ok),
            "successRate": round(len(ok) / len(fix), 3) if fix else None,
            "falseAccepts": len(bad) + len(wrong_fix),
            "unfixableRejected": f"{sum(1 for r in rs if not r['fixable'] and not r.get('accepted'))}/{sum(1 for r in rs if not r['fixable'])}",
            "medianErrorMs": errs[len(errs) // 2] if errs else None,
            "p90ErrorMs": errs[int(len(errs) * 0.9)] if errs else None,
            "toleranceMs": tol,
            "byDamage": {},
        }
        for r in rs:
            k = r["damage"] + ("/" + r["mode"] if r.get("mode") else "")
            d = out[kind]["byDamage"].setdefault(k, {"n": 0, "accepted": 0})
            d["n"] += 1
            d["accepted"] += 1 if r.get("accepted") else 0
    out["falseAccepts"] = sum(v["falseAccepts"] for v in out.values() if isinstance(v, dict))
    return out


def run(a, T: dict) -> dict:
    os.makedirs(a.work, exist_ok=True)
    sources = list(a.sources)
    if a.sources_from:
        sources += [x.strip() for x in open(a.sources_from, encoding="utf-8") if x.strip() and not x.startswith("#")]
    if a.synthetic:
        sources += _synthetic(a, a.work)
    if a.limit:
        sources = sources[: a.limit]
    rows: list[dict] = []
    rnd = random.Random(a.seed)
    for i, src in enumerate(sources):
        other = None
        if len(sources) > 1:
            other = sources[(i + 1 + rnd.randrange(len(sources) - 1)) % len(sources)]
        work = os.path.join(a.work, f"case-{i}")
        os.makedirs(work, exist_ok=True)
        try:
            if a.only != "subs":
                rows += dub_cases(src, other, a, T, work)
            if a.only != "dubs":
                rows += sub_cases(src, other, a, T, work)
        except media.MediaError as e:
            rows.append({"kind": "source", "source": src, "error": str(e), "fixable": False})
        finally:
            shutil.rmtree(work, ignore_errors=True)
    report = {"command": "harness", "sources": len(sources), "thresholds": T, "summary": summarize(rows, T), "cases": rows}
    report["ok"] = report["summary"]["falseAccepts"] == 0
    if a.report:
        with open(a.report, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=1)
    return report
