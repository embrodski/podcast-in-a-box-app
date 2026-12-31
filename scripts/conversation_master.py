"""Two close microphones to a shared, 48 kHz mono master before DeRoom."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import math
import shutil
from pathlib import Path
import subprocess
import tempfile
import wave

import numpy as np
from scipy import signal
from scipy.fft import rfft
from scipy.io import wavfile
from scipy.ndimage import maximum_filter1d, uniform_filter1d
from scipy.stats import theilslopes

from shared_sync_analysis import correlate
from sync_conversation_wavs import _default_combined_output_path, _default_json_report_path

SR = 48000
FRAME = SR // 100
BLOCK = 20 * SR
FAST_PRESET_DB = 24


def db(x):
    return 20 * np.log10(np.maximum(x, 1e-10))


@contextmanager
def source(path, folder):
    """Map native PCM. Convert unsupported PCM widths/rates in bounded memory."""
    try:
        rate, data = wavfile.read(path, mmap=True)
    except ValueError:
        rate, data = 0, None
    if rate != SR or data.dtype.kind not in 'if':
        if data is not None:
            del data
        raw = folder / 'mono.f32'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-n',
                        '-i', str(path), '-ac', '1', '-ar', str(SR),
                        '-f', 'f32le', str(raw)], check=True)
        data = np.memmap(raw, mode='r', dtype='<f4')
    try:
        yield data
    finally:
        if isinstance(data, np.memmap):
            data._mmap.close()


def read(data, start, end):
    """Read normalized mono samples, with silence beyond either end."""
    out = np.zeros(end - start, dtype='f')
    lo, hi = max(0, start), min(len(data), end)
    if lo < hi:
        x = data[lo:hi].astype('f')
        if x.ndim > 1:
            x = x.mean(axis=1)
        if data.dtype.kind == 'i':
            x /= float(2 ** (8 * data.itemsize - 1))
        out[lo-start:hi-start] = x
    return out


def measure(a, b):
    duration = min(len(a), len(b)) / SR
    if duration < 1:
        raise ValueError('Need at least one second of overlapping audio.')
    # Sample across the episode so a misleading intro cannot set the offset.
    times = np.arange(2.5, duration - 2.5, 60)
    if len(times) < 6:
        times = np.linspace(0, duration, min(9, max(1, int(duration / 5))) + 2)[1:-1]
    elif duration - times[-1] > 8:
        times = np.append(times, duration - 2.5)
    rows = []
    for t in times:
        for width in (5, 20):
            n = min(round(duration * SR), width * SR)
            i = max(0, min(round(t * SR - n / 2), min(len(a), len(b)) - n))
            x, y = [signal.resample_poly(read(z, i, i+n), 1, 6) for z in (a, b)]
            lag, score = correlate(x, y, width * .4)
            if score >= 8 or n == round(duration * SR):
                break
        if score >= 8:
            rows.append((float((i+n/2)/SR), float(lag), float(db(x.std())-db(y.std()))))
    if len(rows) < math.ceil(len(times) * .35):
        raise ValueError('Too few reliable microphone matches. Check the WAV pair or use legacy alignment.')
    return rows


def timing(rows):
    """Estimate B minus A. Keep each dominant speaker equally weighted."""
    data = np.asarray(rows, dtype=float)
    groups = [data[data[:, 2] * sign >= 6] for sign in (1, -1)]
    if not any(len(g) for g in groups):
        groups = [data]
    groups = [g for g in groups if len(g)]
    slopes = []
    for g in groups:
        if len(g) >= 6 and np.ptp(g[:, 0]) >= np.ptp(data[:, 0]) * .5:
            slopes.append(float(theilslopes(g[:, 1], g[:, 0]).slope))
    span = float(np.ptp(data[:, 0]))
    slope = 0.
    if len(slopes) == 2 and min(slopes)*max(slopes) > 0:
        candidate = float(np.mean(slopes))
        if (min(abs(v) for v in slopes)*span >= .003
                and np.ptp(slopes) <= abs(candidate)*.5):
            slope = candidate
    if abs(slope) > .002:
        raise ValueError('Excessive microphone clock drift. Review source recordings.')
    offsets = []
    for g in groups:
        residual = g[:, 1] - slope*g[:, 0]
        center = float(np.median(residual))
        # Reject persistent discontinuities. An isolated reflection is not a clock jump.
        bad = np.abs(residual-center) > .012
        if (len(g) >= 3 and (bad.mean() > .25 or
                np.any(np.convolve(bad.astype(int), np.ones(3), 'valid') == 3))):
            raise ValueError('Inconsistent microphone timing. Review for dropouts or use legacy alignment.')
        offsets.append(center)
    if np.ptp(offsets) > .035:
        raise ValueError('Speaker offsets disagree. Review microphone alignment.')
    return dict(lag_samples=round(float(np.mean(offsets))*SR), slope=slope,
                group_ms=[v*1000 for v in offsets], measurements=rows)


def aligned(a, b, plan, start, end):
    # b[t + offset + slope*t] corresponds to a[t]. Pad instead of discarding ends.
    offset, slope = plan['lag_samples'], plan['slope']
    pad = max(0, math.ceil(offset/(1+slope)))
    i, j = start-pad, end-pad
    x = read(a, i, j)
    if not slope:
        return x, read(b, i+offset, j+offset)
    from scipy.ndimage import map_coordinates
    pos = np.arange(i, j, dtype=float)*(1+slope) + offset
    lo, hi = math.floor(pos[0])-20, math.ceil(pos[-1])+21
    y = map_coordinates(read(b, lo, hi), [pos-lo], order=3)
    y[(pos < 0) | (pos >= len(b))] = 0
    return x, y


def length(a, b, plan):
    k = plan['lag_samples']
    rate = 1 + plan['slope']
    return max(0, math.ceil(k/rate)) + max(len(a), math.ceil((len(b)-k)/rate))


def speech_levels(a, b, plan):
    """250 ms speech samples. Exclude low energy, overlap and impulsive peaks."""
    size = SR // 4
    features = []
    n = length(a, b, plan)
    for start in range(0, n, 10*SR):
        x = aligned(a, b, plan, start, min(start+3*SR, n))
        frames = np.array(x)[:, :len(x[0])//size*size].reshape(2, -1, size)
        if frames.shape[1]:
            levels = db(frames.std(axis=2))
            crest = db(np.abs(frames).max(axis=2)) - levels
            features.append(np.stack([levels, crest]))
    levels, crest = np.concatenate(features, axis=2)
    typical = []
    for i in (0, 1):
        v = levels[i]
        gate = max(-65., float(np.percentile(v, 95))-22)
        kept = v[(v > gate) & (v-levels[1-i] > 6) & (crest[i] < 21)]
        if len(kept) < 4:
            return [0., 0.], 'Insufficient isolated speech for level balancing.'
        low, high = np.percentile(kept, [15, 85])
        typical.append(float(np.median(kept[(kept >= low) & (kept <= high)])))
    boosts = [max(typical)-v for v in typical]
    return [min(10., v) for v in boosts], ('Gain limited to 10 dB.' if max(boosts)>10 else '')


def analyze(a, b):
    plan = timing(measure(a, b))
    plan['gain_db'], plan['warning'] = speech_levels(a, b, plan)
    return plan


def automix_gains(pair, limit, *, separate=False):
    """10 ms envelopes, speech-band evidence for brief independent replies."""
    n = pair.shape[1]
    frames = np.pad(pair, ((0, 0), (0, -n % FRAME))).reshape(2, -1, FRAME)
    power = np.abs(rfft(frames * np.hanning(FRAME).astype('f'), axis=2))**2
    bands = np.stack([power[:, :, lo:hi].sum(axis=2) for lo, hi in
                      [(1, 3), (3, 6), (6, 12), (12, 24), (24, 48), (48, 80)]])
    bands = uniform_filter1d(bands.astype(float), 6, axis=2, mode='nearest').clip(min=0)
    energy = bands.sum(axis=0) / (FRAME**2 * .1875)
    floor = 1e-7
    # Sample E emphasizes dominance while keeping equal-energy inputs balanced.
    fast = limit == FAST_PRESET_DB
    weights = (energy + floor)**3 if fast else energy + floor
    share = weights / weights.sum(axis=0)
    # Keep a quieter reply when its spectrum is distinct from the louder voice.
    independent = ((bands > 3*bands[:, ::-1]) &
                   (bands > .12 * bands.sum(axis=0)) &
                   (energy > floor*3)).any(axis=0)
    target = np.maximum(10**(-limit/20), np.sqrt(share))
    target[independent] = np.maximum(target[independent], .85)
    # Don't open a quiet microphone on every brief pause.
    silent = energy.max(axis=0) < floor
    target[:, silent] = max(.5, 10**(-limit/20))
    # Both use 40 ms lookahead. E holds 80 ms, the original holds 160 ms.
    hold, attack, release = (8, .70, .14) if fast else (16, .55, .06)
    held = maximum_filter1d(target, size=hold+5, origin=(hold-4)//2, axis=1, mode='nearest')
    env = held[:, 0]
    for i in range(1, held.shape[1]):
        goal = held[:, i]
        env = env + np.where(goal > env, attack, release) * (goal-env)
        held[:, i] = env
    if not separate:
        return held
    # Transcription only. A quiet microphone alone is insufficient evidence
    # of spill. Require similar spectral shape and sustained dominance.
    shape = bands / np.maximum(bands.sum(axis=0), 1e-20)
    similarity = np.sqrt(shape[:, 0]*shape[:, 1]).sum(axis=0)
    other = energy[::-1]
    spill = (other > 10*energy) & (other > 1e-6) & (similarity > .91) & ~independent
    certain = spill & (other > 16*energy) & (similarity > .97)
    gain = np.where(certain, 0., np.where(spill, .016, 1.))
    # Keep 80 ms around independent activity and soften transitions.
    gain = maximum_filter1d(gain, 17, axis=1, mode='nearest')
    return held, uniform_filter1d(gain, 5, axis=1, mode='nearest').clip(0,1)


def mixed(a, b, plan, start, end, limit, *, channels=None):
    # Context on either side lets each block reach the same envelope at a join.
    left = max(0, start - 4*SR) // FRAME * FRAME
    right = min(length(a, b, plan), end+SR//4)
    pair = np.array(aligned(a, b, plan, left, right))
    pair *= np.power(10., np.asarray(plan['gain_db'])[:, None]/20)
    if limit or channels is not None:
        levels = automix_gains(pair, limit, separate=channels is not None)
        if channels is not None:
            levels, isolation = levels
            pos = np.arange(start-left,end-left)
            centers = (np.arange(isolation.shape[1])+.5)*FRAME
            channels(np.array([x[start-left:end-left]*np.interp(pos,centers,g)
                               for x,g in zip(pair,isolation)], dtype='f'))
    if limit:
        centers = np.arange(levels.shape[1])*FRAME + FRAME/2
        samples = np.arange(pair.shape[1])
        for track, envelope in zip(pair, levels):
            track *= np.interp(samples, centers, envelope)
    return pair[:, start-left:end-left].sum(axis=0)


def write24(stream, samples):
    packed = np.rint(samples.clip(-1, 1)*8388607).astype('<i4')
    stream.writeframesraw(packed.view('u1').reshape(-1, 4)[:, :3].tobytes())


@contextmanager
def transcription_writer(path, frames, count, check=lambda: None):
    """Collect channel-first float blocks and publish interleaved PCM at a common gain."""
    if not 2 <= count <= 4 or frames <= 0 or frames*count*2+36 > 0xffffffff:
        raise ValueError('Invalid channel count or duration exceeds 4 GB transcription WAV limit.')
    peak = 1.
    with tempfile.TemporaryFile(dir=path.parent) as scratch:
        def accept(block):
            nonlocal peak
            check()
            if block.ndim != 2 or len(block) != count or not np.isfinite(block).all():
                raise ValueError('Invalid transcription samples.')
            peak = max(peak, float(np.abs(block).max()))
            np.ascontiguousarray(block.T, dtype='<f4').tofile(scratch)
        yield accept
        if scratch.tell() != frames*count*4:
            raise ValueError('Transcription and master lengths differ.')
        scratch.seek(0)
        with path.open('xb') as raw, wave.open(raw,'wb') as output:
            output.setparams((count,2,SR,frames,'NONE',''))
            for i in range(0,frames,BLOCK):
                check()
                x = np.fromfile(scratch,'<f4',count*min(BLOCK,frames-i))
                output.writeframesraw(np.rint(x*(32767/peak)).astype('<i2').tobytes())


def render(a, b, plan, limit, dest, folder, *, channels=None):
    n = length(a, b, plan)
    if not 0 <= limit <= 30 or n*3+36 > 0xffffffff:
        raise ValueError('Expected 0–30 dB attenuation and a master under the WAV 4 GB limit.')
    peak = 0.
    with tempfile.TemporaryFile(dir=folder) as scratch:
        for i in range(0, n, BLOCK):
            chunk = mixed(a, b, plan, i, min(i+BLOCK, n), limit, channels=channels)
            peak = max(peak, float(np.max(abs(chunk))))
            chunk.tofile(scratch)
        if not math.isfinite(peak) or peak < 1e-7:
            raise ValueError('Empty or invalid microphone mix.')
        scratch.seek(0)
        with wave.open(str(dest), 'wb') as stream:
            stream.setparams((1, 3, SR, n, 'NONE', 'not compressed'))
            for i in range(0, n, BLOCK):
                x = np.fromfile(scratch, 'f', min(BLOCK, n-i))
                write24(stream, x * (10**(-1.5/20)/peak))
    profile = 'fast' if limit == FAST_PRESET_DB else ('original' if limit else 'off')
    plan.update(output_frames=n, automix_db=limit, automix_profile=profile,
                peak_dbfs=-1.5, sample_rate=SR, bits=24)


def combine(first, second, limit, *, multichannel=False):
    dest = _default_combined_output_path(first)
    report = _default_json_report_path(dest, first)
    companion = dest.with_name(dest.stem + ' Multichannel.wav')
    if multichannel and companion.exists():
        raise FileExistsError(f'Move or rename the existing transcription file first: {companion}')
    if dest.resolve() in (first.resolve(), second.resolve()):
        raise ValueError('Combined WAV would replace a microphone source.')
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        folder = Path(tmp)
        for name in ('a', 'b'):
            (folder/name).mkdir()
        staged = folder / dest.name
        with source(first, folder/'a') as a, source(second, folder/'b') as b:
            plan = analyze(a, b)
            if multichannel:
                with transcription_writer(folder/companion.name, length(a,b,plan), 2) as write:
                    render(a, b, plan, limit, staged, folder, channels=write)
                plan.update(multichannel=companion.name, channel_files=[first.name,second.name])
            else:
                render(a, b, plan, limit, staged, folder)
        report.parent.mkdir(exist_ok=True, parents=True)
        temp = folder / report.name
        if multichannel:
            try:
                companion.hardlink_to(folder/companion.name)
            except FileExistsError:
                raise
            except OSError:
                with companion.open('xb') as output:
                    try:
                        with (folder/companion.name).open('rb') as src:
                            shutil.copyfileobj(src,output)
                    except BaseException:
                        output.close()
                        companion.unlink()
                        raise
        try:
            if multichannel:
                # The editor verifies the pair before syncing or uploading.
                # Stat the published companion in case hard links were unavailable.
                plan.update(master=dest.name,source_versions={
                    p.name:[p.stat().st_size,p.stat().st_mtime_ns] for p in (staged,companion)})
            temp.write_text(json.dumps(plan, indent=2), encoding='utf8')
            temp.replace(report)
            staged.replace(dest)
        except BaseException:
            if multichannel:
                companion.unlink()
            raise
    return plan


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('first', type=Path)
    parser.add_argument('second', type=Path)
    parser.add_argument('--multichannel', action='store_true',
                        help='Also create isolated channels for transcription in argument order.')
    parser.add_argument('--automix-db', type=float, default=FAST_PRESET_DB,
                        help='24 selects Sample E (default), 0 disables mixing automation. '
                             'Other limits use the original curve.')
    args = parser.parse_args()
    result = combine(args.first, args.second, args.automix_db, multichannel=args.multichannel)
    print(json.dumps({k: v for k, v in result.items() if k != 'measurements'}))
