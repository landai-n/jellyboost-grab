"""Synthetic films for the tests and the harness's self-test: no real media needed.

A "film" is a dialogue schedule plus a music-and-effects bed (noise bursts, tones,
quiet stretches) shared by every language, and a speech-like track per language
(syllable-rate bursts of band-limited noise during the dialogue lines). The original
mix is bed + original speech, the dub mix is the bed (slightly re-EQ'd) + dub speech,
as a real dub shares the M&E stem. Subtitles come from the same schedule with jitter.
This proves the pipeline end to end; it says little about real films.
"""
from __future__ import annotations

import os
import subprocess

import numpy as np

SR = 16000


def schedule(dur: float, seed: int) -> list[tuple[float, float]]:
    rng = np.random.default_rng(seed)
    out, t = [], rng.uniform(2, 6)
    while t < dur - 6:
        d = rng.uniform(1.0, 3.5)
        out.append((round(t, 3), round(t + d, 3)))
        t += d + rng.uniform(0.6, 6.0)
    return out


def _bandnoise(rng, n: int, lo: float, hi: float) -> np.ndarray:
    x = rng.standard_normal(n)
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(n, 1 / SR)
    X[(f < lo) | (f > hi)] = 0
    y = np.fft.irfft(X, n)
    return y / (np.std(y) + 1e-9)


def bed(dur: float, seed: int, quiet: bool = False) -> np.ndarray:
    """Music and effects: decaying noise bursts and tone chords, with quiet stretches."""
    rng = np.random.default_rng(seed + 1000)
    n = int(dur * SR)
    y = np.zeros(n, dtype=np.float64)
    t = 0.0
    events = 3 if quiet else 10**9
    while t < dur - 1 and events > 0:
        events -= 1
        if quiet:
            t = rng.uniform(0, dur - 5)
        a = int(t * SR)
        L = int(rng.uniform(0.3, 2.5) * SR)
        L = min(L, n - a)
        env = np.exp(-np.arange(L) / (rng.uniform(0.1, 0.8) * SR))
        if rng.random() < 0.6:
            lo = rng.uniform(80, 1500)
            seg = _bandnoise(rng, L, lo, lo * rng.uniform(1.5, 6)) * env
        else:
            seg = sum(np.sin(2 * np.pi * f0 * np.arange(L) / SR + rng.uniform(0, 6)) for f0 in rng.uniform(110, 880, 3)) * env / 3
        y[a:a + L] += seg * rng.uniform(0.05, 0.3)
        t += rng.uniform(0.2, 3.0)
        if not quiet and rng.random() < 0.04:  # a quiet stretch
            t += rng.uniform(5, 15)
    return y


def speech(dur: float, sched: list[tuple[float, float]], seed: int) -> np.ndarray:
    """Speech-like bursts during the dialogue lines: syllables of formant-shaped noise."""
    rng = np.random.default_rng(seed + 2000)
    n = int(dur * SR)
    y = np.zeros(n)
    for s, e in sched:
        t = s
        while t < e:
            d = rng.uniform(0.08, 0.25)
            a, L = int(t * SR), int(d * SR)
            if a + L >= n:
                break
            f1 = rng.uniform(300, 900)
            seg = _bandnoise(rng, L, f1, f1 + rng.uniform(600, 2200)) * np.hanning(L)
            y[a:a + L] += seg * rng.uniform(0.2, 0.4)
            t += d + rng.uniform(0.02, 0.12)
    return y


def eq(x: np.ndarray, seed: int) -> np.ndarray:
    """A different mix: gentle high-shelf and gain, as a dub's M&E rarely matches exactly."""
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / SR)
    X *= (1 + 0.5 * (f > 2500)) * 0.8
    return np.fft.irfft(X, len(x))


def write_audio(x: np.ndarray, path: str) -> None:
    x = np.clip(x, -1, 1).astype(np.float32)
    p = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", "-",
                        "-c:a", "flac", path], input=x.tobytes(), capture_output=True)
    if p.returncode:
        raise RuntimeError(p.stderr.decode()[-300:])


def mux(out: str, dur: float, audios: list[tuple[str, str]], fps: str = "24000/1001", subs: list[tuple[str, str]] = (),
        codec: str = "ac3") -> None:
    """A Matroska file: a tiny black video of `dur` seconds, the audio files (path, language) and subtitles."""
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=black:s=64x36:r={fps}:d={dur}"]
    for p, _ in audios:
        cmd += ["-i", p]
    for p, _ in subs:
        cmd += ["-i", p]
    cmd += ["-map", "0:v"]
    for i in range(len(audios)):
        cmd += ["-map", f"{i + 1}:a"]
    for i in range(len(subs)):
        cmd += ["-map", f"{len(audios) + 1 + i}:s"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage", "-c:a", codec, "-ar", "48000", "-b:a", "192k"]
    if subs:
        cmd += ["-c:s", "srt"]
    for i, (_, lang) in enumerate(audios):
        cmd += [f"-metadata:s:a:{i}", f"language={lang}"]
    for i, (_, lang) in enumerate(subs):
        cmd += [f"-metadata:s:s:{i}", f"language={lang}"]
    cmd += ["-t", str(dur), out]
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode:
        raise RuntimeError(p.stderr.decode()[-500:])


def srt(sched: list[tuple[float, float]], path: str, seed: int, jitter: float = 0.06, shift: float = 0.0,
        scale: float = 1.0, merge_every: int = 0) -> list[tuple[float, float]]:
    rng = np.random.default_rng(seed + 3000)
    lines = []
    i = 0
    while i < len(sched):
        s, e = sched[i]
        if merge_every and i % merge_every == merge_every - 1 and i + 1 < len(sched):
            e = sched[i + 1][1]
            i += 1
        lines.append(((s + rng.uniform(-jitter, jitter)) * scale + shift, (e + rng.uniform(-jitter, jitter)) * scale + shift))
        i += 1
    with open(path, "w", encoding="utf-8") as f:
        for k, (s, e) in enumerate(lines, 1):
            def ts(t):
                ms = int(round(max(0, t) * 1000))
                return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
            f.write(f"{k}\n{ts(s)} --> {ts(e)}\nline {k}\n\n")
    return lines


def film(work: str, name: str, dur: float = 420.0, seed: int = 1, quiet: bool = False) -> dict:
    """The parts of one film: schedule, bed, original and French speech (numpy, 16 kHz)."""
    sch = schedule(dur, seed)
    b = bed(dur, seed, quiet)
    if quiet:
        return {"dur": dur, "sched": sch, "orig": b * 0.5, "fre": eq(b * 0.5, seed)}
    so, sf = speech(dur, sch, seed), speech(dur, sch, seed + 77)
    return {"dur": dur, "sched": sch, "orig": b + so, "fre": eq(b, seed) + sf}


def cut(x: np.ndarray, at: float, length: float) -> np.ndarray:
    a, L = int(at * SR), int(length * SR)
    return np.concatenate([x[:a], x[a + L:]])


def delay(x: np.ndarray, d: float, seed: int = 9) -> np.ndarray:
    """Positive: d seconds of other sound (a logo) before the film; negative: the start is cut."""
    if d >= 0:
        lead = _bandnoise(np.random.default_rng(seed), int(d * SR), 200, 3000) * 0.05
        return np.concatenate([lead, x])
    return x[int(-d * SR):]


def speedup(x: np.ndarray, k: float) -> np.ndarray:
    """PAL speed-up: played k times faster, pitch included (as 24 -> 25 fps telecine)."""
    n = int(len(x) / k)
    return np.interp(np.arange(n) * k, np.arange(len(x)), x)


def make_set(work: str, dur: float = 420.0, seed: int = 1) -> dict:
    """Every synthetic case the tests use; returns their paths."""
    os.makedirs(work, exist_ok=True)
    f = film(work, "a", dur, seed)
    p = lambda n: os.path.join(work, n)  # noqa: E731
    k = 25 / (24000 / 1001)
    write_audio(f["orig"], p("orig.flac"))
    write_audio(f["fre"], p("fre.flac"))
    write_audio(delay(f["orig"], 3.2), p("orig+3.2.flac"))
    write_audio(delay(f["fre"], 3.2), p("fre+3.2.flac"))
    write_audio(delay(f["fre"], -1.5), p("fre-1.5.flac"))
    write_audio(speedup(f["fre"], k), p("fre-pal.flac"))
    write_audio(cut(f["fre"], dur * 0.45, 25.0), p("fre-cut.flac"))
    write_audio(speedup(cut(f["fre"], dur * 0.45, 25.0), k), p("fre-pal-cut.flac"))
    q = film(work, "q", dur, seed + 5, quiet=True)
    write_audio(q["orig"], p("quiet-orig.flac"))
    write_audio(delay(q["fre"], 2.0), p("quiet-fre.flac"))
    srt(f["sched"], p("en.srt"), seed, jitter=0.05)
    srt(f["sched"], p("fr.srt"), seed + 1, jitter=0.08, merge_every=7)
    srt(f["sched"], p("fr+2s.srt"), seed + 1, jitter=0.08, merge_every=7, shift=2.0)
    srt(f["sched"], p("fr-pal.srt"), seed + 1, jitter=0.08, merge_every=7, scale=1 / k)
    srt(schedule(dur, seed + 50), p("fr-other-episode.srt"), seed + 2, jitter=0.08)
    out = {
        "kept": p("kept.mkv"),                       # original audio, no French
        "kept_subs": p("kept-subs.mkv"),             # original audio + English subs (embedded)
        "multi_offset": p("multi+3.2.mkv"),          # MULTi release, same cut, 3.2 s later
        "vf_offset": p("vf-1.5.mkv"),                # VF only, 1.5 s earlier
        "vf_pal": p("vf-pal.mkv"),                   # VF only, 25 fps PAL speed-up
        "vf_cut": p("vf-cut.mkv"),                   # VF only, a 25 s scene missing
        "vf_pal_cut": p("vf-pal-cut.mkv"),           # both: PAL and a scene missing
        "quiet_kept": p("quiet-kept.mkv"), "quiet_vf": p("quiet-vf.mkv"),
        "en": p("en.srt"), "fr": p("fr.srt"), "fr_2s": p("fr+2s.srt"), "fr_pal": p("fr-pal.srt"),
        "fr_other": p("fr-other-episode.srt"), "dur": dur,
        "vf_subs": p("vf-subs.mkv"),                 # VF only, 1.5 s earlier, English then French subs (+2 s)
    }
    mux(out["kept"], dur, [(p("orig.flac"), "eng")])
    mux(out["kept_subs"], dur, [(p("orig.flac"), "eng")], subs=[(p("en.srt"), "eng")])
    mux(out["vf_subs"], dur - 1.5, [(p("fre-1.5.flac"), "fre")], subs=[(p("en.srt"), "eng"), (p("fr+2s.srt"), "fre")])
    mux(out["multi_offset"], dur + 3.2, [(p("orig+3.2.flac"), "eng"), (p("fre+3.2.flac"), "fre")])
    mux(out["vf_offset"], dur - 1.5, [(p("fre-1.5.flac"), "fre")])
    mux(out["vf_pal"], dur / k, [(p("fre-pal.flac"), "fre")], fps="25")
    mux(out["vf_cut"], dur - 25, [(p("fre-cut.flac"), "fre")])
    mux(out["vf_pal_cut"], (dur - 25) / k, [(p("fre-pal-cut.flac"), "fre")], fps="25")
    mux(out["quiet_kept"], dur, [(p("quiet-orig.flac"), "eng")])
    mux(out["quiet_vf"], dur + 2, [(p("quiet-fre.flac"), "fre")])
    return out
