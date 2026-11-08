"""Every threshold arr-align decides with, in one place.

These are a starting point (MULTILINGUAL.md, "Making the lining up reliable"). The
measurement harness (`arr-align harness`) runs the pipeline on damaged copies of
files that already have both languages, and these values are tuned until it never
accepts a case it cannot truly fix. Override any of them with `--thresholds FILE`
(a JSON object with some of these keys) or the ARR_ALIGN_THRESHOLDS environment
variable (same JSON, inline).
"""
from __future__ import annotations

import json
import os

DEFAULTS: dict = {
    # ---- audio (dubs)
    "rate": 8000,                 # Hz, mono decode for the correlation
    "window_s": 10.0,             # correlation window
    "step_s": 30.0,               # one window every step_s, across the whole film
    "max_offset_s": 60.0,         # widest constant offset searched (logos, recaps)
    "local_search_s": 15.0,       # per-window search around the global offset
    "min_rms_db": -50.0,          # a window quieter than this (either track) is skipped
    "peak_ratio": 2.0,            # a clear peak: highest / second-highest outside +-peak_exclusion_s
    "peak_exclusion_s": 0.05,
    "min_windows": 8,             # fewer usable windows: cannot tell
    "min_usable_fraction": 0.25,  # ... or fewer than this share of all windows
    "flat_tolerance_s": 0.020,    # flat: within 20 ms of the median offset
    "flat_fraction": 0.80,        # ... in at least 80% of usable windows
    "quarter_min_windows": 1,     # ... and in every quarter of the film
    "known_ratios": [25 / 23.976, 24 / 23.976, 25 / 24],   # and their inverses
    "ratio_tolerance": 0.0005,    # a slope matches a known ratio within this
    "step_min_windows": 3,        # steps: at least two flat runs this long
    "merged_tolerance_s": 0.040,  # merged file: 0 +- 40 ms in every usable window, except isolated ones:
    "merged_outlier_s": 0.080,    # ... a window may be off by up to 80 ms
    "merged_outlier_share": 0.03,  # ... when such windows are at most 3 % of the usable ones
    "merged_median_s": 0.015,     # ... and the median window is within 15 ms
    "length_tolerance_s": 2.0,    # the dub must end within this of the video's end
    "dub_codec": "ac3",           # re-encode a stretched dub (stream copy otherwise)
    "dub_bitrate": "640k",
    # ---- subtitles
    "pair_window_s": 1.0,         # two lines pair when their starts are this close
    "pair_fraction": 0.70,        # recorded only: at least 70% of lines pair with the existing subtitle
    "pair_median_s": 0.250,       # ... with a median start gap under 250 ms
    "pair_strong_fraction": 0.90, # one shift (one piece) pairing this many lines with the file's own subtitle,
    "pair_strong_median_s": 0.100,  # this close: the onset contrast is waived (a film whose speech detection is blurry)
    "speech_margin": 0.10,        # recorded only: speech overlap >= the file's own subtitle's, minus this
    "speech_min": 0.35,           # ... without an own subtitle: at least this share on speech
    "onset_window_s": 0.35,       # a line starts on speech: a speech onset within this of its start
    "onset_gap_s": 0.3,           # an onset: speech after at least this much non-speech
    "onset_margin": 0.04,         # share of lines starting on speech >= the own subtitle's, minus this
    "onset_contrast": 0.15,       # ... and this much more than the same subtitle shifted
    "onset_contrast_floor": 0.08, # ... or, below it, at least this much with the own subtitle's contrast or onsets matched
    "control_shifts_s": [-23.0, -11.0, 7.0, 17.0, 29.0],
    "quarter_min_lines": 1,       # lines starting in every quarter of the film
    "edge_tolerance_s": 5.0,      # first / last line inside the film (+- this)
    "piece_jump_s": 0.5,          # alass split: a shift change bigger than this starts a piece
    "max_pieces": 4,
    "min_piece_lines": 8,         # a smaller piece cannot be checked: rejected
    "ffsubsync_vad": "webrtc",    # webrtc | auditok | subs_then_webrtc ...
    "vad_rate": 16000,
    "vad_frame_s": 0.03,
    "vad_band_ratio": 0.55,       # speech frame: >= this share of its energy in 300-3400 Hz
    "vad_floor_db": 12.0,         # ... and this much above the film's quiet frames
}


def load(path: str | None = None) -> dict:
    t = dict(DEFAULTS)
    raw = os.environ.get("ARR_ALIGN_THRESHOLDS")
    if raw:
        t.update(json.loads(raw))
    if path:
        with open(path, encoding="utf-8") as f:
            t.update(json.load(f))
    unknown = set(t) - set(DEFAULTS)
    if unknown:
        raise SystemExit(f"arr-align: unknown threshold(s): {', '.join(sorted(unknown))}")
    return t
