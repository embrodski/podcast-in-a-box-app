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
DELIVERY_RATE = 48000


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
    hold: int = 0
    pad: int = 0
    room: int | None = None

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
    head_hold: int = 0
    tail_hold: int = 0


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


def apply_pacing(spans, rate, rows):
    """Verify each requested insertion against the original DSL before moving clocks."""
    pending = {}
    for i, out, incoming, count, pad, room in rows:
        if (any(type(v) is not int for v in (i,out,incoming,count,pad))
                or i in pending or not 0 < i < len(spans) or count not in (1,2)
                or spans[i-1].end != out or spans[i].start != incoming
                or room is not None and (type(room) is not int or room < 0)):
            raise ValueError("Invalid editor pacing instruction")
        pending[i] = count,pad,room
    extra = shift = 0
    for i,span in enumerate(spans):
        span.hold,span.pad,span.room = pending.get(i,(0,0,None))
        span.frame += extra + span.hold//2
        extra += span.hold
        expected = nearest(Q(extra*rate)/FPS)
        if span.pad != expected-shift or (span.pad and span.pad <= span.fade):
            raise ValueError("Editor pacing does not match output frame rate")
        shift = expected
        span.origin += shift
        span.stop += shift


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
            if j==0:
                shots[-1].head_hold=span.hold-span.hold//2
            if j==len(starts)-1 and i+1<len(spans):
                shots[-1].tail_hold=spans[i+1].hold//2
            if shots[-1].head_hold+shots[-1].tail_hold >= last-first:
                fail(p.cmd,"No retained frame available for pacing")
    return shots, streams

def ff(*args):
    return ['ffmpeg','-nostdin','-v','error','-xerror','-n',*map(str,args)]


def blend(left, right):
    import numpy as np
    weight = np.linspace(0,1,len(left),dtype='f',endpoint=False)[:,None]
    return left*(1-weight) + right*weight


def paced_blend(left, right, room, rate):
    """Replace the overlap with separate fades around the extra room samples."""
    import numpy as np
    fade=len(left)
    if not fade:
        return room
    f=min(fade,max(1,rate//100))
    if len(right)!=fade or len(room)<=2*fade:
        raise ValueError("Inconsistent pacing handles")
    return np.concatenate((left[:-f],blend(left[-f:],room[:f]),
                           room[f:len(room)-2*fade+f],
                           blend(room[len(room)-2*fade+f:len(room)-2*fade+2*f],right[:f]),right[f:]))


def write_body(dest, body, head, tail, ramp):
    """Taper retained samples in place on the timeline, outside all overlaps."""
    import numpy as np
    n = min(ramp, len(body) // (int(head) + int(tail))) if head or tail else 0
    if n < 2:
        body.tofile(dest)
        return
    gain = (.5 - .5 * np.cos(np.linspace(0, np.pi, n))).astype('<f4')[:, None]
    if head:
        (body[:n] * gain).tofile(dest)
    body[n if head else 0:len(body)-n if tail else len(body)].tofile(dest)
    if tail:
        (body[-n:] * gain[::-1]).tofile(dest)


def breath_plan(path, spans, rate):
    data = json.loads(Path(path).read_text(encoding='utf8'))
    if (not isinstance(data,dict) or data.get('version') != 1 or data.get('sample_rate') != rate
            or data.get('reduction_db') != 20 or data.get('ramp_ms') != 10
            or not isinstance(data.get('intervals'),list)):
        raise ValueError("Invalid breath reduction settings or master sample rate")
    i = previous = 0
    intervals = []
    for item in data['intervals']:
        if not isinstance(item,dict):
            raise ValueError("Invalid breath reduction entry")
        a,b = item.get('start'),item.get('end')
        if type(a)!=int or type(b)!=int or a<previous or not 2*round(rate/100)<b-a<=rate:
            raise ValueError("Invalid or overlapping breath reduction ranges")
        while i<len(spans) and spans[i].end<=a:
            i+=1
        tail = spans[i+1].fade if i+1<len(spans) else 0
        if i==len(spans) or a<spans[i].start+spans[i].fade or b>spans[i].end-tail:
            raise ValueError("Breath reduction outside retained audio or inside a blend")
        intervals.append((a,b))
        previous = b
    return intervals


def reduce_breaths(src, intervals, shift, rate):
    """Apply -20 dB on a private decoded buffer. Ramp inside each interval."""
    import numpy as np
    n = round(rate/100)
    down = (.55+.45*np.cos(np.linspace(0,np.pi,n))).astype('<f4')[:,None]
    for a,b in intervals:
        chunk = src[a+shift:b+shift]
        chunk[:n] *= down
        chunk[n:-n] *= .1
        chunk[-n:] *= down[::-1]


def assemble(folder, audio, stream, spans, shift, overlays, microfade_samples=0, breaths=()):
    import numpy as np
    raw = folder/'source.f32'
    subprocess.run(ff('-i',audio,'-map','0:a:0','-f','f32le',raw),check=True)
    channels = int(stream['channels'])
    rate = int(stream['sample_rate'])
    mixed = folder/'master.f32'
    with raw.open('rb') as f, mixed.open('xb') as dest:
        src = np.memmap(f, dtype='<f4', mode='c' if breaths else 'r').reshape(-1,channels)
        if spans[-1].end+shift > len(src):
            raise ValueError("Decoded master is shorter than planned")
        if breaths:
            reduce_breaths(src, breaths, shift, rate)
        for i, s in enumerate(spans):
            a,b = s.start+shift,s.end+shift
            if s.pad:
                prev = spans[i-1].end+shift
                count=s.pad+s.fade
                room=(src[s.room+shift:s.room+shift+count] if s.room is not None
                      else np.zeros((count,channels),dtype='<f4'))
                if len(room)!=count:
                    raise ValueError("Pacing room tone outside master audio")
                paced_blend(src[prev-s.fade:prev],src[a:a+s.fade],room,rate).tofile(dest)
            elif s.fade:
                prev = spans[i-1].end+shift
                blend(src[prev-s.fade:prev],src[a:a+s.fade]).tofile(dest)
            tail = spans[i+1].fade if i+1<len(spans) else 0
            write_body(dest, src[a+s.fade:b-tail], i > 0 and not s.fade,
                       i+1 < len(spans) and not tail, microfade_samples)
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


def decoder_runs(shots, reuse):
    """Share decoding only. Each retained shot keeps its own source limits."""
    run = []
    for shot in shots:
        if run:
            prev = run[-1]
            # Source offsets are measured against the same output clock.
            # Their difference includes the skipped interval and any blend.
            if not (reuse and prev.camera == shot.camera and prev.stop == shot.first
                    and not prev.times and not shot.times and prev.high < shot.low
                    and 0 <= shot.source - prev.source <= Q(1, 2)):
                yield run
                run = []
        run.append(shot)
    if run:
        yield run


def send_run(pipe, run, stream, path, size):
    """Seek once and emit only the requested indices of each shot."""
    fps = Q(stream['r_frame_rate'])

    def index(shot, n):
        n=max(shot.first+shot.head_hold,min(n,shot.stop-1-shot.tail_hold))
        target = shot.source+n/FPS
        if shot.times:
            i = min(shot.high, bisect_left(shot.times, target))
            if i and target-shot.times[i-1] < shot.times[i]-target:
                i -= 1
            return i
        return max(shot.low, min(shot.high, nearest(target*fps)))

    first = index(run[0], run[0].first)
    last = index(run[-1], run[-1].stop-1)
    seek = max(0, float(run[0].times[first])-1e-6 if run[0].times else float((first-Q(1,4))/fps))
    width,height = size
    pixel_format = 'yuv444p' if width%2 or height%2 else 'yuv420p'
    fit = (f'scale={width}:{height}:flags=lanczos:force_original_aspect_ratio=decrease,'
           f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1')
    cmd = ff('-ss',f'{seek:.12f}','-i',path,'-map','0:v:0','-frames:v',last-first+1,
             '-vf',fit,'-pix_fmt',pixel_format,
             '-fps_mode','passthrough','-f','rawvideo','pipe:1')
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as decoder:
        cursor = first-1
        count = width*height*3//(2 if pixel_format=='yuv420p' else 1)
        for shot in run:
            for n in range(shot.first,shot.stop):
                goal = index(shot, n)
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
        if config.get('editor_pacing'):
            if overlays or embedded:
                raise ValueError("Pacing requires the external master without overlays")
            apply_pacing(spans,rate,config['editor_pacing'])
        breaths = ()
        if 'editor_breath_file' in config:
            breaths = breath_plan(config['editor_breath_file'],spans,rate)
            print(f"Breath reduction: {len(breaths)} at 20 dB")
        micro_ms = config.get('editor_microfade_ms', 0)
        if micro_ms not in (0, 3):
            raise ValueError("editor_microfade_ms must be 0 or 3")
        micro_samples = nearest(Q(rate * micro_ms, 1000))
        if micro_ms:
            count = sum(s.fade == 0 for s in spans[1:])
            print(f"Microfades: {count} joins at 3 ms")
        for s in spans:
            if s.start+shift < 0 or s.end+shift > nearest(duration(stream)*rate):
                fail(s.before or s.after or s.pieces[0].cmd, "Outside master audio bounds")
        shots, streams = pictures(spans,rate,config)
        size = config.get('editor_output_size')
        if size is None:
            size = max((s['width'],s['height']) for s in streams.values())
        elif not (isinstance(size,list) and len(size)==2 and
                  all(type(n) is int and 0<n<=16384 for n in size)):
            raise ValueError("Invalid editor output dimensions")
        print(f"Picture size: {size[0]}x{size[1]}")
        reuse = config.get('editor_reuse_decoder', True)
        if not isinstance(reuse, bool):
            raise ValueError("editor_reuse_decoder must be true or false")
        runs = list(decoder_runs(shots, reuse))
        print(f"Video decoders: {len(runs)} for {len(shots)} shots")
        if embedded:
            verify_embedded(config, streams, ref, spans, rate)
        samples = spans[-1].stop
        delivered = nearest(Q(samples * DELIVERY_RATE, rate))
        print(f"Delivery audio: {delivered} samples at {DELIVERY_RATE} Hz")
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
            args = assemble(folder,audio,stream,spans,shift,overlays,micro_samples,breaths)
            # Resample the complete mix once, after all source-clock edits.
            if rate != DELIVERY_RATE:
                args += ['-af',f'aresample={DELIVERY_RATE},apad=whole_len={delivered},atrim=end_sample={delivered}']
            staged = folder/'result.mp4'
            pixel_format = 'yuv444p' if size[0]%2 or size[1]%2 else 'yuv420p'
            cmd = ff('-f','rawvideo','-pix_fmt',pixel_format,'-s',f'{size[0]}x{size[1]}',
                     '-framerate',FPS,'-i','pipe:0',*args,'-map','0:v','-map','1:a',
                     '-c:v','libx264','-preset','veryfast','-crf',17,'-c:a','aac',
                     '-ar',DELIVERY_RATE,'-b:a','256k','-movie_timescale',DELIVERY_RATE,'-movflags','+faststart',staged)
            with subprocess.Popen(cmd,stdin=subprocess.PIPE) as encoder:
                with encoder.stdin:
                    for run in runs:
                        camera = run[0].camera
                        send_run(encoder.stdin,run,streams[camera],
                                 config['video_files'][camera]['file'],size)
                if encoder.wait():
                    raise ValueError("Encoding failed")
            sound = probe(staged,'a')
            picture = probe(staged,'v')
            if (int(picture['nb_frames']) != shots[-1].stop or Q(picture['avg_frame_rate']) != FPS
                    or int(sound['sample_rate']) != DELIVERY_RATE or abs(duration(sound)*DELIVERY_RATE-delivered)>1):
                raise ValueError("Output failed frame or audio timing verification")
            staged.rename(dest)
    except (OSError,subprocess.CalledProcessError,KeyError,IndexError,ZeroDivisionError,TypeError,OverflowError) as exc:
        raise ValueError(f"Editor timeline failed: {exc}") from exc
