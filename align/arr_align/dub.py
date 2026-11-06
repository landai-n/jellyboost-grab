"""Dubs: does a dub track line up with the kept file, and does the merged file really line up?

The dub and the original share music and effects, so their audio is compared directly:
both decoded to mono at 8 kHz, then a GCC-PHAT cross-correlation (blind to volume and
EQ) in a 10 s window every 30 s across the whole film gives the offset over time
("dub time - kept time"). Only windows with a clear peak count. The shape of that curve
decides: flat -> merge; a slope that matches a known speed ratio -> stretch, measure
again, merge only if now flat; steps (cut scenes) or too few windows -> reject.
"""
from __future__ import annotations

import os
import tempfile

import numpy as np

from . import media


# ------------------------------------------------------------------ correlation
def _rms_db(x: np.ndarray) -> float:
    if x.size == 0:
        return -200.0
    return 10 * np.log10(float(np.mean(x.astype(np.float64) ** 2)) + 1e-20)


def gcc_phat(ref: np.ndarray, region: np.ndarray, max_k: int, exclusion: int) -> tuple[float, float]:
    """Lag k (samples, 0..max_k) where region[k:k+len(ref)] best matches ref, and the peak's
    clarity (highest / second-highest outside +-exclusion)."""
    n = 1 << int(np.ceil(np.log2(len(ref) + len(region))))
    R = np.fft.rfft(ref, n)
    D = np.fft.rfft(region, n)
    G = D * np.conj(R)
    mag = np.abs(G)
    G = G / np.maximum(mag, 1e-12 * (mag.max() + 1e-30))
    # ignore DC / very low frequencies (rumble, offsets) and the band edge
    freqs = np.fft.rfftfreq(n)
    G[(freqs < 0.01) | (freqs > 0.49)] = 0
    cc = np.fft.irfft(G, n)[: max_k + 1]
    k = int(np.argmax(cc))
    peak = cc[k]
    lo, hi = max(0, k - exclusion), min(len(cc), k + exclusion + 1)
    rest = np.concatenate([cc[:lo], cc[hi:]])
    second = float(rest.max()) if rest.size else 0.0
    frac = 0.0
    if 0 < k < len(cc) - 1:  # parabolic interpolation
        a, b, c = cc[k - 1], cc[k], cc[k + 1]
        d = a - 2 * b + c
        frac = 0.5 * (a - c) / d if d else 0.0
    clarity = float(peak / second) if second > 0 else float("inf")
    return k + frac, clarity


def _window(ref: np.ndarray, dub: np.ndarray, t0: float, centre: float, search: float, win: float, T: dict):
    """One window: (offset seconds, clarity) or None when either side is too quiet / outside."""
    rate = T["rate"]
    a, w = int(t0 * rate), int(win * rate)
    r = ref[a:a + w]
    if len(r) < w or _rms_db(r) < T["min_rms_db"]:
        return None
    start = int((t0 + centre - search) * rate)
    end = start + w + int(2 * search * rate)
    lo = max(0, start)
    region = dub[lo:max(lo, min(len(dub), end))]
    if len(region) < w // 2:
        return None
    if start < 0:  # pad before the dub's start so lags keep their meaning
        region = np.concatenate([np.zeros(-start, dtype=region.dtype), region])
    if _rms_db(region) < T["min_rms_db"]:
        return None
    k, clarity = gcc_phat(r, region, int(2 * search * rate), max(1, int(T["peak_exclusion_s"] * rate)))
    return (start + k) / rate - t0, clarity


def global_offsets(ref: np.ndarray, dub: np.ndarray, T: dict) -> list[float]:
    """Coarse constant offsets from a few long windows searched widely: one per cluster of
    agreeing windows, most supported first (a different cut has several)."""
    dur = len(ref) / T["rate"]
    win, search = min(30.0, dur / 4), T["max_offset_s"]
    got = []
    for t0 in np.linspace(win, max(win, dur - 2 * win), 9):
        r = _window(ref, dub, float(t0), 0.0, search, win, T)
        if r and r[1] >= T["peak_ratio"]:
            got.append(r[0])
    clusters: list[list[float]] = []
    for g in sorted(got):
        if clusters and g - clusters[-1][-1] <= 1.0:
            clusters[-1].append(g)
        else:
            clusters.append([g])
    clusters.sort(key=len, reverse=True)
    return [float(np.median(c)) for c in clusters]


def curve(ref: np.ndarray, dub: np.ndarray, T: dict, centre: float | None = None, search: float | None = None) -> dict:
    """The offset over time: every window, with its offset and clarity; `usable` ones have a clear peak.
    Each window is searched around every coarse offset found, and keeps its clearest peak."""
    rate = T["rate"]
    dur = len(ref) / rate
    centres = [centre] if centre is not None else global_offsets(ref, dub, T)
    out = {"duration": dur, "centre": centres[0] if centres else None, "centres": centres, "windows": []}
    if not centres:
        return out
    search = T["local_search_s"] if search is None else search
    t0 = T["step_s"] / 2
    while t0 + T["window_s"] <= dur:
        best = None
        for c in centres[:3]:
            r = _window(ref, dub, t0, c, search, T["window_s"], T)
            if r is not None and (best is None or r[1] > best[1]):
                best = r
        out["windows"].append({"t": round(t0 + T["window_s"] / 2, 3),
                               "offset": None if best is None else round(best[0], 4),
                               "clarity": None if best is None else round(min(best[1], 99.0), 2),
                               "usable": bool(best and best[1] >= T["peak_ratio"])})
        t0 += T["step_s"]
    return out


# ------------------------------------------------------------------ shape of the curve
def _quarters_ok(ts: list[float], dur: float, need: int) -> bool:
    q = [0, 0, 0, 0]
    for t in ts:
        q[min(3, max(0, int(4 * t / dur)))] += 1 if dur > 0 else 0
    return all(x >= need for x in q)


def _theil_sen(t: np.ndarray, o: np.ndarray) -> tuple[float, float]:
    i, j = np.triu_indices(len(t), 1)
    dt = t[j] - t[i]
    keep = dt > 1e-9
    b = float(np.median((o[j] - o[i])[keep] / dt[keep])) if keep.any() else 0.0
    a = float(np.median(o - b * t))
    return a, b


def known_ratios(T: dict) -> list[float]:
    out = []
    for r in T["known_ratios"]:
        out += [r, 1 / r]
    return out


def classify(c: dict, T: dict) -> dict:
    """flat | slope | steps | drift | noisy | too-few, with the numbers behind it."""
    wins = c["windows"]
    pts = [(w["t"], w["offset"]) for w in wins if w["usable"]]
    total = len(wins)
    res = {"windows": total, "usable": len(pts)}
    if len(pts) < T["min_windows"] or (total and len(pts) / total < T["min_usable_fraction"]):
        return {**res, "shape": "too-few"}
    t = np.array([p[0] for p in pts])
    o = np.array([p[1] for p in pts])
    tol = T["flat_tolerance_s"]
    med = float(np.median(o))
    inl = np.abs(o - med) <= tol
    if inl.mean() >= T["flat_fraction"] and _quarters_ok(list(t[inl]), c["duration"], T["quarter_min_windows"]):
        return {**res, "shape": "flat", "offset": round(float(o[inl].mean()), 4), "inliers": round(float(inl.mean()), 3)}
    a, b = _theil_sen(t, o)
    inl2 = np.abs(o - (a + b * t)) <= tol
    if inl2.mean() >= T["flat_fraction"] and abs(b) > T["ratio_tolerance"] / 4:
        q = 1 + b
        match = min(known_ratios(T), key=lambda r: abs(r - q))
        out = {**res, "slope": round(b, 6), "ratio": round(q, 6), "offset": round(a, 4), "inliers": round(float(inl2.mean()), 3)}
        if abs(match - q) <= T["ratio_tolerance"]:
            return {**out, "shape": "slope", "knownRatio": round(match, 6)}
        return {**out, "shape": "drift"}
    # steps: runs of consecutive windows on the same offset
    runs, cur = [], [0]
    for i in range(1, len(o)):
        if abs(o[i] - np.median(o[cur])) <= tol:
            cur.append(i)
        else:
            runs.append(cur)
            cur = [i]
    runs.append(cur)
    long = [r for r in runs if len(r) >= T["step_min_windows"]]
    if len(long) >= 2 and sum(len(r) for r in long) / len(o) >= T["flat_fraction"]:
        return {**res, "shape": "steps", "steps": [{"from": float(t[r[0]]), "to": float(t[r[-1]]),
                                                     "offset": round(float(np.median(o[r])), 4)} for r in long]}
    return {**res, "shape": "noisy"}


def resample(x: np.ndarray, q: float) -> np.ndarray:
    """y(tau) = x(q * tau): undoes a speed change of ratio q (dub time / kept time), pitch included."""
    n = int(len(x) / q)
    return np.interp(np.arange(n) * q, np.arange(len(x)), x).astype(np.float32)


# ------------------------------------------------------------------ dub-check
STRETCH = {
    "tempo": lambda q: f"atempo={q:.8f}",                       # pitch unchanged
    "rate": lambda q, sr=48000: f"asetrate={sr * q:.4f},aresample={sr}",  # pitch follows (undoes a PAL speed-up)
}


def stretch_filter(mode: str, q: float, sample_rate: int) -> str:
    return STRETCH["tempo"](q) if mode == "tempo" else STRETCH["rate"](q, sample_rate)


def _pick(info: dict, lang: str | None, what: str) -> int:
    n = media.find_audio(info, lang)
    if n is None:
        raise media.MediaError(f"no {lang or 'audio'} track in the {what} file")
    return n


def dub_check(kept: str, dub: str, T: dict, ref_lang: str | None, dub_lang: str | None, workdir: str | None = None) -> dict:
    """Does the dub-language track of `dub` line up with `kept`? Returns the verdict JSON."""
    ki, di = media.probe(kept), media.probe(dub)
    kn = _pick(ki, ref_lang, "kept")
    dn = _pick(di, dub_lang, "dub")
    # measure against the dub file's own track in the kept file's language when it has one
    # (same language: the strongest match); its dub track shares that timeline
    same = media.find_audio(di, ref_lang) if ref_lang else None
    mn = same if same is not None and same != dn else dn
    rate = T["rate"]
    ref = media.decode(kept, kn, rate)
    other = media.decode(dub, mn, rate)
    out = {"command": "dub-check", "kept": kept, "dub": dub, "keptStream": kn, "dubStream": dn, "measuredWith": mn,
           "sameLanguage": mn != dn}
    c = curve(ref, other, T)
    shape = classify(c, T)
    out["curve"] = c
    out["shape"] = shape
    if shape["shape"] == "flat":
        return {**out, "ok": True, "decision": "merge", "offset": shape["offset"], "ratio": 1.0, "stretch": None}
    # a slope, or a speed change too big for 10 s windows to see: try the known ratios
    tries = [shape["knownRatio"]] if shape["shape"] == "slope" else []
    if shape["shape"] in ("too-few", "noisy", "drift", "slope"):
        tries += [q for q in known_ratios(T) if q not in tries]
    found = None
    for q in tries:
        cq = curve(ref, resample(other, q), T)
        sq = classify(cq, T)
        if sq["shape"] == "flat":
            found = (q, sq)
            break
    if found is None:
        return {**out, "ok": False, "decision": "reject", "reason": _why(shape)}
    q, sq = found
    out["speed"] = {"ratio": round(q, 6), "offsetResampled": sq["offset"]}
    # stretch the real dub track and measure again: it must now be flat
    sr = int(next((s.get("sample_rate") for s in di["streams"] if s.get("codec_type") == "audio"), 48000) or 48000)
    tmp = workdir or tempfile.mkdtemp(prefix="arr-align-")
    for mode in ("tempo", "rate"):
        path = os.path.join(tmp, f"stretch-{mode}.mka")
        try:
            encode_stretched(dub, mn, path, stretch_filter(mode, q, sr), T)
            st = media.decode(path, 0, rate)
        finally:
            if os.path.exists(path):
                os.remove(path)
        c2 = curve(ref, st, T)
        s2 = classify(c2, T)
        out.setdefault("stretched", {})[mode] = s2
        if s2["shape"] == "flat":
            return {**out, "ok": True, "decision": "stretch-merge", "offset": s2["offset"], "ratio": round(q, 6),
                    "stretch": mode, "sampleRate": sr}
    return {**out, "ok": False, "decision": "reject",
            "reason": f"a {q:.5f} speed change, but the stretched dub is still not flat"}


def _why(shape: dict) -> str:
    return {
        "too-few": f"too few usable windows ({shape['usable']} of {shape['windows']}): cannot tell",
        "steps": "the offset jumps: scenes were cut or added (a different cut)",
        "drift": f"the offset drifts at an unknown speed ratio ({shape.get('ratio')})",
        "noisy": "the offset is not consistent over the film",
        "slope": "a known speed change, but no stretch makes it flat",
    }.get(shape["shape"], shape["shape"])


def encode_stretched(src: str, n: int, out: str, af: str, T: dict) -> None:
    info = media.probe(src)
    ch = next((s.get("channels") for s in media.streams(info, "audio") if s["n"] == n), 2) or 2
    media.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src, "-map", f"0:a:{n}", "-vn", "-sn", "-dn",
               "-af", af, "-ac", str(min(int(ch), 6)), "-c:a", T["dub_codec"], "-b:a", T["dub_bitrate"], out])


# ------------------------------------------------------------------ dub-merge and the merged-file check
def merged_check(path: str, T: dict, ref_n: int, dub_n: int) -> dict:
    """Inside the merged file: original vs dub must be 0 +- 40 ms in every usable window, with
    enough usable windows across the film, and the dub must be as long as the video."""
    info = media.probe(path)
    rate = T["rate"]
    ref = media.decode(path, ref_n, rate)
    dub = media.decode(path, dub_n, rate)
    c = curve(ref, dub, T, centre=0.0, search=2.0)
    shape = classify(c, T)
    usable = [w for w in c["windows"] if w["usable"]]
    bad = [w for w in usable if abs(w["offset"]) > T["merged_tolerance_s"]]
    vdur = media.duration(info)
    ddur = len(dub) / rate
    out = {"command": "merged-check", "file": path, "shape": shape, "curve": c, "videoDuration": round(vdur, 3),
           "dubEnd": round(ddur, 3), "worst": round(max((abs(w["offset"]) for w in usable), default=0.0), 4),
           "median": round(float(np.median([w["offset"] for w in usable])), 4) if usable else None}
    if shape["shape"] == "too-few":
        return {**out, "ok": False, "reason": f"too few usable windows in the merged file ({shape['usable']} of {shape['windows']})"}
    out["offsets"] = [round(w["offset"] * 1000, 1) for w in usable]  # ms, for the measurements
    # a few isolated windows a little off (a noisy window, a scene with music only) when the rest is tight
    isolated = (bool(bad) and all(abs(w["offset"]) <= T["merged_outlier_s"] for w in bad)
                and len(bad) <= T["merged_outlier_share"] * len(usable)
                and out["median"] is not None and abs(out["median"]) <= T["merged_median_s"])
    if bad and not isolated:
        return {**out, "ok": False, "reason": f"{len(bad)} window(s) off by more than {T['merged_tolerance_s'] * 1000:.0f} ms "
                                              f"(worst {out['worst'] * 1000:.0f} ms at {bad[0]['t']:.0f} s)"}
    if bad:
        out["outliers"] = len(bad)
    if vdur and ddur < vdur - T["length_tolerance_s"]:
        return {**out, "ok": False, "reason": f"the dub ends at {ddur:.1f} s, the video at {vdur:.1f} s"}
    if not _quarters_ok([w["t"] for w in usable], c["duration"], T["quarter_min_windows"]):
        return {**out, "ok": False, "reason": "a quarter of the film has no usable window"}
    return {**out, "ok": True}


def dub_merge(kept: str, dub: str, out_path: str, T: dict, ref_lang: str | None, dub_lang: str | None,
              offset: float, ratio: float = 1.0, stretch: str | None = None, sample_rate: int = 48000,
              track_name: str | None = None) -> dict:
    """mkvmerge the dub track into a copy of `kept` with that offset (stretched first when the
    check said so), then check the merged file itself. A failed check removes the output."""
    ki, di = media.probe(kept), media.probe(dub)
    kn = _pick(ki, ref_lang, "kept")
    dn = _pick(di, dub_lang, "dub")
    work = os.path.dirname(os.path.abspath(out_path))
    track = os.path.join(work, ".arr-align-dub.mka")
    lang = media.lang3(dub_lang) if dub_lang else media.streams(di, "audio")[dn]["lang"]
    try:
        if stretch:
            encode_stretched(dub, dn, track, stretch_filter(stretch, ratio, sample_rate), T)
        else:
            media.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", dub, "-map", f"0:a:{dn}", "-c", "copy", track])
        n_audio = len(media.streams(ki, "audio"))
        media.run(["mkvmerge", "-q", "-o", out_path, kept,
                   "--language", f"0:{lang}", "--track-name", f"0:{track_name or lang + ' (arr-releases)'}",
                   "--default-track-flag", "0:no", "--sync", f"0:{int(round(-offset * 1000))}", track], timeout=7200)
    finally:
        if os.path.exists(track):
            os.remove(track)
    check = merged_check(out_path, T, kn, n_audio)
    res = {"command": "dub-merge", "out": out_path, "offset": offset, "ratio": ratio, "stretch": stretch,
           "check": check, "ok": check["ok"]}
    if not check["ok"]:
        os.remove(out_path)
        res["reason"] = "merged file check: " + check["reason"]
    return res
