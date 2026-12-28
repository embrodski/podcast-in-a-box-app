"""Contract and decoded-media checks for the transcript-editor CLI."""

import array
import json
import math
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from podcast_dsl.commands import ContentCutCommand
from podcast_dsl.config import clear_segments_overlay, load_segments_overlay
from podcast_dsl.content_cut import ContentCutError, build_content_plan, is_editor_export
from podcast_dsl.content_render import _blend, assemble_pcm
from podcast_dsl.parser import _parse_lines, parse_dsl_line


ROOT = Path(__file__).resolve().parent
TOOLS = shutil.which("ffmpeg") and shutil.which("ffprobe")
HEAD = "!cut 0 0\n!opening 0\n"


def _plan(dsl):
    return build_content_plan(_parse_lines(dsl.splitlines()))


class GrammarTests(unittest.TestCase):
    def test_line_parses_without_context_and_preserves_decimal_precision(self):
        cmd = parse_dsl_line(" \t!content-cut 3.799000000001\t4.108 20.25  // join ")
        self.assertIsInstance(cmd, ContentCutCommand)
        self.assertEqual((cmd.outgoing, cmd.incoming, cmd.fade_ms),
                         (Decimal("3.799000000001"), Decimal("4.108"), Decimal("20.25")))
        self.assertIsNone(parse_dsl_line("!content-cut START 0 0").outgoing)
        self.assertIsNone(parse_dsl_line("!content-cut 12 END 0").incoming)

    def test_invalid_grammar_reports_line(self):
        for args in ("0 1", "1 1 0", "2 1 0", "0 1 -2", "NaN 2 0", "0 inf 0",
                     "0 1 2ms", "0 1 1e1", "START END 0", "START 1 20", "2 END 1", "END 1 0"):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "line 3"):
                _parse_lines(["", "// title", f"!content-cut {args}"])

    def test_linear_gain_is_complementary_including_across_block_boundaries(self):
        from io import BytesIO

        one = array.array("f", [1] * 4).tobytes()
        zero = array.array("f", [0] * 4).tobytes()
        dst = BytesIO()
        with patch("podcast_dsl.content_render._BLOCK", 2):
            _blend(BytesIO(one), BytesIO(zero), dst, 4, 1)
        for actual, expected in zip(array.array("f", dst.getvalue()), (1, 2/3, 1/3, 0), strict=True):
            self.assertAlmostEqual(actual, expected)


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.rows_path = self.path / "rows.json"
        self.segments = self.path / "segments.json"
        self.segments.write_text(json.dumps({"main": {
            "audio_file": str(self.path / "master.wav"),
            "transcript_file": str(self.rows_path),
            "video_files": {name: {"file": str(self.path / (name + ".mp4")), "offset": offset}
                            for name, offset in (("wide", 0), ("speaker_1", 0.2))},
        }}), encoding="utf-8")
        load_segments_overlay(self.segments)
        self.addCleanup(clear_segments_overlay)

        def stream(_file, kind):
            if kind == "a:0":
                return {"sample_rate": "48000", "channels": 1, "duration": "60"}, {"format_name": "wav"}
            return {"width": 160, "height": 90, "duration": "61",
                    "r_frame_rate": "30000/1001", "time_base": "1/30000"}, {}

        probe = patch("podcast_dsl.content_cut._probe_stream", side_effect=stream)
        probe.start()
        self.addCleanup(probe.stop)

    def rows(self, *bounds):
        self.rows_path.write_text(json.dumps({str(i): {"start": start, "end": end, "text": ""}
                                             for i, (start, end) in enumerate(bounds)}), encoding="utf-8")

    def test_repeated_row_with_relative_slices(self):
        self.rows((10, 18))
        plan = _plan(HEAD + "$segmentmain/0 slice(:2.400)\n!content-cut 12.400 15.100 20\n"
                     "$segmentmain/0 slice(5.100:)")
        self.assertEqual(plan.samples, 253440)
        self.assertEqual(plan.spans[1].output_start, 114240)
        # The nearest midpoint frame lies before the overlap, so clamp upward.
        self.assertEqual(plan.shots[1].first_frame, 58)

    def test_different_camera_and_explicit_offset(self):
        self.rows((30, 32), (42, 44))
        plan = _plan(HEAD + "$segmentmain/0 slice(:1.800)\n!content-cut 31.800 42.250 12\n"
                     "!camera speaker_1\n$segmentmain/1 slice(0.250:)")
        self.assertEqual(plan.samples, 169824)
        shot = plan.shots[1]
        self.assertEqual(shot.camera, "speaker_1")
        self.assertEqual(shot.source_zero, Fraction(shot.first_frame * 1001, 24000)
                         + Fraction("42.450") - Fraction(plan.spans[1].output_start, 48000))

    def test_outer_edges_single_clip_and_padding_override(self):
        self.rows((10, 18))
        plan = _plan("!cut 500 500\n!opening 1000\n!content-cut START 10.500 0\n"
                     "$segmentmain/0 slice(0.500:6.000)\n!content-cut 16.000 END 0")
        self.assertEqual(plan.samples, 264000)
        self.assertEqual(plan.spans[0].start, 504000)
        self.assertEqual(len(plan.shots), 1)

    def test_picture_only_switch_and_overlay_use_the_output_clock(self):
        self.rows((0, 3.799), (4.108, 6), (6, 8.549), (9.233, 12))
        plan = _plan(HEAD + "!content-cut START 0 0\n!camera speaker_1\n$segmentmain/0\n"
                     "!content-cut 3.799 4.108 20\n!camera wide\n$segmentmain/1\n"
                     "!camera speaker_1\n$segmentmain/2\n!content-cut 8.549 9.233 20\n"
                     "$segmentmain/3\n!content-cut 12 END 0")
        self.assertEqual(len(plan.spans), 3)
        self.assertEqual([s.first_frame for s in plan.shots], [0, 91, 136, 197])
        self.assertEqual(plan.samples, 526416)
        commands = _parse_lines((HEAD + "$segmentmain/0\n!content-cut 3.799 4.108 20\n"
                                 "$segmentmain/1\n$segmentmain/2").splitlines())
        from podcast_dsl.commands import AudioCommand
        commands.insert(-2, AudioCommand("effect.wav"))
        with_overlay = build_content_plan(commands)
        self.assertEqual(with_overlay.overlays[0][0], 181392)

    def test_unmatched_and_competing_cuts_fail_with_source_lines(self):
        self.rows((0, 4), (5, 6), (7, 9))
        for body, error in (
            ("!content-cut 1 2 0\n$segmentmain/0", "line 3.*both neighbors"),
            ("$segmentmain/0\n!content-cut 4 5 0", "line 4.*both neighbors"),
            ("$segmentmain/0\n!content-cut START 5 0\n$segmentmain/1", "line 4.*START"),
            ("$segmentmain/0\n!content-cut 4 5 0\n!content-cut 4 5 5\n$segmentmain/1", "line 5.*duplicate"),
            ("$segmentmain/0 slice(:3.8)\n!content-cut 4 5 0\n$segmentmain/1",
             r"line 4.*segmentmain/0.*segmentmain/1.*conflict"),
            ("$segmentmain/0\n!content-cut 4 5 540\n$segmentmain/1\n!content-cut 6 7 540\n$segmentmain/2",
             "blends require.*retained span"),
            ("$segmentmain/0\n!content-cut 4 6 0\n$segmentmain/1\n!content-cut 5.5 7 0\n$segmentmain/2",
             "overlapping deletion"),
            ("$segmentmain/0\n!content-cut 4 5 0\n!shorten-join\n$segmentmain/1",
             "line 5.*ShortenJoinCommand"),
        ):
            with self.subTest(body=body), self.assertRaisesRegex(ContentCutError, error):
                _plan(HEAD + body)

    def test_editor_sample_bounds_distinguish_continuous_exports(self):
        self.rows_path.write_text(
            '{"0":{"start":0,"end":1.000020833333,"editor_source_samples":[0,48001]}}',
            encoding="utf-8",
        )
        dsl = HEAD + "$segmentmain/0"
        self.assertTrue(is_editor_export(_parse_lines(dsl.splitlines())))
        self.assertEqual(_plan(dsl).samples, 48001)
        self.rows_path.write_text('{"0":{"start":0,"end":1,"editor_source_samples":[0,48003]}}',
                                  encoding="utf-8")
        with self.assertRaisesRegex(ContentCutError, "line 3.*disagree"):
            _plan(dsl)

    def test_100_fractional_blends_have_no_accumulating_frame_error(self):
        self.rows(*[(i * 0.5, i * 0.5 + 0.25) for i in range(101)])
        lines = [HEAD, "!content-cut START 0 0", "$segmentmain/0"]
        for i in range(1, 101):
            lines += [f"!content-cut {i * 0.5 - 0.25} {i * 0.5} 20.010416666667", f"$segmentmain/{i}"]
        lines += ["!content-cut 50.25 END 0"]
        plan = _plan("\n".join(lines))
        self.assertEqual(plan.samples, 101 * 12000 - 100 * 961)
        self.assertEqual(plan.frames, 558)
        self.assertEqual(plan.shots[-1].first_frame, 552)


@unittest.skipUnless(TOOLS, "FFmpeg and FFprobe required")
class MediaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)

    def ffmpeg(self, *args):
        return subprocess.run(["ffmpeg", "-v", "error", *map(str, args)], check=True,
                              capture_output=True).stdout

    def cli(self, dsl, *flags, stdin=False, check=True, output_name="output.mp4"):
        return subprocess.run([
            sys.executable, "-m", "podcast_dsl", "-" if stdin else str(dsl),
            "-o", str(self.path / output_name), "--segments-file", str(self.path / "segments.json"),
            "--margin", "0", "--workers", "1", *flags,
        ], cwd=ROOT, input=dsl if stdin else None, encoding="utf-8", capture_output=True, check=check)

    def fixture(self):
        audio, camera = self.path / "master.wav", self.path / "wide.mp4"
        self.ffmpeg("-f", "lavfi", "-i",
                    "aevalsrc='0.5*sin(2*PI*1000*t)*between(n,48000,95999)':s=48000:d=3", audio)
        # Use a non-silent camera scratch track to prove the WAV is authoritative.
        self.ffmpeg("-f", "lavfi", "-i", "color=black:s=160x90:r=30:d=3",
                    "-f", "lavfi", "-i", "sine=f=100:r=48000:d=3",
                    "-vf", "drawbox=color=green:t=fill:enable='gte(t,1)*lt(t,2)'",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", camera)
        rows = self.path / "rows.json"
        rows.write_text(json.dumps({
            "0": {"start": 0, "end": 1, "text": "", "speaker": "wide", "editor_source_samples": [0, 48000]},
            "1": {"start": 2, "end": 3, "text": "", "speaker": "wide", "editor_source_samples": [96000, 144000]},
        }), encoding="utf-8")
        (self.path / "segments.json").write_text(json.dumps({"main": {
            "audio_file": str(audio), "transcript_file": str(rows), "audio_offset": 0,
            "enable_color_match": False, "use_video_embedded_audio": False,
            "video_files": {"wide": {"file": str(camera), "offset": 0}},
        }}), encoding="utf-8")
        dsl = self.path / "Edited Interview.dsl"
        dsl.write_text(HEAD + "!content-cut START 0 0\n!camera wide\n$segmentmain/0\n"
                       "!content-cut 1 2 20\n$segmentmain/1\n!content-cut 3 END 0\n", encoding="utf-8")
        return dsl

    def test_editor_smoke_real_file_and_stdin_dry_run(self):
        dsl = self.fixture()
        dry = self.cli(dsl.read_text(encoding="utf-8"), "--dry-run", stdin=True)
        self.assertIn("TOTAL DURATION: 1.980000000s", dry.stdout)
        self.assertIn("95040 samples at 48000 Hz, 48 frames", dry.stdout)
        output = self.path / "output.mp4"
        result = self.cli(dsl, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        pcm = self.ffmpeg("-i", output, "-map", "0:a", "-ac", "1", "-f", "s16le", "-")
        self.assertLessEqual(max(map(abs, array.array("h", pcm))), 300)
        rgb = self.ffmpeg("-i", output, "-map", "0:v", "-vf", "scale=1:1",
                          "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
        self.assertEqual(len(rgb), 48 * 3)
        self.assertLessEqual(max(rgb), 45)
        original = output.read_bytes()
        retry = self.cli(dsl, check=False)
        self.assertEqual(retry.returncode, 1)
        self.assertIn("Output already exists", retry.stderr)
        self.assertEqual(output.read_bytes(), original)

    def test_conflicting_cut_fails_dry_run_and_render_without_partial_export(self):
        dsl = self.fixture().read_text(encoding="utf-8").replace(
            "$segmentmain/0\n", "$segmentmain/0 slice(:0.8)\n")
        for flags in (("--dry-run",), ()):
            with self.subTest(flags=flags):
                result = self.cli(dsl, *flags, stdin=True, check=False)
                self.assertEqual(result.returncode, 1)
                self.assertIn("line 6: !content-cut 1 2 20 between $segmentmain/0 and $segmentmain/1",
                              result.stderr)
                self.assertIn("conflicts with the adjacent explicit slice", result.stderr)
                self.assertFalse((self.path / "output.mp4").exists())

    def test_sample_exact_pcm_assembly_with_offset_and_real_blend(self):
        dsl = self.fixture()
        audio = self.path / "master.wav"
        with wave.open(str(audio), "wb") as out:
            out.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            # First 100 samples are file offset; removed samples are -30000.
            pcm = array.array("h", [123] * 100 + [8192] * 48000
                              + [-30000] * 48000 + [16384] * 48000)
            out.writeframes(pcm.tobytes())
        config_path = self.path / "segments.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["main"]["audio_offset"] = 100 / 48000
        config_path.write_text(json.dumps(config), encoding="utf-8")
        load_segments_overlay(config_path)
        self.addCleanup(clear_segments_overlay)
        plan = _plan(dsl.read_text(encoding="utf-8"))
        pcm_path = self.path / "audio.f32"
        assemble_pcm(plan, pcm_path, self.path)
        values = array.array("f", pcm_path.read_bytes())
        self.assertEqual(len(values), 95040)
        self.assertEqual((values[0], values[47040], values[47999], values[-1]),
                         (0.25, 0.25, 0.5, 0.5))
        self.assertAlmostEqual(values[47520], 0.25 + 0.25 * 480 / 959, places=7)
        self.assertGreaterEqual(min(values), 0.25)

    def test_synthetic_40_second_export_matches_documented_frame_schedule(self):
        # Reconstruct the public timing oracle from the handoff; the editor's
        # actual fixture with these targets lives on a different computer.
        rate = 48000
        seams = (91, 197, 251, 357, 445, 497, 559, 693)
        switches = (91, 173, 280, 369, 509, 643, 724)
        blend = 960
        dropped = 0
        removals = []
        for i, frame in enumerate(seams):
            output_end = round(Fraction(frame * 1001 * rate, 24000)) + blend // 2
            start = (182352, 410352)[i] if i < 2 else output_end + dropped + i * blend
            length = (14832, 32832)[i] if i < 2 else 45504
            removals.append((start, start + length))
            dropped += length

        cameras = ("speaker_1", "speaker_0", "wide", "speaker_1", "speaker_0", "speaker_1", "speaker_0", "wide")
        colors = {"speaker_1": "blue", "speaker_0": "red", "wide": "white"}
        offsets = {"speaker_1": 9600, "speaker_0": 0, "wide": 0}
        video_files = {}
        for key in colors:
            path = self.path / (key + ".mp4")
            enabled = "+".join(f"gte(t,{(a+offsets[key])/rate})*lt(t,{(b+offsets[key])/rate})"
                               for a, b in removals)
            self.ffmpeg("-f", "lavfi", "-i", f"color={colors[key]}:s=160x90:r=30000/1001:d=40.5",
                        "-f", "lavfi", "-i", "sine=f=100:r=48000:d=40.5",
                        "-vf", f"drawbox=color=magenta:t=fill:enable='{enabled}'",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", path)
            video_files[key] = {"file": str(path), "offset": offsets[key]/rate}
        audio = self.path / "master.wav"
        excluded = "+".join(f"between(n,{a},{b-1})" for a, b in removals)
        self.ffmpeg("-f", "lavfi", "-i", f"aevalsrc='0.5*sin(2*PI*(440+1360*({excluded}))*t)':s=48000:d=40",
                    audio)

        rows = {}
        lines = [HEAD, "!content-cut START 0 0"]
        span_starts = [0, *(b for _, b in removals)]
        span_ends = [*(a for a, _ in removals), 40 * rate]
        outgoing = 0
        camera = cameras[0]
        for i, (start, end) in enumerate(zip(span_starts, span_ends)):
            if i:
                lines += [f"!content-cut {span_ends[i-1]/rate:.12f} {start/rate:.12f} 20"]
            output_start = outgoing - (blend if i else 0)
            first = (0, *seams)[i]
            last = (*seams, 796)[i]
            boundaries = [start]
            for frame in switches:
                if first < frame < last:
                    boundaries.append(start + round(Fraction(frame * 1001 * rate, 24000)) - output_start)
            boundaries.append(end)
            for j, (left, right) in enumerate(zip(boundaries, boundaries[1:])):
                frame = first if not j else round(Fraction((left-start+output_start) * 24000, rate*1001))
                next_camera = cameras[sum(s <= frame for s in switches)]
                if not rows or next_camera != camera:
                    lines.append(f"!camera {next_camera}")
                    camera = next_camera
                lines.append(f"$segmentmain/{len(rows)}")
                rows[str(len(rows))] = {"start": left/rate, "end": right/rate, "text": "",
                                        "speaker": camera, "editor_source_samples": [left, right]}
            outgoing = output_start + end - start
        lines.append("!content-cut 40 END 0")
        self.assertEqual(len(rows), 15)
        transcript = self.path / "PIAB Transcript.json"
        transcript.write_text(json.dumps(rows), encoding="utf-8")
        config = self.path / "segments.json"
        config.write_text(json.dumps({"main": {
            "audio_file": str(audio), "transcript_file": str(transcript),
            "video_files": video_files, "audio_offset": 0,
        }}), encoding="utf-8")
        load_segments_overlay(config)
        self.addCleanup(clear_segments_overlay)
        dsl = self.path / "Edited Interview.dsl"
        dsl.write_text("\n".join(lines), encoding="utf-8")
        plan = _plan(dsl.read_text(encoding="utf-8"))
        self.assertEqual((plan.samples, plan.frames), (1591632, 796))
        self.assertEqual([shot.first_frame for shot in plan.shots], sorted({0, *seams, *switches}))
        result = self.cli(dsl, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        output = self.path / "output.mp4"
        rgb = self.ffmpeg("-i", output, "-map", "0:v", "-vf", "scale=1:1",
                          "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
        self.assertEqual(len(rgb), 796 * 3)
        for frame, (r, g, b) in enumerate(zip(rgb[0::3], rgb[1::3], rgb[2::3])):
            expected = colors[cameras[sum(change <= frame for change in switches)]]
            channel_mask = (r > 140, g > 140, b > 140)
            self.assertEqual(channel_mask, {"red": (True, False, False), "blue": (False, False, True),
                                            "white": (True, True, True)}[expected], f"frame {frame}")

        decoded = array.array("h", self.ffmpeg("-i", output, "-map", "0:a", "-f", "s16le", "-"))
        # Check the neighborhood of each join against the master tone and also
        # reject the removed 1800 Hz tone and 100 Hz camera scratch track.
        for span in plan.spans[1:]:
            pos = span.output_start
            window = decoded[pos-2400:pos+4800]
            def amplitude(freq):
                step = 2 * math.pi * freq / rate
                cosine = sum(sample * math.cos(j*step) for j, sample in enumerate(window))
                sine = sum(sample * math.sin(j*step) for j, sample in enumerate(window))
                return 2 * math.hypot(cosine, sine) / len(window)
            self.assertGreater(amplitude(440), 3000)
            self.assertLess(amplitude(1800), 300)
            self.assertLess(amplitude(100), 300)

        # A continuous export has the same row contract but no content markers.
        switches = (85, 181, 354, 454, 543, 617, 788, 888)
        cuts = [0, *(round(Fraction(frame * 1001 * rate, 24000)) for frame in switches), 40 * rate]
        rows = {}
        lines = [HEAD]
        for i, (start, end) in enumerate(zip(cuts, cuts[1:])):
            camera = ("speaker_1", "speaker_0", "wide")[i % 3]
            rows[str(i)] = {"start": start/rate, "end": end/rate, "speaker": camera,
                            "editor_source_samples": [start, end]}
            lines += [f"!camera {camera}", f"$segmentmain/{i}"]
        transcript.write_text(json.dumps(rows), encoding="utf-8")
        continuous = "\n".join(lines)
        plan = _plan(continuous)
        self.assertEqual((plan.samples, plan.frames), (40 * rate, 960))
        self.assertEqual([shot.first_frame for shot in plan.shots], [0, *switches])
        dry = self.cli(continuous, "--dry-run", stdin=True)
        self.assertIn("1 audio spans, 9 shots, 1920000 samples", dry.stdout)
        # The continuous control legitimately displays source deletion markers;
        # validation that it renders uses separate output and doesn't modify the input.
        result = self.cli(continuous, stdin=True, check=False, output_name="continuous.mp4")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        control = self.ffmpeg("-i", self.path / "continuous.mp4", "-map", "0:v",
                             "-vf", "scale=1:1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
        self.assertEqual(len(control), 960 * 3)
        for frame in (0, *switches):
            # At the checked transition frames the media is either in its
            # camera color or a deliberately marked source deletion.
            pixel = tuple(c > 140 for c in control[3*frame:3*frame+3])
            expected = ((False, False, True), (True, False, False), (True, True, True))[
                sum(s <= frame for s in switches) % 3]
            self.assertIn(pixel, (expected, (True, False, True)))

    def test_decoded_100_joins_keep_audio_and_picture_markers_aligned(self):
        marked = {4, 50, 97}
        rate = 48000
        bounds = [(i*4800, i*4800 + 4200) for i in range(101)]
        # A nonzero offset puts the marker 200 ms later in the camera file.
        offset = 9600
        args = "+".join(f"gte(t,{(bounds[i][0]+offset)/rate})*lt(t,{(bounds[i][1]+offset)/rate})"
                        for i in marked)
        video = self.path / "wide.mp4"
        self.ffmpeg("-f", "lavfi", "-i", "color=black:s=64x64:r=30000/1001:d=10.4",
                    "-vf", f"drawbox=color=white:t=fill:enable='{args}'",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", video)
        audio = self.path / "master.wav"
        with wave.open(str(audio), "wb") as out:
            out.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            for i in range(101):
                samples = array.array("h", (int(20000 * math.sin(2 * math.pi * 997 * j/rate))
                                             if i in marked else 0 for j in range(4200)))
                out.writeframes(samples.tobytes() + b"\0" * 1200)
        rows = self.path / "rows.json"
        rows.write_text(json.dumps({str(i): {"start": a/rate, "end": b/rate,
                                            "editor_source_samples": [a, b]}
                                    for i, (a, b) in enumerate(bounds)}), encoding="utf-8")
        cfg = self.path / "segments.json"
        cfg.write_text(json.dumps({"main": {
            "audio_file": str(audio), "transcript_file": str(rows),
            "video_files": {"wide": {"file": str(video), "offset": offset/rate}},
        }}), encoding="utf-8")
        lines = [HEAD, "!content-cut START 0 0", "$segmentmain/0"]
        for i in range(1, len(bounds)):
            # Cover both hard and fractional-ms joins in the same file.
            fade = "5.010416666667" if i % 2 else "0"
            lines += [f"!content-cut {bounds[i-1][1]/rate} {bounds[i][0]/rate} {fade}", f"$segmentmain/{i}"]
        lines += [f"!content-cut {bounds[-1][1]/rate} END 0"]
        text = "\n".join(lines)
        load_segments_overlay(cfg)
        self.addCleanup(clear_segments_overlay)
        plan = _plan(text)
        self.assertEqual(plan.samples, 101*4200 - 50*241)
        result = self.cli(text, "--workers", "4", stdin=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        output = self.path / "output.mp4"
        rgb = self.ffmpeg("-i", output, "-map", "0:v", "-vf", "scale=1:1",
                          "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
        self.assertEqual(len(rgb), plan.frames * 3)
        expected = {frame for i in marked for frame in
                    range(plan.shots[i].first_frame, plan.shots[i].end_frame)}
        self.assertEqual({i for i, value in enumerate(rgb[::3]) if value > 200}, expected)
        pcm = array.array("h", self.ffmpeg("-i", output, "-map", "0:a", "-f", "s16le", "-"))
        for i in marked:
            shot = plan.shots[i]
            audio_start = plan.spans[i].output_start
            picture_start = Fraction(shot.first_frame * 1001 * rate, 24000)
            self.assertLess(abs(picture_start - audio_start), Fraction(1001 * rate, 24000))
            self.assertGreater(max(map(abs, pcm[audio_start+800:audio_start+3200])), 15000)
            self.assertLess(max(map(abs, pcm[audio_start-3000:audio_start-1500])), 1500)
