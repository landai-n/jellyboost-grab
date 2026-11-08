"""arr-align on synthetic media. Runs inside the image (jellyboost-align):

  docker run --rm --entrypoint python3 jellyboost-align -m unittest discover -s /opt/arr-align/test -v
"""
import os
import shutil
import subprocess
import tempfile
import unittest

import numpy as np

from arr_align import dub, media, subs, synth, thresholds

T = thresholds.load()


class Synthetic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="arr-align-test-")
        cls.m = synth.make_set(cls.dir, 420.0, 1)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def out(self, name):
        return os.path.join(self.dir, name)

    # ---------------------------------------------------------------- dubs
    def test_same_cut_with_offset_is_merged(self):
        v = dub.dub_check(self.m["kept"], self.m["multi_offset"], T, "eng", "fre")
        self.assertTrue(v["ok"], v.get("reason"))
        self.assertEqual((v["shape"]["shape"], v["decision"]), ("flat", "merge"))
        self.assertTrue(v["sameLanguage"])  # measured against the release's own English track
        self.assertAlmostEqual(v["offset"], 3.2, delta=0.02)
        m = dub.dub_merge(self.m["kept"], self.m["multi_offset"], self.out("merged.mkv"), T, "eng", "fre", v["offset"])
        self.assertTrue(m["ok"], m.get("reason"))
        self.assertLessEqual(m["check"]["worst"], T["merged_tolerance_s"])
        a = media.streams(media.probe(self.out("merged.mkv")), "audio")
        self.assertEqual([x["lang"] for x in a], ["eng", "fre"])

    def test_vf_only_dub_lines_up_through_music_and_effects(self):
        v = dub.dub_check(self.m["kept"], self.m["vf_offset"], T, "eng", "fre")
        self.assertTrue(v["ok"], v.get("reason"))
        self.assertFalse(v["sameLanguage"])
        self.assertAlmostEqual(v["offset"], -1.5, delta=0.02)
        m = dub.dub_merge(self.m["kept"], self.m["vf_offset"], self.out("merged-vf.mkv"), T, "eng", "fre", v["offset"])
        self.assertTrue(m["ok"], m.get("reason"))

    def test_different_cut_is_rejected(self):
        v = dub.dub_check(self.m["kept"], self.m["vf_cut"], T, "eng", "fre")
        self.assertFalse(v["ok"])
        self.assertEqual(v["shape"]["shape"], "steps")
        self.assertIn("different cut", v["reason"])

    def test_pal_is_stretched_then_accepted_only_if_flat(self):
        v = dub.dub_check(self.m["kept"], self.m["vf_pal"], T, "eng", "fre")
        self.assertTrue(v["ok"], v.get("reason"))
        self.assertNotEqual(v["shape"]["shape"], "flat")       # as downloaded: not flat
        self.assertEqual(v["decision"], "stretch-merge")
        self.assertAlmostEqual(v["ratio"], (24000 / 1001) / 25, delta=T["ratio_tolerance"])
        self.assertEqual(v["stretched"][v["stretch"]]["shape"], "flat")  # measured again after stretching
        m = dub.dub_merge(self.m["kept"], self.m["vf_pal"], self.out("merged-pal.mkv"), T, "eng", "fre",
                          v["offset"], v["ratio"], v["stretch"], v["sampleRate"])
        self.assertTrue(m["ok"], m.get("reason"))
        # PAL and a cut scene: stretching cannot make it flat
        v2 = dub.dub_check(self.m["kept"], self.m["vf_pal_cut"], T, "eng", "fre")
        self.assertFalse(v2["ok"])

    def test_quiet_film_has_too_few_windows(self):
        v = dub.dub_check(self.m["quiet_kept"], self.m["quiet_vf"], T, "eng", "fre")
        self.assertFalse(v["ok"])
        self.assertEqual(v["shape"]["shape"], "too-few")

    def test_merged_file_with_a_planted_100ms_error_is_caught(self):
        good = dub.dub_check(self.m["kept"], self.m["vf_offset"], T, "eng", "fre")["offset"]
        track = self.out("fre.mka")
        media.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", self.m["vf_offset"], "-map", "0:a:0", "-c", "copy", track])
        bad = self.out("planted.mkv")
        media.run(["mkvmerge", "-q", "-o", bad, self.m["kept"], "--sync", f"0:{int(round(-good * 1000)) + 100}", track])
        c = dub.merged_check(bad, T, 0, 1)
        self.assertFalse(c["ok"])
        self.assertAlmostEqual(c["median"], 0.1, delta=0.01)
        # the same through dub-merge: the output is removed
        m = dub.dub_merge(self.m["kept"], self.m["vf_offset"], self.out("planted2.mkv"), T, "eng", "fre", good - 0.1)
        self.assertFalse(m["ok"])
        self.assertFalse(os.path.exists(self.out("planted2.mkv")))

    def test_merged_dub_must_be_as_long_as_the_video(self):
        short = self.out("short.mka")
        media.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", self.m["kept"], "-map", "0:a:0", "-t", "300",
                   "-c:a", "ac3", short])
        media.run(["mkvpropedit", short, "--edit", "track:a1", "--set", "language=fre"])
        m = dub.dub_merge(self.m["kept"], short, self.out("short.mkv"), T, "eng", "fre", 0.0)
        self.assertFalse(m["ok"])
        self.assertIn("ends at", m["reason"])

    # ---------------------------------------------------------------- subtitles
    def check(self, sub, ref=True, align=False, video=None):
        return subs.subs_align(video or self.m["kept"], sub, self.out("aligned.srt") if align else None, T,
                               ref=self.m["en"] if ref else None, lang="fre", check_only=not align, no_ref=not ref)

    def test_correct_subtitle_passes_the_checks(self):
        v = self.check(self.m["fr"])
        self.assertTrue(v["ok"], v.get("reason"))

    def test_subtitle_two_seconds_off_is_rejected(self):
        v = self.check(self.m["fr_2s"])
        self.assertFalse(v["ok"])
        self.assertFalse(v["checks"]["pairing"]["ok"])
        self.assertFalse(v["checks"]["speech"]["ok"])
        v = self.check(self.m["fr_2s"], ref=False)  # no existing subtitle: speech alone still rejects it
        self.assertFalse(v["ok"])

    def test_subtitle_from_the_wrong_episode_is_rejected(self):
        for ref in (True, False):
            self.assertFalse(self.check(self.m["fr_other"], ref=ref)["ok"])
            self.assertFalse(self.check(self.m["fr_other"], ref=ref, align=True)["ok"], f"aligned, ref={ref}")

    def test_lined_up_subtitles_are_accepted_close_to_the_truth(self):
        truth = subs.parse_srt(self.m["fr"])
        for sub in (self.m["fr_2s"], self.m["fr_pal"]):
            for ref in (True, False):
                v = self.check(sub, ref=ref, align=True)
                self.assertTrue(v["ok"], f"{sub} ref={ref}: {v.get('reason')}")
                self.assertEqual(v["method"], "alass" if ref else "ffsubsync")
                got = subs.parse_srt(self.out("aligned.srt"))
                err = np.median([abs(a["start"] - b["start"]) for a, b in zip(got, truth)])
                self.assertLess(err, 0.15, f"{sub} ref={ref}")

    def test_embedded_subtitle_is_the_reference(self):
        v = subs.subs_align(self.m["kept_subs"], self.m["fr_2s"], self.out("emb.srt"), T, lang="fre")
        self.assertTrue(v["ok"], v.get("reason"))
        self.assertEqual((v["method"], v["reference"]), ("alass", "embedded"))

    def test_another_releases_subtitle_is_taken_by_language(self):
        v = subs.subs_align(self.m["kept_subs"], self.m["vf_subs"], self.out("donor.srt"), T, lang="fre")
        self.assertTrue(v["ok"], v.get("reason"))
        truth = subs.parse_srt(self.m["fr"])
        got = subs.parse_srt(self.out("donor.srt"))
        self.assertEqual(len(got), len(truth))  # the French stream, not the English one before it
        self.assertLess(np.median([abs(a["start"] - b["start"]) for a, b in zip(got, truth)]), 0.15)
        with self.assertRaisesRegex(media.MediaError, "no text subtitle in ger"):
            subs.subs_align(self.m["kept_subs"], self.m["vf_subs"], self.out("none.srt"), T, lang="ger")

    def test_cli_prints_one_json_verdict(self):
        p = subprocess.run(["python3", "-m", "arr_align", "dub-check", "--kept", self.m["quiet_kept"], "--dub",
                            self.m["quiet_vf"], "--ref-lang", "eng", "--dub-lang", "fre"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        import json
        v = json.loads(p.stdout)
        self.assertEqual((v["ok"], v["decision"]), (False, "reject"))
        self.assertIn("usable", v["curve"])  # the long per-window curve is summarised
        p = subprocess.run(["python3", "-m", "arr_align", "dub-check", "--kept", "/nope.mkv", "--dub", "/nope2.mkv"],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)


class Pure(unittest.TestCase):
    def curve(self, pts, dur=3600.0):
        return {"duration": dur, "windows": [{"t": t, "offset": o, "usable": o is not None} for t, o in pts]}

    def test_classify(self):
        ts = np.arange(20, 3600, 30.0)
        flat = self.curve([(t, 1.0 + 0.005 * np.sin(t)) for t in ts])
        self.assertEqual(dub.classify(flat, T)["shape"], "flat")
        q = 24 / (24000 / 1001)
        slope = self.curve([(t, 0.5 + (q - 1) * t) for t in ts])
        s = dub.classify(slope, T)
        self.assertEqual(s["shape"], "slope")
        self.assertAlmostEqual(s["knownRatio"], q, places=5)
        odd = self.curve([(t, 0.5 + 0.0031 * t) for t in ts])
        self.assertEqual(dub.classify(odd, T)["shape"], "drift")
        steps = self.curve([(t, 0.0 if t < 1800 else 12.0) for t in ts])
        self.assertEqual(dub.classify(steps, T)["shape"], "steps")
        few = self.curve([(t, 1.0 if i % 10 == 0 else None) for i, t in enumerate(ts)])
        self.assertEqual(dub.classify(few, T)["shape"], "too-few")
        half = self.curve([(t, 1.0 if t < 1800 else None) for t in ts])  # flat, but half the film is unknown
        self.assertNotEqual(dub.classify(half, T)["shape"], "flat")

    def test_srt_round_trip_and_pairing(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "a.srt")
            with open(p, "w", encoding="cp1252") as f:
                f.write("1\r\n00:00:01,5 --> 00:00:02,000\r\nCafé\r\n\r\n2\r\n00:01:00,250 --> 00:01:01,000\r\nb\r\n")
            lines = subs.parse_srt(p)
            self.assertEqual([x["start"] for x in lines], [1.5, 60.25])
            self.assertEqual(lines[0]["text"], "Café")
            subs.write_srt(lines, p)
            self.assertEqual(subs.parse_srt(p), lines)
            ref = [{"start": 1.6, "end": 2}, {"start": 61.5, "end": 62}]
            self.assertEqual(subs.pairing(lines, ref, T)["pairs"], 1)
        finally:
            shutil.rmtree(d)

    def test_the_reference_is_the_fullest_subtitle_never_a_forced_one(self):
        # Mockingjay (LiHDL): FR Forced first, then FR Full, ENG Full, ENG SDH; an Indonesian candidate
        info = {"streams": [
            {"codec_type": "video"},
            {"codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "fre", "title": "FR Forced : SRT"}},
            {"codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "fre", "title": "FR Full : SRT"}},
            {"codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}, "disposition": {"forced": 1}},
            {"codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng", "title": "ENG Full : SRT"}},
            {"codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "eng"}}]}
        counts = {0: 12, 1: 1400, 2: 10, 3: 1372}
        extracted = []
        d = tempfile.mkdtemp()

        def extract(path, n, out):
            extracted.append(n)
            subs.write_srt([{"start": i * 2.0, "end": i * 2.0 + 1, "text": "x"} for i in range(counts[n])], out)
        probe, ext = media.probe, media.extract_sub
        media.probe, media.extract_sub = (lambda path: info), extract
        try:
            lines, path = subs.own_subtitle("film.mkv", d, "indonesian")
            self.assertEqual((len(lines), sorted(extracted)), (1400, [1, 3]))  # no forced one is even read
            self.assertEqual(subs.own_subtitle("film.mkv", d, "french")[0].__len__(), 1372)
        finally:
            media.probe, media.extract_sub = probe, ext
            shutil.rmtree(d)
        self.assertEqual(media.find_text_sub(info, "english"), 3)

    def test_credits_and_adverts_are_left_out_of_the_line_up(self):
        lines = [{"start": 20, "end": 50, "text": "Lebah Ganteng\nhttp://www.lebahku.com"},
                 {"start": 54, "end": 57, "text": "Mulai dari yang sederhana."},
                 {"start": 60, "end": 62, "text": "Diterjemahkan oleh Budi"},
                 {"start": 70, "end": 72, "text": "Stand by me."},
                 {"start": 80, "end": 82, "text": "Subtitles by OpenSubtitles"},
                 {"start": 90, "end": 92, "text": "Sous-titrage par XYZ"},
                 {"start": 99, "end": 100, "text": "We are going by the river, Katniss."}]
        kept = [x["text"] for x in subs.drop_credits(lines)]
        self.assertEqual(kept, ["Mulai dari yang sederhana.", "Stand by me.", "We are going by the river, Katniss."])

    def test_one_strongly_paired_shift_waives_the_onset_contrast(self):
        # Mockingjay: 8.96 s, one piece, 98.7 % of lines paired within 7 ms, but the film's speech detection is blurry
        ref = [{"start": 60.0 + 5 * i, "end": 62.0 + 5 * i, "text": "x"} for i in range(1300)]  # ~6500 s of lines
        lines = [dict(x) for x in ref]
        verdicts = {"contrastOk": False, "ownOk": True}

        def speech(sub, sp, own, T_):
            return {"ok": verdicts["contrastOk"] and verdicts["ownOk"], "onsets": 0.377, "onsetsShifted": 0.367, **verdicts}
        real = subs.speech_check
        subs.speech_check = speech
        try:
            c = subs.check(lines, 7401.0, T, ref, ref, np.zeros(1), original=[dict(x, start=x["start"] - 8.96) for x in lines])
            self.assertTrue(c["ok"], c.get("reason"))
            self.assertIn("waived", c["speech"])
            verdicts["ownOk"] = False  # starts on speech less often than the file's own subtitle: still rejected
            self.assertFalse(subs.check(lines, 7401.0, T, ref, ref, np.zeros(1))["ok"])
            verdicts["ownOk"] = True
            far = [dict(x, start=x["start"] + 0.6) for x in lines]  # paired, but 600 ms off: not strong
            self.assertFalse(subs.check(far, 7401.0, T, ref, ref, np.zeros(1))["ok"])
            self.assertFalse(subs.check(lines, 7401.0, T, None, None, np.zeros(1))["ok"])  # no reference: no waiver
        finally:
            subs.speech_check = real

    def test_a_weak_onset_contrast_is_judged_against_the_files_own_subtitle(self):
        # Carrie S01E05: the OpenSubtitles Indonesian subtitle, 0.474 of lines on speech (0.328 shifted: 0.146, under
        # 0.15) where the file's own English subtitle reaches 0.348 (0.27 shifted)
        cand, own = [{"start": 1.0, "end": 2.0}], [{"start": 1.0, "end": 2.0}]
        shares = {}

        def share(lines, on, T_, shift=0.0):
            return shares[(id(lines), bool(shift))]
        real = subs.speech_overlap, subs.onsets, subs.onset_share
        subs.speech_overlap, subs.onsets, subs.onset_share = (lambda *a: 0.5), (lambda *a: []), share
        try:
            def verdict(c, c_shifted, o, o_shifted):
                shares.update({(id(cand), False): c, (id(cand), True): c_shifted,
                               (id(own), False): o, (id(own), True): o_shifted})
                return subs.speech_check(cand, np.zeros(1), own, T)
            v = verdict(0.474, 0.328, 0.348, 0.27)
            self.assertTrue(v["ok"], v)
            self.assertIn("relative", v)
            self.assertTrue(verdict(0.36, 0.25, 0.348, 0.27)["ok"])  # as sharp as the own subtitle (0.11 vs 0.078)
            self.assertFalse(verdict(0.36, 0.30, 0.348, 0.20)["ok"])  # flat (0.06): a wrong subtitle
            self.assertFalse(verdict(0.36, 0.25, 0.40, 0.20)["ok"])  # weaker than the own subtitle on both counts
            self.assertTrue(verdict(0.60, 0.30, 0.50, 0.30)["ok"])  # a clear contrast needs nothing else
            verdict(0.474, 0.328, 0.348, 0.27)
            self.assertFalse(subs.speech_check(cand, np.zeros(1), None, T)["ok"])  # no own subtitle: 0.15 holds
        finally:
            subs.speech_overlap, subs.onsets, subs.onset_share = real

    def test_thresholds_override(self):
        os.environ["ARR_ALIGN_THRESHOLDS"] = '{"flat_tolerance_s": 0.01}'
        try:
            self.assertEqual(thresholds.load()["flat_tolerance_s"], 0.01)
        finally:
            del os.environ["ARR_ALIGN_THRESHOLDS"]


if __name__ == "__main__":
    unittest.main()


class Serve(unittest.TestCase):
    def test_a_job_is_run_and_answered(self):
        from arr_align import serve
        with tempfile.TemporaryDirectory() as jobs:
            serve._write(os.path.join(jobs, "a.job.json"), {"args": ["version"]})
            serve._write(os.path.join(jobs, "b.job.json"), {"args": ["dub-check", "--kept", "/nope.mkv", "--dub", "/nope2.mkv"]})
            serve.serve(jobs, forever=False)
            with open(os.path.join(jobs, "a.result.json")) as f:
                a = __import__("json").load(f)
            with open(os.path.join(jobs, "b.result.json")) as f:
                b = __import__("json").load(f)
            self.assertEqual((a["exit"], a["result"]["version"]), (0, __import__("arr_align").VERSION))
            self.assertEqual((b["exit"], b["result"]["ok"]), (2, False))  # missing files: could not run
            self.assertTrue(os.path.exists(os.path.join(jobs, "worker.json")))
            self.assertEqual([n for n in os.listdir(jobs) if n.endswith((".job.json", ".running"))], [])

    def test_a_job_left_running_is_answered_with_an_error(self):
        from arr_align import serve
        with tempfile.TemporaryDirectory() as jobs:
            open(os.path.join(jobs, "c.running"), "w").write('{"args": ["version"]}')
            serve.serve(jobs, forever=False)
            with open(os.path.join(jobs, "c.result.json")) as f:
                self.assertIn("restarted", __import__("json").load(f)["result"]["error"])
