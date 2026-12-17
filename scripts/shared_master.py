"""Render and verify one shared audio track for a set of camera angles."""
from __future__ import annotations

import hashlib
import json
import math
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path

import numpy as np

from extract_mp4_audio_wav import extract_mp4_audio_wav
from harness_autocut_common import run_cmd
from harness_episode_lib import FRONT_RE, WIDE_RE
from harness_loudnorm import build_loudnorm_pass2_filter, measure_loudnorm
from harness_overwrite_guard import refuse_overwrite
from multicam_align_trim import _resolve_video_encoder, _video_encoder_args
from shared_sync_analysis import analyze, measure, sample

SR = 48000
FFMPEG = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-n"]


def reference_camera(videos):
    if len(videos) == 1:
        return videos[0]
    for pattern in (WIDE_RE, FRONT_RE):
        choices = [p for p in videos if pattern.search(p.stem)]
        if len(choices) == 1:
            return choices[0]
    raise ValueError("Select one Wide camera or one Front camera for a reading.")


def probe(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True, text=True,
    )
    if result.returncode:
        raise RuntimeError(result.stderr)
    data = json.loads(result.stdout)
    streams = {}
    for stream in data["streams"]:
        stream.setdefault("duration", data["format"].get("duration"))
        streams.setdefault(stream["codec_type"], stream)
    if "audio" not in streams:
        raise ValueError(f"Missing audio for synchronization in {path}")
    return streams


def alignment_filter(plan):
    # An audio event at t in the picture occurs at lag + (1+slope)*t in the WAV.
    samples = round(plan["lag"] * SR)
    chain = ["aresample=48000", "aformat=channel_layouts=mono"]
    if samples > 0:
        chain.append(f"atrim=start_sample={samples}")
    elif samples < 0:
        chain.append(f"adelay={-samples}S:all=1")
    chain.append("asetpts=PTS-STARTPTS")
    if plan["slope"]:
        chain.append(f"atempo={1 + plan['slope']:.12f}")
    return ",".join(chain)


def tail_gain(master, reference, end):
    start = max(0, end - 20)
    levels = []
    for path in (master, reference):
        data = sample(path, start, end - start)
        levels.append(float(np.sqrt(np.mean(data ** 2))) if len(data) else 0)
    if min(levels) < 1e-6:
        return 0
    return max(-30, min(12, 20 * math.log10(levels[0] / levels[1])))


def prepare_audio(master, reference, duration, plan, stage):
    aligned = stage / "aligned.wav"
    target = round(duration * SR)
    run_cmd(FFMPEG + ["-i", str(master), "-vn", "-af", alignment_filter(plan),
                      "-t", str(duration), "-c:a", "pcm_f32le", "-rf64", "auto", str(aligned)])
    available = int(probe(aligned)["audio"]["duration_ts"])
    plan["tail_seconds"] = max(0, target - available) / SR
    if target - available > SR // 20:
        fade = min(3840, available // 2)
        start = (available - fade) / SR
        gain = tail_gain(aligned, reference, available / SR)
        plan["tail_gain_db"] = gain
        joined = stage / "joined.wav"
        chain = (f"[1:a:0]aresample=48000,aformat=channel_layouts=mono,volume={gain}dB[tail];"
                 f"[0:a:0][tail]acrossfade=ns={fade}[mix]")
        run_cmd(FFMPEG + ["-i", str(aligned), "-ss", str(start), "-i", str(reference),
                          "-filter_complex", chain, "-map", "[mix]", "-t", str(duration),
                          "-c:a", "pcm_f32le", "-rf64", "auto", str(joined)])
        if int(probe(joined)["audio"]["duration_ts"]) < target - SR // 20:
            raise ValueError("The reference camera lacks audio for the missing master ending.")
        aligned = joined

    loudness = build_loudnorm_pass2_filter(measure_loudnorm(aligned))
    track = stage / "master.m4a"
    run_cmd(FFMPEG + ["-i", str(aligned), "-af",
                      f"{loudness},aresample=48000,apad=whole_len={target},atrim=end_sample={target}",
                      "-c:a", "aac", "-b:a", "192k", "-movie_timescale", str(SR), str(track)])
    return track


def verify_linear(plan, track, reference, duration, tolerance, directory, master):
    """Check actual tempo-filter output, including inaccuracies introduced by atempo."""
    if not plan["slope"] or plan.get("approved"):
        return
    checks = [measure(reference, track, duration, row["time"])
              for row in plan["verification"] if row["reliable"]]
    plan["rendered_checks"] = checks
    if not checks or any(not row["reliable"] or abs(row["lag"]) > tolerance for row in checks):
        review(plan, reference, master, directory)


def mux(video, track, output, shift, downscale):
    filters = []
    if shift > 0:
        filters.extend([f"trim=start={shift}", "setpts=PTS-STARTPTS"])
    elif shift < 0:
        filters.append(f"tpad=start_duration={-shift}:start_mode=clone")
    if downscale:
        filters.append("scale=1920:-2:flags=lanczos")
    cmd = FFMPEG + ["-i", str(video), "-i", str(track), "-map", "0:v:0", "-map", "1:a:0",
                    "-c:a", "copy", "-movie_timescale", str(SR), "-movflags", "+faststart"]
    if not filters:
        run_cmd(cmd + ["-c:v", "copy", str(output)])
        return
    cmd += ["-vf", ",".join(filters)]
    encoder = _resolve_video_encoder("auto")
    try:
        run_cmd(cmd + _video_encoder_args(encoder, 18) + [str(output)])
    except RuntimeError:
        if encoder == "libx264":
            raise
        output.unlink(missing_ok=True)
        run_cmd(cmd + _video_encoder_args("libx264", 18) + [str(output)])


def audio_digest(path):
    # framehash includes packet timestamps, duration, time base and payload hash.
    result = subprocess.run(
        FFMPEG + ["-i", str(path), "-map", "0:a:0", "-c:a", "copy", "-f", "framehash", "-"],
        capture_output=True,
    )
    if result.returncode or not result.stdout:
        raise RuntimeError(f"Cannot verify audio in {path}: {result.stderr.decode(errors='replace')}")
    return hashlib.sha256(result.stdout).hexdigest()


def review_key(inputs, plan):
    digest = hashlib.sha256()
    for path in inputs:
        digest.update(str(path).encode())
        size = path.stat().st_size
        digest.update(str(size).encode())
        with path.open("rb") as source:
            for part in range(5):
                source.seek(max(0, (size - 65536) * part // 4))
                digest.update(source.read(65536))
    # Bind the decision to the recordings and correction, independent of noisy scores.
    digest.update(f"{plan['lag']:.7f}/{plan['slope']:.10f}".encode())
    return digest.hexdigest()[:20]


def review(plan, reference, other, directory, camera=False):
    """Preview the actual suspect region before any transcription or full render."""
    key = review_key([reference, other], plan)
    folder = directory / "sync-review" / key
    folder.mkdir(parents=True, exist_ok=True)
    decision = folder / "choice.txt"
    if decision.exists():
        choice = decision.read_text(encoding="utf-8-sig").strip()
        if choice in ("aligned", "detected"):
            if choice == "aligned":
                plan.update(lag=0.0, slope=0.0)
            plan["approved"] = choice
            return
    rows = plan["measurements"] + plan["verification"]
    worst = max(rows, key=lambda r: abs(r["lag"] - plan["lag"] - r["time"] * plan["slope"]))
    start = max(0, worst["time"] - 5)
    for name, lag in (("aligned", 0), ("detected", plan["lag"] + plan["slope"] * start)):
        output = folder / f"{name}.mp4"
        if output.exists():
            continue
        picture, sound = (other, reference) if camera else (reference, other)
        offset = -lag if camera else lag
        seek = max(0, start + offset)
        delay = max(0, round((seek - start - offset) * SR))
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            clip = Path(temp) / "preview.mp4"
            run_cmd(FFMPEG + ["-ss", str(start), "-i", str(picture), "-ss", str(seek),
                              "-i", str(sound), "-map", "0:v:0", "-map", "1:a:0",
                              "-af", f"aresample=48000,adelay={delay}S:all=1",
                              "-vf", "scale=-2:540", "-t", "12", "-c:v", "libx264",
                              "-preset", "veryfast", "-c:a", "aac", str(clip)])
            clip.rename(output)
    report = folder / "review.json"
    if not report.exists():
        report.write_text(json.dumps(dict(reference=reference.name, other=other.name, **plan),
                                     indent=2), encoding="utf-8")
    raise ValueError(f"Review sync before transcription: {folder}. Compare aligned.mp4 and "
                     "detected.mp4, save aligned or detected in choice.txt, then retry.")

def file_stamp(path):
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns]


def current(prep):
    if not prep or "shared_sync_files" not in prep:
        return True  # Legacy sessions have no shared-master manifest.
    return all(Path(name).is_file() and file_stamp(Path(name)) == stamp
               for name, stamp in prep["shared_sync_files"].items())


def prepare_shared(master, videos, outputs, wav, directory, *, downscale, allow_overwrite):
    reference = reference_camera(videos)
    report = directory / f"{wav.stem}-sync.json"
    destinations = [*outputs, wav, report]
    if len(set(destinations)) != len(destinations):
        raise ValueError("Video filenames must resolve to distinct prepared files.")
    for path in destinations:
        refuse_overwrite(path, allow_overwrite=allow_overwrite)
    sources = {str(p): file_stamp(p) for p in [master, *videos]}
    metadata = {v: probe(v) for v in videos}
    ref = metadata[reference]
    duration = float(ref["video"]["duration"])
    fps = float(Fraction(ref["video"]["avg_frame_rate"]))
    tolerance = 1 / fps
    native = min(duration, float(ref["audio"]["duration"]))
    shared = min(native, float(probe(master)["audio"]["duration"]))
    plan = analyze(reference, master, shared, tolerance)
    if plan["review"]:
        review(plan, reference, master, directory)

    cameras = {}
    for video in videos:
        if video == reference:
            continue
        common = min(native, float(metadata[video]["audio"]["duration"]))
        angle = analyze(reference, video, common, tolerance, camera=True)
        # Pictures move in whole frames. Check the realizable shift before accepting it.
        video_fps = float(Fraction(metadata[video]["video"]["avg_frame_rate"]))
        angle["lag"] = round(angle["lag"] * video_fps) / video_fps
        errors = [abs(row["lag"] - angle["lag"]) for row in angle["measurements"] if row["reliable"]]
        angle["max_error_ms"] = max(errors, default=0) * 1000
        if max(errors, default=0) > tolerance:
            angle["review"] = True
        if angle["review"]:
            review(angle, reference, video, directory, camera=True)
        cameras[video.name] = angle

    result = dict(video_path=str(reference), lag_ms=plan["lag"] * 1000,
                  tolerance_ms=tolerance * 1000, cameras=cameras, **plan)
    print(f"Shared audio from {reference.name}: {result['lag_ms']:.2f} ms lag, "
          f"{plan['max_error_ms']:.2f} ms max estimated residual", flush=True)
    with tempfile.TemporaryDirectory(dir=wav.parent) as temp:
        stage = Path(temp)
        track = prepare_audio(master, reference, duration, result, stage)
        verify_linear(result, track, reference, shared, tolerance, directory, master)
        if plan["slope"] and not result["slope"]:
            original = stage / "start-aligned"
            original.mkdir()
            result["lag_ms"] = 0
            track = prepare_audio(master, reference, duration, result, original)
        digest = audio_digest(track)
        for video, output in zip(videos, outputs):
            shift = cameras.get(video.name, {}).get("lag", 0)
            resize = downscale and metadata[video]["video"]["width"] > 1920
            staged = stage / output.name
            mux(video, track, staged, shift, resize)
            if audio_digest(staged) != digest:
                raise RuntimeError(f"Audio packet verification failed for {video.name}")
        anchor = stage / outputs[videos.index(reference)].name
        extract_mp4_audio_wav(anchor, stage / wav.name, channels=1)
        if abs(float(probe(stage / wav.name)["audio"]["duration"]) - duration) > 0.025:
            raise RuntimeError("Extracted master duration differs from reference.")
        if any(file_stamp(Path(name)) != stamp for name, stamp in sources.items()):
            raise RuntimeError("Recording changed during preparation. Retry video sync.")
        result["shared_sync_files"] = {
            **sources, **{str(p): file_stamp(stage / p.name) for p in [*outputs, wav]}
        }
        result["packet_sha256"] = digest
        result["verified"] = True
        (stage / report.name).write_text(json.dumps(result, indent=2), encoding="utf-8")
        publish(stage, destinations, allow_overwrite)
    return dict(input_dir=str(wav.parent), temp_dir=str(directory),
                synced=list(map(str, outputs)), prepped_videos=list(map(str, outputs)),
                prepped_audio_wav=str(wav), loudnorm_target_lufs=-14.0,
                sync_reports=[result], sync_report_path=str(report),
                shared_sync_files=result["shared_sync_files"])


def publish(stage, paths, allow_overwrite):
    """Keep the prior complete set available if any staged file cannot be published."""
    installed = []
    backups = {}
    try:
        for path in paths:
            refuse_overwrite(path, allow_overwrite=allow_overwrite)
            if path.exists():
                backups[path] = stage / (path.name + ".old")
                path.replace(backups[path])
            (stage / path.name).rename(path)
            installed.append(path)
    except BaseException:
        for path in reversed(installed):
            path.unlink(missing_ok=True)
        for path, backup in backups.items():
            if backup.exists():
                backup.replace(path)
        raise
