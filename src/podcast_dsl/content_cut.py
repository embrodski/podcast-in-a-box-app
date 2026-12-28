"""Sample-clock planning for finalized editor timelines. No legacy gap reconstruction."""
from bisect import bisect_left
from dataclasses import dataclass, field
from fractions import Fraction as Q
import json
from math import ceil, floor
from pathlib import Path
import subprocess
import tempfile

from . import commands as c
from .clip_processing import parse_segment_id
from .config import get_segment_config, segment_uses_embedded_audio

FPS = Q(24000, 1001)


def nearest(x):
    return floor(x + Q(1, 2))


def read_rows(config):
    return json.loads(Path(config['transcript_file']).read_text(encoding='utf-8-sig'),
                      parse_float=str)


def uses_editor_timeline(commands):
    if any(isinstance(cmd, c.ContentCutCommand) for cmd in commands):
        return True
    for cmd in commands:
        if isinstance(cmd, c.SegmentCommand):
            try:
                key, row = parse_segment_id(cmd.segment_id)
                return 'editor_source_samples' in read_rows(get_segment_config(key))[row]
            except (KeyError, ValueError, OSError):
                return False
    return False


def fail(cmd, reason):
    raise ValueError(f"Line {getattr(cmd, 'line_number', '?')} "
                     f"({getattr(cmd, 'source_line', cmd)}): {reason}")


def probe(path, kind):
    args = ['ffprobe', '-v', 'error', '-select_streams', kind + ':0',
            '-show_streams', '-of', 'json', str(path)]
    data = json.loads(subprocess.check_output(args))['streams']
    if not data:
        raise ValueError(f"No {kind} stream in {path}")
    return data[0]


def duration(stream):
    if 'duration_ts' in stream:
        return int(stream['duration_ts']) * Q(stream['time_base'])
    return Q(stream['duration'])


@dataclass
class Piece:
    cmd: c.SegmentCommand
    camera: str
    start: int
    end: int


@dataclass
class Span:
    pieces: list = field(default_factory=list)
    before: object = None
    after: object = None
    fade: int = 0
    origin: int = 0
    stop: int = 0
    frame: int = 0

    @property
    def start(self):
        return self.pieces[0].start

    @property
    def end(self):
        return self.pieces[-1].end


@dataclass
class Shot:
    camera: str
    first: int
    stop: int
    source: Q
    low: int
    high: int
    times: list = field(default_factory=list)


def bind(commands, key, rows, rate):
    spans = [Span()]
    camera = 'wide'
    overlays = []
    opening = before = after = 0
    ended = False
    for cmd in commands:
        span = spans[-1]
        if ended:
            fail(cmd, "END must be last")
        if span.before and not span.pieces and not isinstance(cmd, (c.CameraCommand,c.SegmentCommand,c.AudioCommand)):
            fail(cmd, "Expected the retained clip after content cut, with optional camera or overlay")
        if isinstance(cmd, c.CameraCommand):
            camera = cmd.camera_name
        elif isinstance(cmd, c.CutCommand):
            before, after = [nearest(Q(str(v))*rate/1000) for v in (cmd.before_ms, cmd.after_ms)]
        elif isinstance(cmd, c.OpeningPrerollCommand):
            opening = nearest(Q(str(cmd.preroll_ms))*rate/1000)
        elif isinstance(cmd, c.AudioCommand):
            overlays.append((span, len(span.pieces), cmd))
        elif isinstance(cmd, c.ContentCutCommand):
            if cmd.outgoing is None:
                if span.before or span.pieces:
                    fail(cmd, "START must precede the first clip exactly once")
                span.before = cmd
            else:
                if not span.pieces:
                    fail(cmd, "Missing preceding media or duplicate cut")
                span.after = cmd
                if cmd.incoming is None:
                    ended = True
                else:
                    spans.append(Span(before=cmd))
        elif isinstance(cmd, c.SegmentCommand):
            seg, rid = parse_segment_id(cmd.segment_id)
            if seg != key or rid not in rows:
                fail(cmd, f"Expected a known row of segment {key}")
            row = rows[rid]
            start, end = [nearest(Q(str(row[k]))*rate) for k in ('start','end')]
            if 'editor_source_samples' in row:
                exact = row['editor_source_samples']
                if isinstance(exact, dict):
                    exact = [exact.get('start'), exact.get('end')]
                if (not isinstance(exact, list) or len(exact) != 2 or
                        any(type(v) is not int for v in exact) or
                        max(abs(start-exact[0]), abs(end-exact[1])) > 1):
                    fail(cmd, f"Inconsistent editor_source_samples {exact}")
                start, end = exact
            if end <= start or start < 0:
                fail(cmd, "Invalid row bounds")
            left, right = getattr(cmd, 'slice_tokens', (str(cmd.slice_start), str(cmd.slice_end)))
            if cmd.slice_end is not None:
                end = (end if cmd.slice_end < 0 else start) + nearest(Q(right)*rate)
            if cmd.slice_start is not None:
                start += nearest(Q(left)*rate)
            if not spans[0].pieces and not span.before:
                start = max(0, start - (opening or before))
            span.pieces.append(Piece(cmd, camera, start, end))
        else:
            fail(cmd, "Unsupported operation on finalized timeline (conflicting join or effect)")
    if not spans[-1].pieces:
        fail(spans[-1].before, "Missing following media or empty program")
    if not spans[-1].after:
        spans[-1].pieces[-1].end += after
    for i, span in enumerate(spans):
        for cut, piece, side, value, bound, neighbor in (
            (span.before, span.pieces[0], 'start', 'incoming', 'slice_start', i-1),
            (span.after, span.pieces[-1], 'end', 'outgoing', 'slice_end', i+1)
        ):
            if cut is None:
                continue
            sample = nearest(getattr(cut, value)*rate)
            if getattr(piece.cmd, bound) is not None and abs(getattr(piece, side)-sample) > 1:
                other = 'edge'
                if 0 <= neighbor < len(spans):
                    other = spans[neighbor].pieces[-1 if side=='start' else 0].cmd.segment_id
                fail(cut, f"{piece.cmd.segment_id} / {other}: {side} slice conflicts with sample {sample}")
            setattr(piece, side, sample)
        if i:
            prev = spans[i-1]
            if prev.end >= span.start:
                fail(span.before, f"{prev.pieces[-1].cmd.segment_id} / {span.pieces[0].cmd.segment_id}: empty deletion")
            span.fade = nearest(span.before.fade_ms*rate/1000)
        for j, p in enumerate(span.pieces):
            if p.start < 0 or p.end <= p.start:
                fail(span.before or span.after or p.cmd, f"{p.cmd.segment_id}: empty or reversed retained interval")
            if j and p.start != span.pieces[j-1].end:
                fail(p.cmd, "Rows must be contiguous within a span. Use !content-cut for gaps")
        required = span.fade + (nearest(span.after.fade_ms*rate/1000) if span.after else 0)
        if required > span.end-span.start:
            fail(span.after or span.before, f"{span.pieces[0].cmd.segment_id}: blends require {required} samples, available {span.end-span.start}")
        b = spans[i-1].stop if i else 0
        span.origin = b-span.fade
        span.stop = span.origin + span.end-span.start
        scale = FPS/rate
        span.frame = min(ceil(b*scale), max(ceil(span.origin*scale),
                         nearest((b-Q(span.fade,2))*scale)))
    timed = []
    for span, index, cmd in overlays:
        if not Path(cmd.audio_file).is_file() or cmd.speed <= 0:
            fail(cmd, "Invalid overlay path or speed")
        probe(cmd.audio_file,'a')
        at = span.origin + span.pieces[index].start-span.start if index < len(span.pieces) else span.stop
        timed.append((at, cmd))
    return spans, timed


def pictures(spans, rate, config):
    shots, streams = [], {}
    total = ceil(spans[-1].stop*FPS/rate)
    for i, span in enumerate(spans):
        stop = spans[i+1].frame if i+1 < len(spans) else total
        starts = [span.pieces[0]]
        for p in span.pieces[1:]:
            if p.camera != starts[-1].camera:
                starts.append(p)
        frames = [span.frame] + [nearest((span.origin+p.start-span.start)*FPS/rate)
                                 for p in starts[1:]] + [stop]
        for j, p in enumerate(starts):
            first, last = frames[j:j+2]
            if last <= first:
                fail(p.cmd, f"Non-increasing picture frames {first}..{last}")
            cam = config['video_files'].get(p.camera)
            if not cam:
                fail(p.cmd, f"Unknown camera {p.camera}")
            if p.camera not in streams:
                streams[p.camera] = probe(cam['file'], 'v')
            stream = streams[p.camera]
            fps = Q(stream['r_frame_rate'])
            # vMix can round the final packet duration by a clock tick. Bound
            # disagreement in frames over the entire file, not in fps.
            drift = abs(fps-Q(stream['avg_frame_rate']))*duration(stream)
            if fps <= 0 or Q(stream.get('start_time','0')):
                fail(p.cmd, "Expected a zero-start camera with a known frame rate")
            if drift > Q(1,10):
                stream['variable'] = True
            offset = Q(str(cam.get('offset',0)))
            low = Q(p.start,rate)+offset
            high = Q(starts[j+1].start if j+1<len(starts) else span.end,rate)+offset
            if (low < 0 or high > duration(stream)+max(Q(1,rate),Q(stream['time_base']))
                    or (not stream.get('variable') and ceil(low*fps)>=ceil(high*fps))):
                fail(p.cmd, f"No valid camera coverage for {p.camera} at {float(low)}..{float(high)}")
            source = Q(span.start-span.origin,rate)+offset
            if stream.get('variable'):
                # vMix may skip a frame or change cadence. Use presentation
                # timestamps inside this retained interval, never frame counts.
                interval = f"{max(0,float(low)-1):.9f}%{float(high)+1:.9f}"
                pts = subprocess.check_output([
                    'ffprobe','-v','error','-select_streams','v:0','-read_intervals',interval,
                    '-show_entries','packet=pts','-of','csv=p=0',cam['file']], text=True)
                tick = Q(stream['time_base'])
                times = sorted(int(line.split(',')[0])*tick for line in pts.splitlines() if line.strip())
                times = [t for t in times if low <= t < high]
                if not times:
                    fail(p.cmd, "No retained presentation timestamp")
                shots.append(Shot(p.camera,first,last,source,0,len(times)-1,times))
            else:
                shots.append(Shot(p.camera, first, last, source, ceil(low*fps), ceil(high*fps)-1))
    return shots, streams

def ff(*args):
    return ['ffmpeg','-nostdin','-v','error','-xerror','-n',*map(str,args)]


def blend(left, right):
    import numpy as np
    weight = np.linspace(0,1,len(left),dtype='f',endpoint=False)[:,None]
    return left*(1-weight) + right*weight


def assemble(folder, audio, stream, spans, shift, overlays):
    import numpy as np
    raw = folder/'source.f32'
    subprocess.run(ff('-i',audio,'-map','0:a:0','-f','f32le',raw),check=True)
    channels = int(stream['channels'])
    rate = int(stream['sample_rate'])
    mixed = folder/'master.f32'
    with raw.open('rb') as f, mixed.open('xb') as dest:
        src = np.memmap(f, dtype='<f4', mode='r').reshape(-1,channels)
        if spans[-1].end+shift > len(src):
            raise ValueError("Decoded master is shorter than planned")
        for i, s in enumerate(spans):
            a,b = s.start+shift,s.end+shift
            if s.fade:
                prev = spans[i-1].end+shift
                blend(src[prev-s.fade:prev],src[a:a+s.fade]).tofile(dest)
            tail = spans[i+1].fade if i+1<len(spans) else 0
            src[a+s.fade:b-tail].tofile(dest)
        del src
    if mixed.stat().st_size != spans[-1].stop*channels*4:
        raise ValueError("Incorrect master sample count")
    args = ['-f','f32le','-ar',rate,'-ac',channels,'-i',mixed]
    if overlays:
        master_args = args.copy()
        filters = []
        for i,(at,cmd) in enumerate(overlays,1):
            args.extend(['-i',cmd.audio_file])
            filters.append(f'[{i}:a]aresample={rate},asetrate={rate}*{cmd.speed},aresample={rate},volume={cmd.volume},adelay={at}S:all=1[o{i}]')
        filters.append('[0:a]'+''.join(f'[o{i+1}]' for i in range(len(overlays)))+
                       f'amix=inputs={len(overlays)+1}:normalize=0:duration=first[m]')
        result = folder/'overlay.f32'
        subprocess.run(ff(*args,'-filter_complex',';'.join(filters),'-map','[m]','-ac',channels,'-f','f32le',result),check=True)
        args = master_args[:-1] + [result]
    return args


def send_shot(pipe, shot, stream, path, size):
    """Seek just before the first required picture and select on the output clock."""
    fps = Q(stream['r_frame_rate'])

    def index(n):
        target = shot.source+n/FPS
        if shot.times:
            i = min(shot.high, bisect_left(shot.times, target))
            if i and target-shot.times[i-1] < shot.times[i]-target:
                i -= 1
            return i
        return max(shot.low, min(shot.high, nearest(target*fps)))

    first = index(shot.first)
    last = index(shot.stop-1)
    seek = max(0, float(shot.times[first])-1e-6 if shot.times else float((first-Q(1,4))/fps))
    width,height = size
    cmd = ff('-ss',f'{seek:.12f}','-i',path,'-map','0:v:0','-frames:v',last-first+1,
             '-vf',f'scale={width}:{height}:flags=lanczos','-pix_fmt','yuv420p',
             '-fps_mode','passthrough','-f','rawvideo','pipe:1')
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as decoder:
        cursor = first-1
        count = width*height*3//2
        for n in range(shot.first,shot.stop):
            goal = index(n)
            while cursor < goal:
                data = decoder.stdout.read(count)
                if len(data)!=count:
                    raise ValueError(f"Missing frame {goal} from {path}")
                cursor += 1
            pipe.write(data)
        if decoder.wait():
            raise ValueError(f"Failed decoding {path}")


def verify_embedded(config, streams, ref, spans, rate):
    """Reject divergent camera scratch tracks before using one continuous reference."""
    import numpy as np
    cams = config['video_files']
    for name in streams:
        cam = cams[name]
        if cam is ref:
            continue
        if int(probe(cam['file'], 'a')['sample_rate']) != rate:
            raise ValueError(f"Embedded rate mismatch on {name}")
        used = [s for s in spans if any(p.camera == name for p in s.pieces)]
        for part, s in enumerate((used[0], used[len(used)//2], used[-1])):
            piece = next(p for p in s.pieces if p.camera == name)
            size = min(rate, piece.end-piece.start)
            def block(entry):
                pos = piece.start + (piece.end-piece.start-size)*part//2
                pos += nearest(Q(str(entry.get('offset',0)))*rate)
                pcm = subprocess.check_output(ff('-ss', f'{pos/rate:.12f}', '-i', entry['file'],
                    '-map','0:a:0','-af',f'atrim=end_sample={size}','-f','f32le','-ac',1,'-'))
                return np.frombuffer(pcm, '<f4')
            x,y = block(ref),block(cam)
            if (len(x)!=size or len(y)!=size or
                    np.linalg.norm(x-y) > max(.001, .05*np.linalg.norm(x))):
                raise ValueError(f"Embedded audio on {name} differs from reference. Supply the aligned WAV.")


def render_editor(commands, output, dry_run):
    try:
        clip = next((x for x in commands if isinstance(x,c.SegmentCommand)),None)
        if not clip:
            fail(commands[0], "Empty program")
        key,_ = parse_segment_id(clip.segment_id)
        config = get_segment_config(key)
        audio = config['audio_file']
        offset = config.get('audio_offset',0)
        embedded = segment_uses_embedded_audio(config)
        if embedded:
            # Use one reference for the entire program, never restart at camera switches.
            cams = config['video_files']
            if not cams:
                fail(clip, 'Missing camera configuration')
            ref = cams.get('wide',next(iter(cams.values())))
            audio,offset = ref['file'],ref.get('offset',0)
        stream = probe(audio,'a')
        if Q(stream.get('start_time','0')):
            raise ValueError("Audio must start at zero")
        rate = int(stream['sample_rate'])
        shift = nearest(Q(str(offset))*rate)
        spans, overlays = bind(commands,key,read_rows(config),rate)
        for s in spans:
            if s.start+shift < 0 or s.end+shift > nearest(duration(stream)*rate):
                fail(s.before or s.after or s.pieces[0].cmd, "Outside master audio bounds")
        shots, streams = pictures(spans,rate,config)
        if embedded:
            verify_embedded(config, streams, ref, spans, rate)
        samples = spans[-1].stop
        print(f"TOTAL DURATION: {samples/rate:.9f}s")
        print(f"Audio samples: {samples}; picture frames: {shots[-1].stop}")
        print("Seams:", [s.frame for s in spans[1:]])
        print("Camera changes:", [s.first for prev,s in zip(shots,shots[1:]) if prev.camera!=s.camera])
        if dry_run:
            return
        dest = Path(output)
        if dest.exists():
            raise FileExistsError(f"Choose a new output: {dest}")
        dest.parent.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            folder = Path(tmp)
            args = assemble(folder,audio,stream,spans,shift,overlays)
            size = max((s['width'],s['height']) for s in streams.values())
            staged = folder/'result.mp4'
            cmd = ff('-f','rawvideo','-pix_fmt','yuv420p','-s',f'{size[0]}x{size[1]}',
                     '-framerate',FPS,'-i','pipe:0',*args,'-map','0:v','-map','1:a',
                     '-c:v','libx264','-preset','veryfast','-crf',17,'-c:a','aac',
                     '-b:a','256k','-movie_timescale',rate,'-movflags','+faststart',staged)
            with subprocess.Popen(cmd,stdin=subprocess.PIPE) as encoder:
                with encoder.stdin:
                    for shot in shots:
                        send_shot(encoder.stdin,shot,streams[shot.camera],
                                  config['video_files'][shot.camera]['file'],size)
                if encoder.wait():
                    raise ValueError("Encoding failed")
            sound = probe(staged,'a')
            picture = probe(staged,'v')
            if (int(picture['nb_frames']) != shots[-1].stop or Q(picture['avg_frame_rate']) != FPS
                    or int(sound['sample_rate']) != rate or abs(duration(sound)*rate-samples)>1):
                raise ValueError("Output failed frame or audio timing verification")
            staged.rename(dest)
    except (OSError,subprocess.CalledProcessError,KeyError,IndexError,ZeroDivisionError,TypeError,OverflowError) as exc:
        raise ValueError(f"Editor timeline failed: {exc}") from exc
