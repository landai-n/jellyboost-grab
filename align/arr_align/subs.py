"""Subtitles: line a candidate up (alass against an existing subtitle, else ffsubsync against
the audio), then check the result with measures that do not depend on the tool that lined
it up: pairing with the existing subtitle, speech overlap calibrated on the file's own
subtitle, coverage of every quarter, and the same checks on each piece alass split it into.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile

import numpy as np

from . import media

_TS = re.compile(r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d+):(\d{2}):(\d{2})[,.](\d{1,3})")


# ------------------------------------------------------------------ SRT
def _read_text(path: str) -> str:
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def parse_srt(path: str) -> list[dict]:
    lines = []
    blocks = re.split(r"\r?\n\s*\r?\n", _read_text(path).strip())
    for b in blocks:
        rows = b.strip().splitlines()
        for i, row in enumerate(rows[:3]):
            m = _TS.search(row)
            if m:
                g = [int(x) for x in m.groups()]
                ms1, ms2 = int(m.group(4).ljust(3, "0")), int(m.group(8).ljust(3, "0"))
                s = g[0] * 3600 + g[1] * 60 + g[2] + ms1 / 1000
                e = g[4] * 3600 + g[5] * 60 + g[6] + ms2 / 1000
                text = "\n".join(rows[i + 1:]).strip()
                if e > s:
                    lines.append({"start": s, "end": e, "text": text})
                break
    lines.sort(key=lambda x: x["start"])
    return lines


def _fmt(t: float) -> str:
    t = max(0.0, t)
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def write_srt(lines: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for i, x in enumerate(lines, 1):
            f.write(f"{i}\n{_fmt(x['start'])} --> {_fmt(x['end'])}\n{x.get('text') or '...'}\n\n")


def load_sub(path: str, work: str) -> tuple[list[dict], str]:
    """Lines of any text subtitle, and an SRT path holding them."""
    if path.lower().endswith(".srt"):
        lines = parse_srt(path)
        if lines:
            return lines, path
    out = os.path.join(work, os.path.basename(path) + ".srt")
    media.to_srt(path, out)
    return parse_srt(out), out


def own_subtitle(video: str, work: str, exclude_lang: str | None) -> tuple[list[dict], str] | None:
    """The file's own text subtitle (embedded) in another language than the candidate's."""
    info = media.probe(video)
    for s in media.streams(info, "subtitle"):
        if s["codec"] in media.TEXT_SUBS and (not exclude_lang or s["lang"] != media.lang3(exclude_lang)):
            out = os.path.join(work, f"own-{s['n']}.srt")
            media.extract_sub(video, s["n"], out)
            lines = parse_srt(out)
            if lines:
                return lines, out
    return None


# ------------------------------------------------------------------ speech
def speech_frames(video: str, T: dict, stream: int = 0) -> np.ndarray:
    """A boolean per vad_frame_s frame: speech-like (most energy in 300-3400 Hz, above the quiet floor).
    Deliberately simple and independent of the VAD ffsubsync uses."""
    rate = T["vad_rate"]
    x = media.decode(video, stream, rate)
    f = int(T["vad_frame_s"] * rate)
    n = len(x) // f
    if n == 0:
        return np.zeros(0, dtype=bool)
    fr = x[: n * f].reshape(n, f) * np.hanning(f)
    spec = np.abs(np.fft.rfft(fr, axis=1)) ** 2
    freqs = np.fft.rfftfreq(f, 1 / rate)
    band = spec[:, (freqs >= 300) & (freqs <= 3400)].sum(axis=1)
    total = spec[:, freqs >= 60].sum(axis=1) + 1e-20
    db = 10 * np.log10(band + 1e-20)
    floor = np.percentile(db, 10)
    return (band / total >= T["vad_band_ratio"]) & (db >= floor + T["vad_floor_db"])


def speech_overlap(lines: list[dict], speech: np.ndarray, T: dict, shift: float = 0.0) -> float:
    if not lines or speech.size == 0:
        return 0.0
    fs = T["vad_frame_s"]
    on = tot = 0
    for x in lines:
        a = int((x["start"] + shift) / fs)
        b = int((x["end"] + shift) / fs)
        a, b = max(0, a), min(len(speech), b)
        tot += max(0, int((x["end"] - x["start"]) / fs))
        if b > a:
            on += int(speech[a:b].sum())
    return on / tot if tot else 0.0


def onsets(speech: np.ndarray, T: dict) -> np.ndarray:
    """Times where speech starts after at least onset_gap_s of non-speech."""
    fs = T["vad_frame_s"]
    gap = max(1, int(T["onset_gap_s"] / fs))
    if speech.size == 0:
        return np.zeros(0)
    run, out = gap, []
    for i, v in enumerate(speech):
        if v:
            if run >= gap:
                out.append(i * fs)
            run = 0
        else:
            run += 1
    return np.array(out)


def onset_share(lines: list[dict], on: np.ndarray, T: dict, shift: float = 0.0) -> float:
    """Share of lines that start on a speech onset."""
    if not lines or not len(on):
        return 0.0
    s = np.array([x["start"] + shift for x in lines])
    j = np.searchsorted(on, s)
    d = np.minimum(np.abs(on[np.clip(j, 0, len(on) - 1)] - s), np.abs(on[np.clip(j - 1, 0, len(on) - 1)] - s))
    return float((d <= T["onset_window_s"]).mean())


# ------------------------------------------------------------------ checks
def pair(lines: list[dict], ref: list[dict], window: float) -> list[tuple[int, int, float]]:
    """One-to-one pairs of lines whose starts are within `window`, nearest first."""
    rs = np.array([r["start"] for r in ref])
    cands = []
    for i, x in enumerate(lines):
        if not len(rs):
            break
        j = int(np.searchsorted(rs, x["start"]))
        for k in (j - 1, j, j + 1):
            if 0 <= k < len(rs) and abs(rs[k] - x["start"]) <= window:
                cands.append((abs(rs[k] - x["start"]), i, k))
    cands.sort()
    used_i, used_j, out = set(), set(), []
    for d, i, k in cands:
        if i not in used_i and k not in used_j:
            used_i.add(i)
            used_j.add(k)
            out.append((i, k, lines[i]["start"] - ref[k]["start"]))
    return out


def pairing(lines: list[dict], ref: list[dict], T: dict) -> dict:
    p = pair(lines, ref, T["pair_window_s"])
    n = min(len(lines), len(ref))
    frac = len(p) / n if n else 0.0
    med = float(np.median([abs(x[2]) for x in p])) if p else None
    ok = frac >= T["pair_fraction"] and med is not None and med < T["pair_median_s"]
    return {"ok": ok, "fraction": round(frac, 3), "medianGap": None if med is None else round(med, 3), "pairs": len(p)}


def coverage(lines: list[dict], duration: float, T: dict) -> dict:
    q = [0, 0, 0, 0]
    for x in lines:
        if 0 <= x["start"] < duration:
            q[min(3, int(4 * x["start"] / duration))] += 1
    first, last = (lines[0]["start"], lines[-1]["end"]) if lines else (None, None)
    inside = bool(lines) and first >= -T["edge_tolerance_s"] and last <= duration + T["edge_tolerance_s"]
    ok = inside and all(x >= T["quarter_min_lines"] for x in q)
    return {"ok": ok, "quarters": q, "first": first, "last": last, "duration": round(duration, 3)}


def speech_check(lines: list[dict], speech: np.ndarray | None, own: list[dict] | None, T: dict) -> dict:
    if speech is None:
        return {"ok": False, "reason": "no audio to check against"}
    got = speech_overlap(lines, speech, T)
    controls = [speech_overlap(lines, speech, T, s) for s in T["control_shifts_s"]]
    base = float(np.median(controls))
    out = {"overlap": round(got, 3), "shifted": round(base, 3)}
    if own:
        ref = speech_overlap(own, speech, T)
        need = ref - T["speech_margin"]
        out.update(own=round(ref, 3), need=round(need, 3))
    else:
        need = T["speech_min"]
        out["need"] = need
    # line starts on speech onsets: sharper than the overlap, which an aligner maximises
    on = onsets(speech, T)
    st = onset_share(lines, on, T)
    st_base = float(np.median([onset_share(lines, on, T, s) for s in T["control_shifts_s"]]))
    out.update(onsets=round(st, 3), onsetsShifted=round(st_base, 3))
    st_ok = st - st_base >= T["onset_contrast"]
    if own:
        out["onsetsOwn"] = round(onset_share(own, on, T), 3)
        st_ok = st_ok and st >= out["onsetsOwn"] - T["onset_margin"]
    out["ok"] = got >= need and got - base >= T["speech_contrast"] and st_ok
    return out


def pieces(original: list[dict], aligned: list[dict], T: dict) -> list[list[int]]:
    """Runs of lines that the aligner moved by the same amount (after the overall speed change)."""
    if len(original) != len(aligned) or len(aligned) < 2:
        return [list(range(len(aligned)))]
    o = np.array([x["start"] for x in original])
    a = np.array([x["start"] for x in aligned])
    i, j = np.triu_indices(len(o), 1) if len(o) <= 1500 else (np.arange(len(o) - 1), np.arange(1, len(o)))
    dt = o[j] - o[i]
    keep = dt > 1e-6
    q = float(np.median((a[j] - a[i])[keep] / dt[keep])) if keep.any() else 1.0
    resid = a - q * o
    out, cur = [], [0]
    for k in range(1, len(a)):
        if abs(resid[k] - resid[k - 1]) > T["piece_jump_s"]:
            out.append(cur)
            cur = []
        cur.append(k)
    out.append(cur)
    return out


def check(lines: list[dict], duration: float, T: dict, ref: list[dict] | None, own: list[dict] | None,
          speech: np.ndarray | None, original: list[dict] | None = None) -> dict:
    """Every check; ok only if all hold."""
    res: dict = {"lines": len(lines)}
    if not lines:
        return {**res, "ok": False, "reason": "the subtitle has no lines"}
    res["coverage"] = coverage(lines, duration, T)
    if ref:
        res["pairing"] = pairing(lines, ref, T)
    res["speech"] = speech_check(lines, speech, own, T)
    ps = pieces(original or lines, lines, T)
    res["pieces"] = {"count": len(ps), "sizes": [len(p) for p in ps]}
    if len(ps) > 1:
        res["pieces"]["checks"] = []
        for p in ps:
            sub = [lines[k] for k in p]
            pc: dict = {"lines": len(sub), "ok": len(sub) >= T["min_piece_lines"]}
            if ref and pc["ok"]:
                lo, hi = sub[0]["start"] - T["pair_window_s"], sub[-1]["end"] + T["pair_window_s"]
                rsub = [r for r in ref if lo <= r["start"] <= hi]
                pc["pairing"] = pairing(sub, rsub, T)
                pc["ok"] = pc["ok"] and pc["pairing"]["ok"]
            if pc["ok"]:
                pc["speech"] = speech_check(sub, speech, None if own is None else
                                            [r for r in own if sub[0]["start"] - 1 <= r["start"] <= sub[-1]["end"] + 1] or own, T)
                pc["ok"] = pc["speech"]["ok"]
            res["pieces"]["checks"].append(pc)
    reasons = []
    if not res["coverage"]["ok"]:
        reasons.append(f"does not cover the whole film (lines per quarter {res['coverage']['quarters']})")
    if ref and not res["pairing"]["ok"]:
        reasons.append(f"pairs with {res['pairing']['fraction']:.0%} of the existing subtitle's lines, "
                       f"median gap {res['pairing']['medianGap']} s")
    if not res["speech"]["ok"]:
        sp = res["speech"]
        reasons.append(f"speech overlap {sp.get('overlap')} (need {sp.get('need')}, shifted {sp.get('shifted')}), "
                       f"lines starting on speech {sp.get('onsets')} (shifted {sp.get('onsetsShifted')}"
                       + (f", own subtitle {sp['onsetsOwn']})" if "onsetsOwn" in sp else ")"))
    if len(ps) > T["max_pieces"]:
        reasons.append(f"split into {len(ps)} pieces (max {T['max_pieces']})")
    elif len(ps) > 1 and not all(p["ok"] for p in res["pieces"]["checks"]):
        reasons.append("a piece fails the checks on its own")
    res["ok"] = not reasons
    if reasons:
        res["reason"] = "; ".join(reasons)
    return res


# ------------------------------------------------------------------ aligners
def run_alass(ref_srt: str, sub_srt: str, out: str) -> None:
    media.run(["alass-cli", ref_srt, sub_srt, out], timeout=1800)


def run_ffsubsync(video: str, sub_srt: str, out: str, T: dict, stream: int | None) -> None:
    cmd = ["ffs", video, "-i", sub_srt, "-o", out, "--vad", T["ffsubsync_vad"]]
    if stream is not None:
        cmd += ["--reference-stream", f"a:{stream}"]
    media.run(cmd, timeout=3600)


def subs_align(video: str, sub: str, out: str, T: dict, ref: str | None = None, lang: str | None = None,
               audio_lang: str | None = None, check_only: bool = False, no_ref: bool = False,
               keep_unchecked: bool = False) -> dict:
    """Line `sub` up and check it; `out` is written only when every check holds."""
    work = tempfile.mkdtemp(prefix="arr-align-subs-")
    try:
        info = media.probe(video)
        dur = media.duration(info)
        cand, cand_srt = load_sub(sub, work)
        own = None
        ref_lines = None
        if ref:
            ref_lines, ref_srt = load_sub(ref, work)
        elif not no_ref:
            found = own_subtitle(video, work, lang)
            if found:
                ref_lines, ref_srt = found
        own = ref_lines  # the file's own subtitle: the speech calibration
        stream = media.find_audio(info, audio_lang) if audio_lang else None
        speech = speech_frames(video, T, stream or 0) if media.streams(info, "audio") else None
        res = {"command": "subs-check" if check_only else "subs-align", "video": video, "sub": sub,
               "reference": ref or ("embedded" if ref_lines else None), "duration": round(dur, 3)}
        if check_only:
            aligned, method = cand, None
        else:
            tmp = os.path.join(work, "aligned.srt")
            if ref_lines:
                run_alass(ref_srt, cand_srt, tmp)
                method = "alass"
            else:
                run_ffsubsync(video, cand_srt, tmp, T, stream)
                method = "ffsubsync"
            aligned = parse_srt(tmp)
        res["method"] = method
        if aligned and len(aligned) == len(cand):
            shifts = [a["start"] - c["start"] for a, c in zip(aligned, cand)]
            res["shift"] = round(float(np.median(shifts)), 3)
        c = check(aligned, dur, T, ref_lines, own, speech, original=cand)
        res.update(checks=c, ok=c["ok"])
        if not c["ok"]:
            res["reason"] = c["reason"]
            if out and keep_unchecked and aligned:  # the harness: the error of a rejected result too
                write_srt(aligned, out)
                res["out"] = out
        elif out:
            write_srt(aligned, out)
            res["out"] = out
        return res
    finally:
        shutil.rmtree(work, ignore_errors=True)
