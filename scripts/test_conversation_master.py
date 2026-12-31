import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import wave

import numpy as np
from scipy.io import wavfile

import conversation_master as m
from harness_episode_lib import run_conversation_sync


class ConversationTests(unittest.TestCase):
    def test_transcription_keeps_reply_and_does_not_change_master(self):
        t = np.arange(2*m.SR)/m.SR
        a = (.08*np.sin(2*np.pi*300*t)).astype('f')
        b = .1*a
        b[m.SR:m.SR+4800] += .025*np.sin(2*np.pi*2100*t[:4800])
        plan = dict(lag_samples=0, slope=0, gain_db=[0.,0.])
        blocks = []
        mono = m.mixed(a,b,plan,0,len(a),24,channels=blocks.append)
        np.testing.assert_array_equal(mono,m.mixed(a,b,plan,0,len(a),24))
        x,y = blocks[0]
        np.testing.assert_array_equal(x,a)
        np.testing.assert_allclose(y[:24000],0,atol=1e-8)
        np.testing.assert_allclose(y[m.SR:m.SR+4800],b[m.SR:m.SR+4800])

    def test_speaker_bias_is_not_drift(self):
        rows = [(i*60, -.196 if i%3 else -.204, 10 if i%3 else -10) for i in range(30)]
        plan = m.timing(rows)
        self.assertEqual(plan['lag_samples'], -9600)
        self.assertEqual(plan['slope'], 0)
        drift = m.timing([(t, d+t*.00001, level) for t,d,level in rows])
        self.assertAlmostEqual(drift['slope'], .00001)
        self.assertEqual(drift['lag_samples'], -9600)

    def test_discontinuity_needs_review(self):
        with self.assertRaises(ValueError):
            m.timing([(60*i, .1 if i<8 else .15, 10) for i in range(16)])

    def test_alignment_preserves_both_ends(self):
        for lag in [-3, 3]:
            plan = dict(lag_samples=lag, slope=0)
            a, b = np.arange(1, 9, dtype='f'), np.arange(1, 10, dtype='f')
            end = m.length(a, b, plan)
            x, y = m.aligned(a, b, plan, 0, end)
            np.testing.assert_array_equal(x[x!=0], a)
            np.testing.assert_array_equal(y[y!=0], b)
            self.assertEqual(x.argmax()-y.argmax(), lag-1)

    def test_level_rejects_outlier_and_caps_boost(self):
        rng = np.random.default_rng(3)
        pair = rng.standard_normal((2, 3*m.SR)).astype('f')*.0001
        pair[0, :m.SR] *= 1000
        pair[1, m.SR:2*m.SR] *= 500
        pair[1, 2*m.SR:9*m.SR//4] *= 5000
        plan = dict(lag_samples=0, slope=0)
        gains, warning = m.speech_levels(*pair, plan)
        self.assertAlmostEqual(gains[1], 6, delta=.3)
        self.assertFalse(warning)
        pair[1] *= .25
        gains, warning = m.speech_levels(*pair, plan)
        self.assertEqual(gains[1], 10)
        self.assertTrue(warning)

    def test_attenuation_and_independent_reply(self):
        t = np.arange(3*m.SR)/m.SR
        x = .08*np.sin(2*np.pi*300*t)
        y = .05*x
        y[m.SR:m.SR+4800] += .015*np.sin(2*np.pi*2100*t[:4800])
        levels = m.automix_gains(np.array([x, y]), 15)
        self.assertLess(levels[1, 60], .19)
        self.assertGreaterEqual(levels.min(), 10**(-15/20)-1e-6)
        self.assertGreater(levels[1, 100], .8)
        self.assertGreater(levels[1, 115], .8)
        self.assertLess(levels[1, -1], .2)
        plan = dict(lag_samples=0, slope=0, gain_db=[0.,0.])
        np.testing.assert_allclose(m.mixed(x,y,plan,0,len(x),0),x+y,atol=1e-7)

    def test_fast_preset_steeper_curve_and_quick_release_after_reply(self):
        t = np.arange(2*m.SR)/m.SR
        x = .08*np.sin(2*np.pi*300*t)
        y = .3*x
        y[m.SR:m.SR+4800] += .025*np.sin(2*np.pi*2100*t[:4800])
        pair = np.array([x, y])
        fast = m.automix_gains(pair, 24)[1]
        original = m.automix_gains(pair, 15)[1]
        self.assertAlmostEqual(float(m.db(fast[60])), -24, places=2)
        self.assertGreater(fast[100], .8)
        self.assertLess(fast[130], original[130] / 2)

    def test_silence_is_not_a_match(self):
        with self.assertRaises(ValueError):
            m.measure(np.zeros(m.SR*2), np.zeros(m.SR*2))

    def test_desktop_entry_point(self):
        with tempfile.TemporaryDirectory() as root:
            raw = Path(root)/'Raw'
            raw.mkdir()
            x = np.random.default_rng(5).integers(-4000,4000,m.SR*5,dtype='int16')
            a, b = raw/'Host mic.wav', raw/'Guest mic.wav'
            wavfile.write(a, m.SR, np.stack([x,x],axis=1))
            wavfile.write(b, m.SR, np.pad(x, (9600,0)))
            with patch.dict(os.environ):
                os.environ.pop('PIAB_AUTOMIX_DB', None)
                os.environ.pop('PIAB_MULTICHANNEL', None)
                out = run_conversation_sync(a,b)
            with wave.open(str(out)) as f:
                self.assertEqual((f.getframerate(),f.getsampwidth(),f.getnchannels()), (48000,3,1))
                self.assertEqual(f.getnframes(), len(x)+9600)
            report = json.loads(next((Path(root)/'Temp').glob('*.json')).read_text())
            self.assertEqual(report['lag_samples'], 9600)
            self.assertEqual(report['automix_db'], 24)
            self.assertEqual(report['automix_profile'], 'fast')
            self.assertAlmostEqual(float(m.db(abs(wavfile.read(out)[1]).max()/2**31)), -1.5, places=3)
            original = out.read_bytes()
            with patch.dict(os.environ, PIAB_MULTICHANNEL='1', PIAB_AUTOMIX_DB='24'):
                run_conversation_sync(a,b)
            self.assertEqual(original,out.read_bytes())
            report = json.loads(next((Path(root)/'Temp').glob('*.json')).read_text())
            self.assertEqual(report['channel_files'],[a.name,b.name])
            self.assertEqual(report['master'],out.name)
            for path in (out,raw/report['multichannel']):
                self.assertEqual(report['source_versions'][path.name],
                                 [path.stat().st_size,path.stat().st_mtime_ns])
            rate, split = wavfile.read(raw/report['multichannel'])
            self.assertEqual((rate,split.shape),(m.SR,(len(x)+9600,2)))
            np.testing.assert_array_equal(split[:,0],split[:,1])
            with self.assertRaises(FileExistsError):
                m.combine(a,b,24,multichannel=True)
