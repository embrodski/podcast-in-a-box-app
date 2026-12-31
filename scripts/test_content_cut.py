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

    def run_cli(self, dry=False, stdin=False, valid=True, embedded=False, reuse=True, size=None):
        dsl = self.root/'Edited Interview.dsl'
        dsl.write_text('\n'.join(self.lines),encoding='utf8')
        transcript = self.root/'PIAB Transcript.json'
        transcript.write_text(json.dumps(self.rows))
        cfg = self.root/'segments.json'
        cfg.write_text(json.dumps(dict(main=dict(audio_file=str(self.master),audio_offset=0,
            use_video_embedded_audio=embedded,enable_color_match=False,editor_reuse_decoder=reuse,
            video_files=self.cams,transcript_file=str(transcript),
            **({'editor_output_size':size} if size is not None else {})))))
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

    def test_editor_output_resolution(self):
        self.media(1,[('wide','blue',0)])
        self.piece('wide',0,48000)
        self.run_cli(dry=True,size=[0,720],valid=False)
        self.assertIn('Picture size: 1920x1080', self.run_cli(dry=True,size=[1920,1080]))
        self.run_cli(size=[1280,720])
        stream=probe(self.out,'v')
        self.assertEqual((stream['width'],stream['height']),(1280,720))

    def test_decoder_boundaries(self):
        from dataclasses import replace
        from podcast_dsl.content_cut import Shot, decoder_runs
        a=Shot('wide',0,24,Q(0),0,23)
        b=Shot('wide',24,48,Q(1,2),36,59)
        self.assertEqual(list(decoder_runs([a,b],True)),[[a,b]])
        self.assertEqual(list(decoder_runs([a,b],False)),[[a],[b]])
        for other in [replace(b,source=Q(501,1000)),replace(b,camera='a'),
                      replace(b,times=[Q(1)]),replace(b,low=23),
                      replace(b,source=Q(-1)),replace(b,first=25)]:
            self.assertEqual(list(decoder_runs([a,other],True)),[[a],[other]])

    def test_breaths(self):
        from types import SimpleNamespace
        from podcast_dsl.content_cut import breath_plan, reduce_breaths
        spans=[SimpleNamespace(start=0,end=10000,fade=0),
               SimpleNamespace(start=20000,end=30000,fade=960)]
        path=self.root/'Breath Reduction.json'
        def read(*pairs):
            path.write_text(json.dumps(dict(version=1,sample_rate=48000,reduction_db=20,ramp_ms=10,
                intervals=[dict(start=a,end=b) for a,b in pairs])))
            return breath_plan(path,spans,48000)
        for pair in [(8400,9500),(9000,22000),(20000,23000),(-1,2000),(100,150)]:
            with self.assertRaises(ValueError):
                read(pair)
        with self.assertRaises(ValueError):
            read((0,5000),(3000,7000))
        src=np.ones((31000,2),dtype='<f4')
        reduce_breaths(src,read((22000,27000)),100,48000)
        np.testing.assert_array_equal(src[:22101],1)
        np.testing.assert_array_equal(src[27099:],1)
        np.testing.assert_allclose(src[22580:26620],.1)
        self.assertTrue((np.diff(src[22100:22580,0])<=0).all())
        self.assertTrue((np.diff(src[26620:27100,0])>=0).all())

    def test_short_same_camera_cuts(self):
        self.media(4,[('wide','black',0)],markers=[(1,1.25,1000),(2,2.25,1300)])
        self.piece('wide',0,48000)
        self.lines.append('!content-cut 1 1.25 20')
        self.piece('wide',60000,96000)
        self.lines.append('!content-cut 2 2.25 0')
        self.piece('wide',108000,192000)
        self.assertIn('Video decoders: 1 for 3 shots',self.run_cli())
        frames,audio=self.decode()
        self.assertLessEqual(frames.max(),45)
        self.assertLessEqual(abs(audio.astype(int)).max(),300)
        self.out=self.root/'separate.mp4'
        self.assertIn('Video decoders: 3 for 3 shots',self.run_cli(reuse=False))
        separate,track=self.decode()
        np.testing.assert_array_equal(frames,separate)
        np.testing.assert_array_equal(audio,track)

    def test_delivery_resamples_complete_mix_once(self):
        self.media(3,[('wide','black',0)])
        self.piece('wide',0,48000)
        self.lines.append('!content-cut 1 2 20')
        self.piece('wide',96000,144000)
        for rate in (44100,96000):
            with self.subTest(rate=rate):
                self.out=self.root/f'{rate}.mp4'
                with wave.open(str(self.master),'wb') as w:
                    w.setparams((1,2,rate,3*rate,'NONE',''))
                    w.writeframes(bytes(6*rate))
                self.rows['0']['editor_source_samples']=[0,rate]
                self.rows['1']['editor_source_samples']=[2*rate,3*rate-7]
                self.rows['1']['end']=(3*rate-7)/rate
                count=2*rate-rate//50-7
                target=nearest(Q(count*48000,rate))
                log=self.run_cli()
                self.assertIn(f'Audio samples: {count};',log)
                self.assertIn(f'Delivery audio: {target} samples at 48000 Hz',log)
                audio=probe(self.out,'a')
                self.assertEqual(int(audio['sample_rate']),48000)
                self.assertLessEqual(abs(duration(audio)*48000-target),1)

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
            tapered = folder/'tapered'
            tapered.mkdir()
            assemble(tapered,self.master,probe(self.master,'a'),spans,0,[],144)
            z = np.fromfile(tapered/'master.f32','<f4')*32768
            self.assertEqual(len(z),len(y))
            if ms:
                np.testing.assert_array_equal(z,y)
            else:
                gain = .5-.5*np.cos(np.linspace(0,np.pi,144))
                np.testing.assert_array_equal(z[:47856],y[:47856])
                np.testing.assert_allclose(z[47856:48000],12000*gain[::-1],atol=.002)
                np.testing.assert_allclose(z[48000:48144],6000*gain,atol=.002)
                np.testing.assert_array_equal(z[48144:],y[48144:])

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
