import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from scipy.io import wavfile

from shared_sync_analysis import checkpoints, correlate, fit
from shared_master import current, reference_camera, review, verify_linear
from harness_video_sync import run_video_sync


def points(offsets):
    return [dict(lag=lag, time=i * 60, reliable=True) for i, lag in enumerate(offsets)]


class SharedSyncTests(unittest.TestCase):
    def test_minute_spacing_and_camera_check(self):
        self.assertEqual(checkpoints(190), [2.5, 60, 120, 180, 187.5])
        self.assertEqual(checkpoints(190, camera=True), [2.5, 95, 187.5])
        self.assertEqual(fit(points([.01, .03, .02]), [], .04, camera=True)["lag"], 0)
        self.assertTrue(fit(points([0, .1, .2]), [], .04, camera=True)["review"])

    @patch("shared_master.review")
    @patch("shared_master.measure")
    def test_bad_tempo_output_requires_review(self, measure, review_clip):
        plan = fit(points([0, .06, .12]), points([0]), .04)
        measure.return_value = dict(lag=.09, reliable=True)
        verify_linear(plan, "track", "wide", 125, .04, "temp", "wav")
        review_clip.assert_called_once()

    def test_silence_is_not_a_sync_match(self):
        self.assertEqual(correlate(np.zeros(8000), np.zeros(8000), 1), (0, 0))
        self.assertTrue(fit([dict(time=0, reliable=False)], [], .04)["review"])

    def test_signed_lag(self):
        x = np.random.default_rng(1).normal(size=40000)
        y = -np.roll(x, 1600)
        self.assertEqual(correlate(x, y, 1)[0], .2)
        self.assertEqual(correlate(y, x, 1)[0], -.2)

    def test_fixed_linear_uncertain(self):
        fixed = fit(points([.17, .20, .24]), [], 1/24)
        self.assertAlmostEqual(fixed["lag"], .205)
        self.assertEqual(fixed["slope"], 0)
        drift = fit(points([.1, .16, .22]), [], .04)
        self.assertAlmostEqual(drift["slope"], .001)
        self.assertFalse(drift["review"])
        self.assertTrue(fit(points([.1, .28, .1]), [], .04)["review"])
        self.assertTrue(fit(points([.1, .16, .22]), points([.5]), .04)["review"])

    def test_reference(self):
        for name in ["Interview Wide", "Intro Wide", "Reading Front"]:
            self.assertEqual(reference_camera([Path("Side"), Path(name)]), Path(name))
        self.assertEqual(reference_camera([Path("Only")]), Path("Only"))

    @patch("shared_master.run_cmd")
    def test_review_requires_explicit_choice(self, run):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a, b = root / "cam", root / "wav"
            a.touch()
            b.touch()
            run.side_effect = lambda cmd: Path(cmd[-1]).touch()
            plan = fit(points([.1, .28, .1]), [], .04)
            with self.assertRaisesRegex(ValueError, "before transcription"):
                review(plan, a, b, root)
            folder = next((root / "sync-review").iterdir())
            (folder / "choice.txt").write_text("aligned")
            review(plan, a, b, root)
            self.assertEqual(plan["lag"], 0)

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg")
    def test_shared_stream_and_short_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "Raw"
            raw.mkdir()
            (root / "Input").mkdir()
            ambient = raw / "ambient.wav"
            clean = raw / "clean.wav"
            noise = np.random.default_rng(8).normal(0, 2000, 48000 * 8).astype("int16")
            wavfile.write(ambient, 48000, noise)
            wavfile.write(clean, 48000, np.pad(noise[:288000], (9600, 0)))
            wide = raw / "Wide.mp4"
            guest = raw / "Guest.mp4"
            host = raw / "Host.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=size=64x64:rate=24:duration=8", "-i", str(ambient),
                            "-c:v", "libx264", "-c:a", "aac", str(wide)], check=True)
            shutil.copyfile(wide, guest)
            shutil.copyfile(wide, host)
            result = run_video_sync(raw, clean, [host, guest, wide])
            report = result["sync_reports"][0]
            self.assertTrue(report["verified"])
            self.assertEqual(report["video_path"], str(wide))
            self.assertEqual(len(result["prepped_videos"]), 3)
            self.assertAlmostEqual(report["lag_ms"], 200, delta=1)
            self.assertAlmostEqual(report["tail_seconds"], 2, delta=.01)
            rate, data = wavfile.read(result["prepped_audio_wav"])
            self.assertAlmostEqual(len(data) / rate, 8, delta=.025)
            self.assertGreater(np.std(data[-rate:]), 100)
            self.assertTrue(current(result))
            clean.unlink()
            self.assertFalse(current(result))
            from harness_transcribe_prepped import verified_wav
            with self.assertRaisesRegex(ValueError, "before transcription"):
                verified_wav(result)
