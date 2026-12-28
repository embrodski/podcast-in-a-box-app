"""Render the editor's bound plan without using legacy gap/padding heuristics."""

import os
import subprocess
from array import array
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from math import ceil, floor
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from .content_cut import ContentCutError, ContentPlan, FPS, Shot, _probe_stream, nearest

_BLOCK = 65536
_TICKS = 120_000_000
_FFMPEG = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-n"]


def _run(args: list[str], stage: str) -> None:
    result = subprocess.run([*_FFMPEG, *args], stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
    if result.returncode:
        raise ContentCutError(f"{stage} failed: {result.stderr.strip()}")


def _read_frames(src, count: int, channels: int) -> bytes:
    size = count * channels * 4
    data = src.read(size)
    if len(data) != size:
        raise ContentCutError("The master WAV ended before the planned audio boundary")
    return data


def _transfer(src, dst, count: int, channels: int) -> None:
    while count:
        block = min(count, _BLOCK)
        data = _read_frames(src, block, channels)
        if dst is not None:
            dst.write(data)
        count -= block


def _blend(outgoing, incoming, dst, frames: int, channels: int) -> None:
    """Linear complementary gains, at sample resolution, on retained handles only."""
    for offset in range(0, frames, _BLOCK):
        length = min(frames - offset, _BLOCK)
        left = array("f")
        right = array("f")
        left.frombytes(_read_frames(outgoing, length, channels))
        right.frombytes(_read_frames(incoming, length, channels))
        for i in range(length):
            gain = (offset + i) / (frames - 1) if frames > 1 else 0.5
            for idx in range(i * channels, (i + 1) * channels):
                left[idx] = left[idx] * (1 - gain) + right[idx] * gain
        dst.write(left.tobytes())


def assemble_pcm(plan: ContentPlan, output: Path, work: Path) -> None:
    """Decode the WAV once. Copy retained ranges and blend in bounded memory."""
    last_sample = plan.spans[-1].end + plan.audio_offset
    args = [
        *_FFMPEG, "-i", plan.audio_file, "-map", "0:a:0", "-af",
        f"atrim=end_sample={last_sample}", "-c:a", "pcm_f32le", "-f", "f32le", "pipe:1",
    ]
    with TemporaryFile(dir=work) as errors, TemporaryFile(dir=work) as previous, output.open("xb") as dst:
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=errors) as decoder:
            try:
                pos = 0
                assert decoder.stdout is not None
                for span in plan.spans:
                    start, end = span.start + plan.audio_offset, span.end + plan.audio_offset
                    _transfer(decoder.stdout, None, start - pos, plan.channels)
                    if span.fade_in:
                        previous.seek(0)
                        _blend(previous, decoder.stdout, dst, span.fade_in, plan.channels)
                    _transfer(decoder.stdout, dst, end - start - span.fade_in - span.fade_out, plan.channels)
                    if span.fade_out:
                        previous.seek(0)
                        previous.truncate()
                        _transfer(decoder.stdout, previous, span.fade_out, plan.channels)
                    pos = end
                if decoder.wait():
                    errors.seek(0)
                    raise ContentCutError(f"Master WAV decode failed: {errors.read().decode(errors='replace')}")
            finally:
                if decoder.poll() is None:
                    decoder.kill()
        if dst.tell() != plan.samples * plan.channels * 4:
            raise ContentCutError("Assembled audio does not have the planned number of samples")


def _render_shot(plan: ContentPlan, shot: Shot, path: Path, width: int, height: int) -> None:
    source = plan.cameras[shot.camera]
    frames = shot.end_frame - shot.first_frame
    edge_hold = ceil(FPS / source.fps) + 1 if source.fps > 0 else 2
    # Seek near the requested material, but trim using the original stream clock.
    # fps rounds PTS upward: an output frame uses the preceding retained source
    # picture, or holds the first/last retained picture at a fractional edge.
    # Trim on the native PTS grid before rescaling for the subframe phase shift.
    filters = [
        f"trim=start_pts={ceil(shot.source_min / source.time_base)}:"
        f"end_pts={ceil(shot.source_max / source.time_base)}",
        f"settb=1/{_TICKS}",
        f"setpts=PTS-({nearest(shot.source_zero * _TICKS)})",
        f"fps={FPS.numerator}/{FPS.denominator}:start_time=0:round=up",
        f"tpad=stop_mode=clone:stop={edge_hold}",
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2",
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2",
        "setsar=1",
        "format=yuv420p",
    ]
    description = f"picture for ${shot.clip} ({shot.camera}, output frames {shot.first_frame}–{shot.end_frame})"
    _run([
        "-filter_threads", "1", "-threads", "2", "-copyts", "-start_at_zero",
        "-ss", str(max(0, floor(shot.source_min) - 1)), "-i", source.file,
        "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", ",".join(filters),
        "-frames:v", str(frames), "-fps_mode", "passthrough",
        # All parts must use the same codec settings for stream-copy joining.
        "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "23",
        "-maxrate", "10M", "-bufsize", "16M", "-profile:v", "high", "-bf", "0",
        "-video_track_timescale", str(FPS.numerator), str(path),
    ], description)
    video, _ = _probe_stream(str(path), "v:0")
    if int(video.get("nb_frames", 0)) != frames:
        raise ContentCutError(f"No usable retained source frames or incomplete {description}")


def _mux(plan: ContentPlan, work: Path, parts: list[Path], pcm: Path, output: Path) -> None:
    playlist = work / "pictures.ffconcat"
    playlist.write_text("ffconcat version 1.0\n" + "".join(f"file {part.name}\n" for part in parts),
                        encoding="ascii")
    args = ["-f", "concat", "-safe", "1", "-i", str(playlist),
            "-f", "f32le", "-ar", str(plan.rate), "-ac", str(plan.channels)]
    if plan.channel_layout and plan.channel_layout != "unknown":
        args += ["-channel_layout", plan.channel_layout]
    args += ["-i", str(pcm)]
    filters = []
    labels = ["[1:a]"]
    for i, (start, overlay) in enumerate(plan.overlays, 2):
        args += ["-i", overlay.audio_file]
        play_rate = nearest(Fraction(str(overlay.speed)) * plan.rate)
        filters.append(
            f"[{i}:a:0]aresample={plan.rate},asetrate={play_rate},aresample={plan.rate},"
            f"volume={overlay.volume},adelay={start}S:all=1[o{i}]"
        )
        labels.append(f"[o{i}]")
    if filters:
        filters.append("".join(labels) + f"amix=inputs={len(labels)}:duration=first:normalize=0[a]")
        args += ["-filter_complex", ";".join(filters)]
    # The encoded shots contain no B-frames. Re-clock them by frame count to
    # avoid accumulating the concat demuxer's rounded part durations.
    tick = FPS.denominator
    _run([
        *args, "-map", "0:v:0", "-map", "[a]" if filters else "1:a:0",
        "-c:v", "copy", "-bsf:v", f"setts=pts=N*{tick}:dts=N*{tick}:duration={tick}",
        "-video_track_timescale", str(FPS.numerator), "-movie_timescale", str(plan.rate),
        "-c:a", "aac", "-b:a", "192k", "-ar", str(plan.rate), "-movflags", "+faststart",
        str(output),
    ], "final picture/audio mux")


def render_content_plan(plan: ContentPlan, output_file: str, *, dry_run: bool,
                        workers: int, downscale: bool) -> None:
    print(f"Transcript-editor plan: {len(plan.spans)} audio spans, {len(plan.shots)} shots, "
          f"{plan.samples} samples at {plan.rate} Hz, {plan.frames} frames")
    print(f"TOTAL DURATION: {plan.samples / plan.rate:.9f}s")
    if dry_run:
        return
    output = Path(output_file).resolve()
    if output.exists():
        raise ContentCutError(f"Output already exists: {output}; choose a new output path")
    width = max(camera.width for camera in plan.cameras.values())
    height = max(camera.height for camera in plan.cameras.values())
    if downscale:
        width, height = min(width, 1920), min(height, 1080)
    width, height = width // 2 * 2, height // 2 * 2
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="piab-content-cut-", dir=output.parent) as temp:
        work = Path(temp)
        parts = [work / f"picture-{i:06}.mp4" for i in range(len(plan.shots))]
        pcm, staged = work / "audio.f32", work / "edited.mp4"
        assemble_pcm(plan, pcm, work)
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for _ in pool.map(lambda pair: _render_shot(plan, *pair, width, height), zip(plan.shots, parts)):
                pass
        _mux(plan, work, parts, pcm, staged)
        video, _ = _probe_stream(str(staged), "v:0")
        audio, _ = _probe_stream(str(staged), "a:0")
        if (int(video.get("nb_frames", 0)) != plan.frames
                or Fraction(video["avg_frame_rate"]) != FPS
                or int(audio["sample_rate"]) != plan.rate
                or abs(Fraction(audio["time_base"]) * int(audio["duration_ts"])
                       - Fraction(plan.samples, plan.rate)) > Fraction(2, 1000)):
            raise ContentCutError("Final MP4 streams do not match the planned timing")
        # Publish only a complete file, even if another render takes the name.
        try:
            if os.name == "nt":
                staged.rename(output)  # Windows rename fails if the destination exists.
            else:
                os.link(staged, output)  # Same parent filesystem; fails when the name exists.
        except FileExistsError as exc:
            raise ContentCutError(f"Output already exists: {output}; choose a new output path") from exc
    print(f"Done! Output: {output}")
