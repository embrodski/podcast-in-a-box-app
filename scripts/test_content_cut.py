"""Self-contained CLI compatibility fixtures. All outputs live in temporary folders."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import wave

import numpy as np

SRC = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(SRC))
from podcast_dsl.parser import parse_dsl_line
from podcast_dsl.content_cut import bind, blend, probe, duration, FPS, nearest, Q


class ContentCut(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.master = self.root/'master.wav'
        self.rows = {}
        self.cams = {}
        self.lines = ['!cut 0 0','!opening 0']
        self.out = self.root/'out.mp4'

    def media(self, seconds, colors, rate='30', markers=()):
        samples = np.zeros(seconds*48000, dtype='<i2')
        for start, end, tone in markers:
            lo, hi = round(start*48000), round(end*48000)
            samples[lo:hi] = 16000*np.sin(2*np.pi*tone*np.arange(hi-lo)/48000)
        with wave.open(str(self.master),'wb') as w:
            w.setparams((1,2,48000,len(samples),'NONE',''))
            w.writeframes(samples.tobytes())
        for name, color, offset in colors:
            path = self.root/(name+'.mp4')
            vf = ','.join(f"drawbox=color=lime:t=fill:enable='gte(t,{a+offset})*lt(t,{b+offset})'"
                          for a,b,_ in markers) or 'null'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i',
                            f'color={color}:s=64x48:r={rate}:d={seconds+offset}',
                            '-f','lavfi','-i',f'sine=frequency=100:sample_rate=48000:duration={seconds+offset}',
                            '-vf',vf,'-c:v','libx264','-c:a','aac',str(path)],check=True)
            self.cams[name] = dict(file=str(path),offset=offset)

    def piece(self, cam, lo, hi):
        i = str(len(self.rows))
        self.lines.extend(['!camera '+cam, '$segmentmain/'+i])
        self.rows[i] = dict(start=lo/48000,end=hi/48000,text='',speaker=cam,
                            editor_source_samples=[lo,hi])

    def run_cli(self, dry=False, stdin=False, valid=True, embedded=False):
        dsl = self.root/'Edited Interview.dsl'
        dsl.write_text('\n'.join(self.lines),encoding='utf8')
        transcript = self.root/'PIAB Transcript.json'
        transcript.write_text(json.dumps(self.rows))
        cfg = self.root/'segments.json'
        cfg.write_text(json.dumps(dict(main=dict(audio_file=str(self.master),audio_offset=0,
            use_video_embedded_audio=embedded,enable_color_match=False,
            video_files=self.cams,transcript_file=str(transcript)))))
        r = subprocess.run([sys.executable,'-B','-m','podcast_dsl','-' if stdin else str(dsl),
            '-o',str(self.out),'--segments-file',str(cfg),'--margin','0','--workers','1']
            + (['--dry-run'] if dry else []),cwd=SRC,text=True,input=dsl.read_text(),capture_output=True)
        self.assertEqual(r.returncode==0,valid,r.stdout+r.stderr)
        return r.stdout+r.stderr

    def decode(self):
        def get(*args):
            return subprocess.check_output(['ffmpeg','-v','error','-xerror','-i',str(self.out),*args,'-'])
        pixels = np.frombuffer(get('-vf','scale=1:1','-pix_fmt','rgb24','-f','rawvideo'),'u1').reshape(-1,3)
        audio = np.frombuffer(get('-ac','1','-f','s16le'),'<i2')
        print('decoded',len(pixels),float(duration(probe(self.out,'a'))),pixels.max(),abs(audio.astype(int)).max())
        return pixels,audio

    def test_probe(self):
        self.media(3,[('wide','black',0)],markers=[(1,2,1000)])
        self.lines.append('!content-cut START 0 0')
        self.piece('wide',0,48000)
        self.lines.append('!content-cut 1 2 20 // tone')
        self.piece('wide',96000,144000)
        self.lines.append('!content-cut 3 END 0')
        log = self.run_cli(True,True)
        self.assertIn('95040',log)
        self.assertIn('Seams: [24]',log)
        self.run_cli()
        frames,audio = self.decode()
        self.assertEqual(len(frames),48)
        self.assertLessEqual(frames.max(),45)
        self.assertLessEqual(abs(audio.astype(int)).max(),300)

    def test_variable_camera_timestamps(self):
        self.media(3,[('wide','black',0)],markers=[(1,2,1000)])
        cam = self.cams['wide']
        variable = self.root/'variable.mp4'
        subprocess.run(['ffmpeg','-v','error','-i',cam['file'],'-an','-vf',
                        "select='not(between(n,9,12))'",'-fps_mode','vfr',str(variable)],check=True)
        cam['file'] = str(variable)
        self.piece('wide',0,48000)
        self.lines.append('!content-cut 1 2 0')
        self.piece('wide',96000,144000)
        self.run_cli()
        frames,audio = self.decode()
        self.assertEqual(len(frames),48)
        self.assertLessEqual(frames.max(),45)

    def test_syntax(self):
        for args in ['START END 0','1 1 0','0 1 NaN','1 2 -1','START 0 1','1 END 1','0 1','0 1s 2']:
            with self.assertRaises(ValueError):
                parse_dsl_line('!content-cut '+args)
        self.assertEqual(parse_dsl_line(' !content-cut  1  2  0.0625 // ok').fade_ms,Q(1,16))

    def test_examples(self):
        rows = {'12':dict(start=10,end=18),'20':dict(start=30,end=34),'24':dict(start=42,end=44)}
        def plan(text):
            return bind([parse_dsl_line(x) for x in text.split('|')],'1',rows,48000)[0]
        first = '$segment1/12 slice(:2.400)|!content-cut 12.400 15.100 20|$segment1/12 slice(5.100:)'
        self.assertEqual(plan(first)[-1].stop,253440)
        self.assertEqual(plan('$segment1/20 slice(:1.800)|!content-cut 31.800 42.250 12|!camera speaker_0|$segment1/24 slice(0.250:)')[-1].stop,169824)
        self.assertEqual(plan('!content-cut START 10.5 0|$segment1/12 slice(0.5:6)|!content-cut 16 END 0')[0].stop,264000)
        for bad in [first.replace('2.400)','2.300)'),first.replace('20|','2500|'),
                    first.split('|')[1],first+'|!content-cut START 0 0',
                    first.replace('20|','20|!black 500|'), first+'|!content-cut 16 17 0']:
            with self.assertRaises(ValueError):
                plan(bad)
        np.testing.assert_allclose(blend(np.ones((4,1)),np.zeros((4,1))).ravel(),[1,.75,.5,.25])

    def test_synthetic_demo(self):
        # Match the published frame map. Source intervals beyond the first two are synthetic.
        self.media(40,[('speaker_0','red',0),('speaker_1','blue',.2),('wide','white',0)],
                   markers=[(3.8,4.1,1800)])
        seams = [91,197,251,357,445,497,559,693]
        switches = [91,173,280,369,509,643,724]
        origins = [0,181392,393600]+[round(n*2002-480) for n in seams[2:]]
        start = 0
        self.lines.append('!content-cut START 0 0')
        cam = 0
        for i,origin in enumerate(origins):
            stop = origins[i+1]+960 if i<8 else 1591632
            if i==1:
                cam += 1
            for end in [f*2002 for f in switches if f not in seams and origin<f*2002<stop]+[stop]:
                self.piece(['speaker_0','wide','speaker_1'][cam%3],start,start+end-origin)
                start += end-origin
                origin = end
                if end!=stop:
                    cam += 1
            if i<8:
                incoming = start + ([14832,32832]+[48000]*5+[33024])[i]
                self.lines.append(f'!content-cut {start/48000:.12f} {incoming/48000:.12f} 20')
                start = incoming
        self.assertEqual(start,1920000)
        self.lines.append(f'!content-cut {start/48000:.12f} END 0')
        log = self.run_cli(True)
        self.assertIn('1591632',log)
        self.assertIn(str(seams),log)
        self.assertIn(str(switches),log)
        self.run_cli()
        frames,audio = self.decode()
        self.assertEqual(len(frames),796)
        self.assertLessEqual(abs(audio.astype(int)).max(),300)
        self.assertFalse(np.any(frames[:,1].astype(int)>frames[:,0].astype(int)+50))
        changes = np.flatnonzero(abs(np.diff(frames.astype(int),axis=0)).max(axis=1)>100)+1
        self.assertEqual(changes.tolist(),switches)

    def test_continuous(self):
        self.media(40,[('wide','red',0),('speaker_1','blue',0)])
        changes = [85,181,354,454,543,617,788,888]
        start = 0
        for i,end in enumerate([f*2002 for f in changes]+[1920000]):
            self.piece('speaker_1' if i%2==0 else 'wide', start,end)
            start = end
        self.assertIn(str(changes),self.run_cli(True))
        self.run_cli()
        frames,_ = self.decode()
        self.assertEqual(len(frames),960)
        self.assertEqual((np.flatnonzero(abs(np.diff(frames.astype(int),axis=0)).max(axis=1)>100)+1).tolist(),changes)

    def test_long_sequence(self):
        # 101 x 0.2 s retained, 100 x 0.02 s fades. Aligned flashes and tones.
        self.media(31,[('wide','black',0)],'30000/1001',
                   [(i*.3+.07,i*.3+.14,1200) for i in (0,50,100)])
        self.lines.append('!content-cut START 0 0')
        for i in range(101):
            if i:
                self.lines.append(f'!content-cut {(3*i-1)/10} {3*i/10} 20')
            self.piece('wide',14400*i,14400*i+9600)
        self.lines.append('!content-cut 30.2 END 0')
        self.assertIn('873600',self.run_cli(True))
        self.run_cli()
        frames,audio = self.decode()
        self.assertEqual(len(frames),437)
        for i in (0,50,100):
            t = i*.18+.105
            sample = round(t*48000)
            self.assertGreater(abs(audio[sample-480:sample+480]).max(),10000)
            near = np.flatnonzero(frames[:,1]>100)
            self.assertLessEqual(min(abs(near-float(FPS)*t)),1)

    def test_ramp_and_hard_join(self):
        self.media(3,[('wide','black',0)])
        x = np.repeat(np.array([12000, -12000, 6000],dtype='<i2'),48000)
        with wave.open(str(self.master),'wb') as w:
            w.setparams((1,2,48000,len(x),'NONE',''))
            w.writeframes(x.tobytes())
        from podcast_dsl.content_cut import assemble
        self.piece('wide',0,48000)
        self.lines.append('!content-cut 1 2 20')
        self.piece('wide',96000,144000)
        for ms in (0,20):
            self.lines[4]=f'!content-cut 1 2 {ms}'
            spans,_ = bind([parse_dsl_line(l.replace('segmentmain/', 'segment1/')) for l in self.lines],'1',self.rows,48000)
            folder = self.root/str(ms)
            folder.mkdir()
            assemble(folder,self.master,probe(self.master,'a'),spans,0,[])
            y = np.fromfile(folder/'master.f32','<f4')*32768
            self.assertEqual(len(y),96000-ms*48)
            self.assertEqual(y[48000],6000)
            self.assertAlmostEqual(y[47520],9000 if ms else 12000,delta=.01)

    def test_invalid_before_output(self):
        self.media(3,[('wide','black',0)])
        self.piece('wide',0,48000)
        self.lines.append('!content-cut 1 2 20')
        self.piece('wide',96000,144000)
        self.rows['1']['editor_source_samples'][0]+=3
        self.assertIn('Line 7',self.run_cli(valid=False))
        self.assertFalse(self.out.exists())

    def test_offset_and_embedded(self):
        self.media(3,[('wide','black',0),('speaker_1','black',.2)],markers=[(1,2,1000)])
        self.lines.append('!content-cut START 0 0')
        self.piece('wide',0,48000)
        self.lines.append('!content-cut 1 2 0')
        self.piece('speaker_1',96000,144000)
        self.lines.append('!content-cut 3 END 0')
        self.run_cli(embedded=True)
        frames,audio = self.decode()
        self.assertLessEqual(frames.max(),45)
        self.assertGreater(abs(audio[60000:70000]).max(),2000)
        self.assertEqual(len(frames),48)

    def test_overlay_follows_overlap(self):
        self.media(3,[('wide','black',0)],markers=[(0,.1,800)])
        self.lines.append('!content-cut START 0.5 0')
        self.piece('wide',24000,48000)
        self.lines.extend(['!content-cut 1 2 20',f'!audio "{self.master}"'])
        self.piece('wide',96000,144000)
        self.run_cli()
        _, audio = self.decode()
        self.assertLess(abs(audio[:21000]).max(),100)
        self.assertGreater(abs(audio[23500:24300]).max(),6000)

    def test_single_row_sliced_and_negative_camera_offset(self):
        self.media(19,[('wide','black',0)],markers=[(11.9,14.6,1800)])
        self.cams['wide']['offset'] = -.5
        self.rows['12'] = dict(start=10,end=18)
        self.lines.extend(['!camera wide','$segmentmain/12 slice(:2.400)',
                           '!content-cut 12.400 15.100 20','$segmentmain/12 slice(5.100:)'])
        # Place a tone in the retained master and a different tone solely in the deletion.
        x = np.zeros(19*48000,dtype='<i2')
        for lo,hi,hz in [(10,11,600),(12.4,15.1,1800)]:
            a,b = round(lo*48000),round(hi*48000)
            x[a:b] = 12000*np.sin(np.arange(b-a)*2*np.pi*hz/48000)
        with wave.open(str(self.master),'wb') as w:
            w.setparams((1,2,48000,len(x),'NONE',''))
            w.writeframes(x.tobytes())
        self.assertIn("253440",self.run_cli(True))
        self.run_cli()
        frames,audio = self.decode()
        self.assertLessEqual(frames.max(),45)
        self.assertEqual(np.argmax(abs(np.fft.rfft(audio[:48000]))),600)
        self.assertLessEqual(abs(audio[60000:]).max(),300)
        self.assertEqual(len(frames),127)

    def test_middle_span_and_fractional_fades(self):
        rows = {'0':dict(start=0,end=4)}
        def make(end):
            lines = ['$segment1/0','!content-cut 1 2 0.0625','$segment1/0',
                     f'!content-cut {end} 3 20','$segment1/0']
            return bind([parse_dsl_line(l) for l in lines],'1',rows,48000)[0]
        self.assertEqual(make(2.5)[1].fade,3)
        self.assertEqual(make(2.5)[1].start,96000)
        self.assertEqual(make(2.5)[1].end,120000)
        with self.assertRaisesRegex(ValueError,'available'):
            make(2.02)
