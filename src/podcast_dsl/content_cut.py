"""Bind transcript-editor DSL to one sample clock and one output frame grid."""

import json
import re
import subprocess
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import ceil, floor
from pathlib import Path

from .commands import (
    AudioCommand, CameraCommand, ContentCutCommand, CutCommand, DSLCommand,
    OpeningPrerollCommand, PauseFlagCommand, SegmentCommand, VolumeCommand,
)
from .config import get_segment_config, segment_uses_embedded_audio

FPS = Fraction(24000, 1001)


class ContentCutError(ValueError):
    """The editor export cannot be rendered as supplied."""


def _error(command: DSLCommand, message: str) -> ContentCutError:
    line = f"line {command.line_number}: " if command.line_number is not None else ""
    return ContentCutError(f"{line}{message}")


def nearest(value: Fraction) -> int:
    return floor(value + Fraction(1, 2))


def _rational(value) -> Fraction:
    return Fraction(str(value))


def _probe_stream(path: str, stream: str) -> tuple[dict, dict]:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", stream, "-show_streams",
         "-show_format", "-of", "json", path],
        capture_output=True, encoding="utf-8", errors="replace",
    )
    if result.returncode:
        raise ContentCutError(f"Cannot probe {path}: {result.stderr.strip()}")
    data = json.loads(result.stdout)
    if not data.get("streams"):
        raise ContentCutError(f"No {stream} stream in {path}")
    return data["streams"][0], data.get("format", {})


def _duration(stream: dict, container: dict) -> Fraction:
    if stream.get("duration_ts") not in (None, "N/A"):
        return int(stream["duration_ts"]) * _rational(stream["time_base"])
    return _rational(stream.get("duration") or container.get("duration"))


def _transcript(config: dict) -> dict:
    with open(config["transcript_file"], encoding="utf-8-sig") as file:
        return json.load(file, parse_float=Decimal)


def _segment(command: SegmentCommand) -> tuple[str, str]:
    match = re.fullmatch(r"segment([^/\s]+)/([^/\s]+)", command.segment_id)
    if not match:
        raise _error(command, f"invalid clip ID ${command.segment_id}")
    return match[1], match[2]


def is_editor_export(commands: list[DSLCommand]) -> bool:
    if any(isinstance(command, ContentCutCommand) for command in commands):
        return True
    # Continuous editor exports omit the content markers; the exact-sample
    # rows distinguish them from legacy DSL, including legacy zero-padding DSL.
    if not any(isinstance(c, OpeningPrerollCommand) and c.preroll_ms == 0 for c in commands):
        return False
    first = next((c for c in commands if isinstance(c, SegmentCommand)), None)
    if first is None:
        return False
    try:
        segment, row = _segment(first)
        return "editor_source_samples" in _transcript(get_segment_config(segment))[row]
    except (OSError, KeyError, TypeError, ValueError):
        return False  # Legacy renderer retains its own input diagnostics.


@dataclass(frozen=True)
class Camera:
    file: str
    offset: Fraction
    width: int
    height: int
    start: Fraction
    end: Fraction
    fps: Fraction
    time_base: Fraction


@dataclass
class _Clip:
    command: SegmentCommand
    camera: str
    start: int
    end: int
    pad_before: int
    pad_after: int


@dataclass(frozen=True)
class AudioSpan:
    start: int
    end: int
    output_start: int
    fade_in: int
    fade_out: int


@dataclass(frozen=True)
class Shot:
    camera: str
    first_frame: int
    end_frame: int
    source_zero: Fraction  # source timestamp corresponding to first_frame
    source_min: Fraction
    source_max: Fraction
    clip: str


@dataclass(frozen=True)
class ContentPlan:
    audio_file: str
    rate: int
    channels: int
    channel_layout: str | None
    audio_offset: int
    spans: list[AudioSpan]
    cameras: dict[str, Camera]
    shots: list[Shot]
    overlays: list[tuple[int, AudioCommand]]
    samples: int
    frames: int


def _load_camera(config: dict, key: str) -> Camera:
    entry = config["video_files"][key]
    stream, container = _probe_stream(entry["file"], "v:0")
    start = _rational(stream.get("start_time", 0)) - _rational(container.get("start_time", 0))
    return Camera(
        entry["file"], _rational(entry.get("offset", 0)), int(stream["width"]),
        int(stream["height"]), start, start + _duration(stream, container),
        _rational(stream.get("r_frame_rate", "0")), _rational(stream["time_base"]),
    )


def _clip_bounds(command: SegmentCommand, row: dict, rate: int) -> tuple[int, int]:
    source_start, source_end = _rational(row["start"]) * rate, _rational(row["end"]) * rate
    start, end = nearest(source_start), nearest(source_end)
    if "editor_source_samples" in row:
        samples = row["editor_source_samples"]
        if (not isinstance(samples, list) or len(samples) != 2
                or any(type(sample) is not int for sample in samples)):
            raise _error(command, "editor_source_samples must be two integer sample indices")
        start, end = samples
        if abs(source_start - start) > 1 or abs(source_end - end) > 1:
            raise _error(command, f"row times disagree with editor_source_samples {samples}")
        source_start, source_end = Fraction(start), Fraction(end)
    if start < 0 or end <= start:
        raise _error(command, f"invalid source row bounds for ${command.segment_id}")
    tokens = getattr(command, "slice_tokens", (command.slice_start, command.slice_end))
    if tokens[0] not in ("", None):
        sliced_start = nearest(source_start + _rational(tokens[0]) * rate)
    else:
        sliced_start = start
    if tokens[1] not in ("", None):
        offset = _rational(tokens[1])
        sliced_end = nearest((source_end if offset < 0 else source_start) + offset * rate)
    else:
        sliced_end = end
    return sliced_start, sliced_end


def _cut_error(cut: ContentCutCommand, clips: list[_Clip], pos: int, reason: str) -> ContentCutError:
    left = f"${clips[pos-1].command.segment_id}" if pos else "start of program"
    right = f"${clips[pos].command.segment_id}" if pos < len(clips) else "end of program"
    outgoing = "START" if cut.outgoing is None else cut.outgoing
    incoming = "END" if cut.incoming is None else cut.incoming
    return _error(cut, f"!content-cut {outgoing} {incoming} {cut.fade_ms} between "
                  f"{left} and {right}: {reason}")


def build_content_plan(commands: list[DSLCommand], *, dsl_text: str | None = None) -> ContentPlan:
    first = next((c for c in commands if isinstance(c, SegmentCommand)), None)
    if first is None:
        marker = next((c for c in commands if isinstance(c, ContentCutCommand)), None)
        if marker is not None:
            raise _error(marker, "!content-cut has no retained media clips")
        raise ContentCutError("No retained media clips")
    try:
        return _build_plan(commands, first, dsl_text)
    except ContentCutError:
        raise
    except (OSError, KeyError, ValueError, TypeError, ArithmeticError) as exc:
        raise _error(first, f"cannot build plan for ${first.segment_id}: {exc}") from exc


def _build_plan(commands: list[DSLCommand], first: SegmentCommand, dsl_text: str | None) -> ContentPlan:
    segment, _ = _segment(first)
    config = get_segment_config(segment)
    audio_file = config["audio_file"]
    if segment_uses_embedded_audio(config, dsl_text=dsl_text):
        raise _error(first, "transcript-editor cuts require an external master WAV; embedded mode is unsupported")
    if config.get("enable_color_match"):
        raise _error(first, "transcript-editor cuts do not support automatic color matching")
    audio, container = _probe_stream(audio_file, "a:0")
    if "wav" not in container.get("format_name", "").split(","):
        raise _error(first, f"expected a master WAV: {audio_file}")
    rate, channels = int(audio["sample_rate"]), int(audio["channels"])
    audio_offset = nearest(_rational(config.get("audio_offset", 0)) * rate)
    audio_end = nearest(_duration(audio, container) * rate) - audio_offset
    rows = _transcript(config)

    clips: list[_Clip] = []
    cuts: dict[int, ContentCutCommand] = {}
    overlays: list[tuple[int, AudioCommand]] = []
    cameras: dict[str, Camera] = {}
    camera = "wide"
    before = after = nearest(Fraction(rate, 20))
    opening = None
    for command in commands:
        if isinstance(command, CameraCommand):
            camera = command.camera_name
        elif isinstance(command, CutCommand):
            before, after = (nearest(_rational(value) * rate / 1000)
                             for value in (command.before_ms, command.after_ms))
            if min(before, after) < 0:
                raise _error(command, "cut padding must not be negative")
        elif isinstance(command, OpeningPrerollCommand):
            opening = nearest(_rational(command.preroll_ms) * rate / 1000)
        elif isinstance(command, ContentCutCommand):
            if len(clips) in cuts:
                previous = cuts[len(clips)]
                raise _error(command, f"duplicate !content-cut at the same boundary as line {previous.line_number}")
            cuts[len(clips)] = command
        elif isinstance(command, AudioCommand):
            if nearest(_rational(command.speed) * rate) <= 0:
                raise _error(command, f"invalid speed for overlay {command.audio_file}")
            overlays.append((len(clips), command))
        elif isinstance(command, PauseFlagCommand) or (
            isinstance(command, VolumeCommand) and command.volume == 1
        ):
            continue
        elif isinstance(command, SegmentCommand):
            key, row_id = _segment(command)
            if key != segment:
                raise _error(command, f"${command.segment_id} is on a different segment/master than ${first.segment_id}")
            if row_id not in rows:
                raise _error(command, f"missing transcript row for ${command.segment_id}")
            if camera not in config.get("video_files", {}):
                raise _error(command, f"camera {camera!r} is not configured for ${command.segment_id}")
            if camera not in cameras:
                cameras[camera] = _load_camera(config, camera)
            try:
                start, end = _clip_bounds(command, rows[row_id], rate)
            except (TypeError, ValueError, ArithmeticError) as exc:
                if isinstance(exc, ContentCutError):
                    raise
                raise _error(command, f"invalid bounds for ${command.segment_id}: {exc}") from exc
            clips.append(_Clip(command, camera, start, end, before, after))
        else:
            raise _error(command, f"{type(command).__name__} is unsupported in a transcript-editor export "
                         "(black, fades and shorten joins cannot be combined with protected cuts)")

    fades: dict[int, int] = {}
    for pos, cut in cuts.items():
        if ((cut.outgoing is None) != (pos == 0)
                or (cut.incoming is None) != (pos == len(clips))):
            raise _cut_error(cut, clips, pos, "START must precede the first clip, END must follow the "
                             "last clip, and an interior cut must have both neighbors")
        outgoing = None if cut.outgoing is None else nearest(_rational(cut.outgoing) * rate)
        incoming = None if cut.incoming is None else nearest(_rational(cut.incoming) * rate)
        if outgoing is not None and incoming is not None and outgoing >= incoming:
            raise _cut_error(cut, clips, pos, "deletion is empty at the master sample rate")
        for side, sample, clip, explicit in (
            ("OUT", outgoing, clips[pos-1] if pos else None,
             clips[pos-1].command.slice_end if pos else None),
            ("IN", incoming, clips[pos] if pos < len(clips) else None,
             clips[pos].command.slice_start if pos < len(clips) else None),
        ):
            if sample is None:
                continue
            assert clip is not None
            if not max(0, -audio_offset) <= sample <= audio_end:
                raise _cut_error(cut, clips, pos, f"{side} is outside the available master WAV")
            old = clip.end if side == "OUT" else clip.start
            if explicit is not None and abs(old - sample) > 1:
                raise _cut_error(cut, clips, pos,
                                 f"{side} conflicts with the adjacent explicit slice ({old/rate:.12g}s)")
            if side == "OUT":
                clip.end = sample
            else:
                clip.start = sample
        fades[pos] = nearest(_rational(cut.fade_ms) * rate / 1000)

    if 0 not in cuts:
        clip = clips[0]
        clip.start = (max(0, -audio_offset) if opening is None else
                      max(0, -audio_offset, clip.start - max(opening, clip.pad_before)))
    if len(clips) not in cuts:
        clips[-1].end = min(audio_end, clips[-1].end + clips[-1].pad_after)

    span_breaks = [0, *sorted(pos for pos in cuts if 0 < pos < len(clips)), len(clips)]
    spans: list[AudioSpan] = []
    shot_starts: list[tuple[int, int, _Clip]] = []
    clip_times: list[int] = []
    output_end = 0
    for span_i, (left, right) in enumerate(zip(span_breaks, span_breaks[1:])):
        start, end = clips[left].start, clips[right-1].end
        fade_in, fade_out = fades.get(left, 0), fades.get(right, 0)
        for i in range(left, right):
            clip = clips[i]
            if (not max(0, -audio_offset) <= clip.start < clip.end <= audio_end
                    or (i > left and clip.start <= clips[i-1].start)
                    or not start <= clip.start < end or clip.end > end):
                message = f"empty, overlapping deletion, out-of-order or out-of-bounds retained clip ${clip.command.segment_id}"
                for pos in (i, i + 1):
                    if pos in cuts:
                        raise _cut_error(cuts[pos], clips, pos, message)
                raise _error(clip.command, message)
        if end - start < fade_in + fade_out:
            pos = left if fade_in else right
            raise _cut_error(cuts[pos], clips, pos, f"blends require {(fade_in + fade_out)/rate:.6f}s "
                             f"but the retained span has only {(end-start)/rate:.6f}s")
        output_start = output_end - fade_in
        spans.append(AudioSpan(start, end, output_start, fade_in, fade_out))
        seam_frame = (0 if not span_i else
                      min(ceil(output_end * FPS / rate), max(ceil(output_start * FPS / rate),
                          nearest((Fraction(output_end) - Fraction(fade_in, 2)) * FPS / rate))))
        for i in range(left, right):
            clip = clips[i]
            time = output_start + clip.start - start
            clip_times.append(time)
            if i == left or clip.camera != clips[i-1].camera:
                frame = seam_frame if i == left else nearest(time * FPS / rate)
                shot_starts.append((frame, span_i, clip))
        output_end = output_start + end - start

    frames = ceil(output_end * FPS / rate)
    shots: list[Shot] = []
    for i, (frame, span_i, clip) in enumerate(shot_starts):
        next_frame = shot_starts[i+1][0] if i+1 < len(shot_starts) else frames
        if next_frame <= frame:
            raise _error(clip.command, f"non-increasing picture switch or empty picture span "
                         f"at frames {frame}–{next_frame} for ${clip.command.segment_id}")
        source = cameras[clip.camera]
        span = spans[span_i]
        source_zero = frame / FPS + Fraction(span.start - span.output_start, rate) + source.offset
        source_last = source_zero + (next_frame - frame - 1) / FPS
        lo = max(source.start, Fraction(span.start, rate) + source.offset, source_zero - 1)
        hi = min(source.end, Fraction(span.end, rate) + source.offset, source_last + 1)
        if (lo >= hi or source_zero < source.start - 1/FPS or source_last >= source.end + 1/FPS
                or (source.fps and ceil((lo - source.start)*source.fps) >=
                    ceil((hi - source.start)*source.fps))):
            raise _error(clip.command, f"camera {clip.camera!r} has no usable retained picture coverage "
                         f"for ${clip.command.segment_id} at frames {frame}–{next_frame}")
        shots.append(Shot(clip.camera, frame, next_frame, source_zero, lo, hi, clip.command.segment_id))
    return ContentPlan(audio_file, rate, channels, audio.get("channel_layout"), audio_offset, spans,
                       cameras, shots, [(clip_times[i] if i < len(clips) else output_end, c)
                                        for i, c in overlays], output_end, frames)
