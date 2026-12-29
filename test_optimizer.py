"""Regression tests with generated audio fixtures."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from mutagen.flac import FLAC

from preferences import save_settings
from flac_optimizer import (Toolchain, Optimizer, target_sample_rate, validate_roots, scan,
                            sha256, probe, metadata, Cancelled, _run, attenuation_gain, warning_level,
                            _pcm_stats, _float_blocks, measure_float, target_bit_depth)
from optimizer_validation import synthesize, quality_check


def run(report: Path):
    directory = sys.argv[sys.argv.index('--ffmpeg-dir') + 1] if '--ffmpeg-dir' in sys.argv else ''
    tools = Toolchain.discover(directory)
    stream = io.StringIO()

    class Tests(unittest.TestCase):
        def setUp(self):
            self.temp = tempfile.TemporaryDirectory(prefix='optimizer-tests-')
            self.root = Path(self.temp.name).resolve()
            self.source = self.root / '中文 源目录'
            self.source.mkdir()
            self.output = self.root / '输出 不覆盖'
            self.cancel = threading.Event()

        def test_dsd_roundtrip(self):
            import numpy as np
            import soundfile as sf
            from mutagen.dsf import DSF
            from flac_optimizer import soxr_filter
            src = self.source / '左右.flac'
            t = np.arange(44100) / 44100
            signal = np.column_stack([.98*np.sin(2*np.pi*t*f) for f in (1000, 5000)])
            sf.write(src, signal, 44100, subtype='PCM_24')
            song = FLAC(src)
            song['title'] = ['左右测试']
            song.save()
            for m in (64, 128):
                folder = self.root / str(m)
                plan = scan(self.source, folder, tools, self.cancel, dsd_multiplier=m)
                report = Optimizer(tools).run(plan)
                self.assertEqual(report['counts'], {'已转换':1}, report['failed_files'])
                dsf = folder / '左右.dsf'
                a = DSF(dsf)
                self.assertEqual((a.info.sample_rate,a.info.channels,a.info.length), (44100*m,2,1))
                self.assertEqual(str(a['TIT2']), '左右测试')
                pcm = subprocess.check_output([tools.ffmpeg,'-v','error','-i',str(dsf),'-af',soxr_filter(44100),
                                               '-f','f32le','-'], creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                y = np.frombuffer(pcm, '<f4').reshape(-1,2)
                self.assertEqual(y.shape,signal.shape)
                for c, frequency in enumerate((1000,5000)):
                    spectrum = abs(np.fft.rfft(y[:,c]*np.hanning(len(y))))
                    self.assertEqual(spectrum.argmax(),frequency)
                    self.assertAlmostEqual(spectrum.max()*4/len(y),.49,places=2)
                    spectrum[frequency-3:frequency+4] = 0
                    self.assertLess(np.linalg.norm(spectrum[:20000]) / len(y), .0001)
                again = scan(self.source,folder,tools,self.cancel,dsd_multiplier=m)
                self.assertEqual(again.summary(),{'跳过':1})
                self.assertEqual(scan(self.source,folder,tools,self.cancel,dsd_multiplier=192-m).summary(),{'冲突':1})
                copy = scan(folder,self.root/f'copy{m}',tools,self.cancel,dsd_multiplier=m)
                self.assertEqual(copy.summary(),{'复制':1})
                self.assertEqual(Optimizer(tools).run(copy)['counts'],{'已复制':1})
                self.assertEqual(dsf.read_bytes(),(Path(copy.output)/dsf.name).read_bytes())
                for kind, kwargs in [('cd',{}),('hi',dict(target_rate=96000)),('aac',dict(aac_kbps=128))]:
                    dst = self.root/f'{kind}{m}'
                    plan = scan(folder,dst,tools,self.cancel,**kwargs)
                    result = Optimizer(tools).run(plan)
                    self.assertEqual(result['counts'],{'已转换':1},result['failed_files'])
                    if kind != 'aac':
                        flac = FLAC(dst/'左右.flac')
                        self.assertEqual(flac.info.bits_per_sample,16 if kind=='cd' else 24)
                        self.assertEqual(flac['title'],['左右测试'])
                shutil.copyfile(dsf, self.source/'左右.dsf')
                cross_src = self.root / f'cross-src{m}'
                cross_src.mkdir(exist_ok=True)
                shutil.copyfile(dsf, cross_src / '左右.dsf')
                other = 128 if m == 64 else 64
                cross = scan(cross_src, self.root / f'cross{m}', tools, self.cancel, dsd_multiplier=other)
                self.assertEqual(cross.jobs[0].action, '冲突' if m == 64 else '转换')
                self.assertEqual(scan(self.source,self.output,tools,self.cancel).summary(),{'冲突':2})
                (self.source/'左右.dsf').unlink()
            (self.source/'坏.dsf').write_bytes(dsf.read_bytes()[:-100])
            self.assertEqual(scan(self.source,self.output,tools,self.cancel).summary().get('失败'),1)

        def test_dsd128_inband_noise_and_cache(self):
            import numpy as np
            import soundfile as sf
            from benchmark_dsd import measure
            t = np.arange(96000)/96000
            sf.write(self.source/'tone.flac', .89*np.sin(2*np.pi*1000*t), 96000, subtype='PCM_24')
            plan = scan(self.source,self.output,tools,self.cancel,dsd_multiplier=128)
            self.assertEqual(plan.policy(plan.jobs[0]),'dsf-128-sdm5-v2')
            result = Optimizer(tools).run(plan)
            self.assertEqual(result['counts'],{'已转换':1},result['failed_files'])
            audible, ultrasonic, high = measure(self.output/'tone.dsf',5644800,1000)
            self.assertLess(audible,-138)
            self.assertLess(ultrasonic,-88)
            self.assertLess(high,-54)
            idx = self.output/'.flac-optimizer-index.json'
            data = json.loads(idx.read_text(encoding='utf-8-sig'))
            data['tone.dsf']['policy'] = 'dsf-128-sdm5-v1'
            save_settings(idx,data)
            self.assertEqual(scan(self.source,self.output,tools,self.cancel,dsd_multiplier=128).summary(),{'冲突':1})
            copy = scan(self.output,self.root/'copy128',tools,self.cancel,dsd_multiplier=128)
            self.assertEqual(copy.policy(copy.jobs[0]),'dsf-128-sdm5-v1')

        def test_dsd_verified_flac_tail_and_bad_md5(self):
            for bits, m in ((16,64), (24,128)):
                src = self.root/f'tail{bits}'
                src.mkdir()
                path = synthesize(src/'tail.flac', seconds=.3, bits=bits, rate=48000)
                with path.open('ab') as stream:
                    stream.write(b'extra-container-data')
                before = sha256(path,self.cancel)
                target = self.root/f'out{m}'
                plan = scan(src,target,tools,self.cancel,dsd_multiplier=m)
                result = Optimizer(tools).run(plan)
                self.assertEqual(result['counts'],{'已转换':1},result['failed_files'])
                self.assertEqual(sha256(path,self.cancel),before)
                raw = bytearray(path.read_bytes())
                self.assertEqual(raw[:4],b'fLaC')
                raw[26] ^= 1  # corrupt STREAMINFO MD5, keep audio intact
                path.write_bytes(raw)
                bad = self.root/f'bad{m}'
                result = Optimizer(tools).run(scan(src,bad,tools,self.cancel,dsd_multiplier=m))
                self.assertEqual(result['counts'],{'失败':1})
                self.assertIn('MD5',result['failed_files'][0]['detail'])
                self.assertFalse(list(bad.glob('*.dsf')))
                self.assertFalse(list(bad.glob('*.part')))

        def test_dsd_subbyte_final_block(self):
            from dsd_audio import ENCODER
            from mutagen.dsf import DSF
            for rate in (2822400,5644800):
                for tail in (0,1,5,7,8,9):
                    path = self.root/'edge.dsf'
                    path.touch()
                    frames = 32768*10 + tail
                    subprocess.run([str(ENCODER),str(rate),'2',str(path)],check=True,
                                   input=bytes(frames*8),creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                    length = round(DSF(path).info.length * rate)
                    self.assertEqual(length,32768*10+(8 if 0<tail<8 else tail))
                    _run([tools.ffmpeg,'-v','error','-xerror','-i',path,'-map','0:a:0','-f','null','-'],self.cancel)

        def test_dsd_mono_ogg_cancel(self):
            import numpy as np
            import soundfile as sf
            src = self.source / 'mono.ogg'
            sf.write(src, np.zeros(48000), 48000, format='OGG', subtype='VORBIS')
            with self.assertRaises(ValueError):
                scan(self.source,self.output,tools,self.cancel,dsd_multiplier=64,aac_kbps=256)
            plan = scan(self.source,self.output,tools,self.cancel,dsd_multiplier=128)
            result = Optimizer(tools).run(plan)
            self.assertEqual(result['counts'],{'已转换':1},result['failed_files'])
            plan = scan(self.source,self.root/'stop',tools,self.cancel,dsd_multiplier=64)
            def emit(kind, data):
                if kind=='progress':
                    self.cancel.set()
            result = Optimizer(tools,self.cancel,emit).run(plan)
            self.assertEqual(result['counts'],{'取消':1})
            self.assertFalse(list(Path(plan.output).glob('*.part')))
            self.assertFalse(list(Path(plan.output).glob('*.dsf')))

        def tearDown(self):
            import gc
            gc.collect()  # destroy Tk-linked objects on the main thread
            self.temp.cleanup()

        def run_batch(self, workers=8):
            plan = scan(self.source, self.output, tools, self.cancel)
            return plan, Optimizer(tools, self.cancel, workers=workers).run(plan)

        def test_decision_all_rates_and_invalid(self):
            for f, expected in [(1,1),(22050,22050),(32000,32000),(44100,44100),(44101,44100),(48000,44100),
                                (48001,44100),(64000,44100),(88200,44100),(96000,44100),(128000,44100),
                                (176400,44100),(192000,44100),(352800,44100),(384000,44100)]:
                self.assertEqual(target_sample_rate(f), expected)
            for f in [0,-1,True,False,None,48000.,'96000']:
                with self.assertRaises(ValueError):target_sample_rate(f)
            for ceiling in (44100,48000,96000):
                for rate in (32000,44100,48000,88200,96000,176400,192000):
                    self.assertEqual(target_sample_rate(rate,ceiling),min(rate,ceiling))
            for ceiling in (0,88200,True,48000.,'44100'):
                with self.assertRaises(ValueError):target_sample_rate(192000,ceiling)

        def test_aac_profiles_flac_ogg_and_incremental(self):
            from mutagen.mp4 import MP4
            from flac_optimizer import _probe_stream
            flac = synthesize(self.source / '中文.flac', rate=192000, bits=24, seconds=3, tags=True)
            mono = synthesize(self.root / 'mono.flac', rate=32000, bits=16, seconds=3, channels=1)
            # Two lossless sources exercise AAC encoding itself; low-bitrate Ogg
            # grow-protection (verbatim copy) is covered by the dedicated test.
            flac2 = synthesize(self.source / 'mono.flac', rate=48000, bits=24, seconds=3, channels=1)
            hashes = {p: sha256(p, self.cancel) for p in (flac, flac2)}
            bitrates = {}
            for kbps in (128, 192, 256, 320):
                target = self.output.with_name(f'aac-{kbps}')
                plan = scan(self.source, target, tools, self.cancel, aac_kbps=kbps)
                self.assertEqual(plan.summary(), {'转换': 2})
                result = Optimizer(tools, self.cancel, workers=2).run(plan)
                self.assertEqual(result['counts'], {'已转换': 2}, result)
                for name in ('中文.m4a', 'mono.m4a'):
                    stream, container = _probe_stream(target / name, tools, self.cancel)
                    self.assertEqual((stream['codec_name'], stream['profile'], stream['sample_rate'], stream['channels']),
                                     ('aac', 'LC', '48000', 2))
                    self.assertIn('m4a', container['format_name'])
                    self.assertAlmostEqual(float(stream['duration']), 3, delta=.15)
                track = MP4(target / '中文.m4a')
                self.assertEqual(track['©nam'], FLAC(flac)['title'])
                self.assertEqual(bytes(track['covr'][0]), FLAC(flac).pictures[0].data)
                bitrates[kbps] = track.info.bitrate
                self.assertEqual(scan(self.source, target, tools, self.cancel, aac_kbps=kbps).summary(), {'跳过': 2})
                other = 256 if kbps == 128 else 128
                self.assertEqual(scan(self.source, target, tools, self.cancel, aac_kbps=other).summary(), {'冲突': 2})
            self.assertGreater(bitrates[192], bitrates[128])
            self.assertGreater(bitrates[256], bitrates[192])
            self.assertGreater(bitrates[320], bitrates[256])
            self.assertEqual({p: sha256(p, self.cancel) for p in hashes}, hashes)
            synthesize(self.source / 'mono.flac', rate=44100, seconds=.1)
            self.assertEqual(scan(self.source, self.output, tools, self.cancel, aac_kbps=128).summary(),
                             {'转换': 2})

        def test_would_grow_low_bitrate_aac_becomes_copy(self):
            from flac_optimizer import would_grow, Job, AudioInfo
            def job_with(kbps, kind='ogg'):
                dur = 240
                size = int(kbps * 1000 * dur / 8)
                return Job('x.ogg', kind, size, info=AudioInfo(48000, 16, 2, 'stereo', dur, 0))
            # Low-bitrate lossy source sent to a higher AAC tier would inflate.
            low = job_with(64)
            self.assertTrue(would_grow(low, 128, 0, 48000, False))
            self.assertTrue(would_grow(low, 320, 0, 48000, False))
            # DSD output is exempt regardless of source bitrate.
            self.assertFalse(would_grow(low, 0, 64, 48000, False))
            # Lossless/high-bitrate source: AAC re-encode shrinks, so convert.
            high = job_with(1200, 'flac')
            high.relative = 'x.flac'
            self.assertFalse(would_grow(high, 320, 0, 48000, False))
            # Missing duration/size never claims growth.
            self.assertFalse(would_grow(Job('x', 'ogg', 0, info=AudioInfo(48000,16,2,'stereo',0,0)), 320, 0, 48000, False))

        def test_low_bitrate_ogg_to_aac_copies_source_verbatim(self):
            from flac_optimizer import _probe_stream
            # A tiny low-bitrate Ogg: re-encoding to 320k AAC would grow it.
            mono = synthesize(self.root / 'tiny.flac', rate=32000, bits=16, seconds=4, channels=1)
            ogg = self.source / 'tiny.ogg'
            _run([tools.ffmpeg, '-v', 'error', '-i', mono, '-c:a', 'libvorbis', '-q:a', '0', ogg], self.cancel)
            src_hash = sha256(ogg, self.cancel)
            plan = scan(self.source, self.output, tools, self.cancel, aac_kbps=320)
            self.assertEqual(plan.summary(), {'复制': 1})
            job = plan.jobs[0]
            self.assertTrue(job.grow_copy)
            self.assertEqual(Path(job.destination).suffix, '.ogg')
            result = Optimizer(tools, self.cancel, workers=2).run(plan)
            self.assertEqual(result['counts'], {'已复制': 1}, result)
            out = self.output / 'tiny.ogg'
            self.assertTrue(out.exists())
            self.assertEqual(sha256(out, self.cancel), src_hash)
            # Re-scan must skip the verbatim copy without trying AAC validation.
            self.assertEqual(scan(self.source, self.output, tools, self.cancel, aac_kbps=320).summary(), {'跳过': 1})

        def test_aac_rate_options_and_coder_selection(self):
            import flac_optimizer as mod
            from flac_optimizer import _probe_stream
            synthesize(self.source / '歌.flac', rate=96000, bits=24, seconds=.6, tags=True)
            policies = {
                (128, 48000): 'aac-lc-48000-stereo-128-nmr-abr-v3',
                (128, 44100): 'aac-lc-44100-stereo-128-nmr-abr-v3',
                (256, 48000): 'aac-lc-48000-stereo-256-nmr-abr-v3',
                (256, 44100): 'aac-lc-44100-stereo-256-nmr-abr-v3',
                (320, 48000): 'aac-lc-48000-stereo-320-nmr-abr-v3',
                (320, 44100): 'aac-lc-44100-stereo-320-nmr-abr-v3',
            }
            with self.assertRaises(ValueError):
                scan(self.source, self.output, tools, self.cancel, aac_kbps=128, aac_rate=32000)
            for (kbps, rate), expected_policy in policies.items():
                target = self.root / f'aac-{kbps}-{rate}'
                plan = scan(self.source, target, tools, self.cancel, aac_kbps=kbps, aac_rate=rate)
                self.assertEqual(plan.policy(), expected_policy)
                self.assertEqual(plan.aac_rate, rate)
                self.assertIn(f'{rate / 1000:g} kHz', plan.profile())
                recorded = []
                original = mod._run
                def capture(args, *a, **kw):
                    recorded.append([str(x) for x in args])
                    return original(args, *a, **kw)
                with patch('flac_optimizer._run', side_effect=capture):
                    result = Optimizer(tools, self.cancel, workers=2).run(plan)
                self.assertEqual(result['counts'], {'已转换': 1}, result['failed_files'])
                self.assertEqual(result['aac_rate'], rate)
                self.assertEqual(result['aac_coder'], 'nmr')
                self.assertEqual(result['aac_rc'], 'abr')
                self.assertEqual(result['aac_nmr_speed'], 0)
                encodes = [a for a in recorded if '-c:a' in a and 'aac' in a]
                self.assertTrue(encodes)
                self.assertEqual([a[a.index('-aac_coder') + 1] for a in encodes], ['nmr'])
                self.assertEqual([a[a.index('-aac_rc') + 1] for a in encodes], ['abr'])
                self.assertEqual([a[a.index('-aac_nmr_speed') + 1] for a in encodes], ['0'])
                stream, _ = _probe_stream(target / '歌.m4a', tools, self.cancel)
                self.assertEqual((stream['codec_name'], stream['profile'], int(stream['sample_rate']), int(stream['channels'])),
                                 ('aac', 'LC', rate, 2))
                self.assertEqual(scan(self.source, target, tools, self.cancel, aac_kbps=kbps, aac_rate=rate).summary(), {'跳过': 1})
                other_rate = 44100 if rate == 48000 else 48000
                self.assertEqual(scan(self.source, target, tools, self.cancel, aac_kbps=kbps, aac_rate=other_rate).summary(), {'冲突': 1})

        def test_aac_anticlip_measures_resampled_peak_and_attenuates(self):
            import numpy as np
            import soundfile as sf
            from flac_optimizer import _run as run_cmd
            hz = 192000
            rng = np.random.default_rng(20261218)
            samples = rng.uniform(-1, 1, (hz, 2))
            sf.write(self.source / '满刻度.flac', samples, hz, subtype='PCM_24')
            plan = scan(self.source, self.output, tools, self.cancel, aac_kbps=128)
            result = Optimizer(tools, self.cancel, workers=1).run(plan)
            self.assertEqual(result['counts'], {'成功但有警告': 1}, result['failed_files'])
            self.assertEqual(result['anticlip_files'], 1)
            row = result['results'][0]
            self.assertGreater(row['audio']['resampled_peak'], 1)
            self.assertIn('resampled_minimum', row['audio'])
            self.assertIn('resampled_maximum', row['audio'])
            self.assertGreater(row['audio']['attenuation_db'], 0)
            self.assertLess(row['audio']['gain'], 1)
            self.assertLessEqual(row['audio']['decoded_peak'], 1.0)
            self.assertGreaterEqual(row['audio']['encode_attempts'], 1)
            self.assertIn('防削波', row['detail'])
            pcm_path = self.root / 'decoded.f32'
            run_cmd([tools.ffmpeg, '-v', 'error', '-i', str(self.output / '满刻度.m4a'),
                     '-f', 'f32le', str(pcm_path)], self.cancel)
            decoded = np.fromfile(pcm_path, dtype='<f4')
            self.assertLessEqual(float(np.max(np.abs(decoded))), 1.01)
            # Disabling anti-clipping skips measurement and attenuation.
            off = self.root / '关闭防削波'
            plan2 = scan(self.source, off, tools, self.cancel, aac_kbps=128)
            result2 = Optimizer(tools, self.cancel, workers=1, auto_anticlip=False).run(plan2)
            self.assertEqual(result2['counts'], {'已转换': 1}, result2['failed_files'])
            self.assertEqual(result2['results'][0]['audio'], {})

        def test_aac_two_pass_drift_is_rejected(self):
            import flac_optimizer as mod
            synthesize(self.source / 'drift.flac', rate=96000, bits=24, seconds=.2)
            original = mod.measure_float
            def bad_measurement(*a, **kw):
                result = original(*a, **kw)
                result['float_sha256'] = '0' * 64
                return result
            plan = scan(self.source, self.output, tools, self.cancel, aac_kbps=128)
            with patch('flac_optimizer.measure_float', side_effect=bad_measurement):
                result = Optimizer(tools, self.cancel, workers=1).run(plan)
            self.assertEqual(result['counts'], {'失败': 1})
            self.assertIn('两遍', result['results'][0]['detail'])
            self.assertFalse(list(self.output.rglob('*.part')))

        def test_aac_surround_layout_routing_and_stereo_isolation(self):
            import numpy as np
            import soundfile as sf
            from flac_optimizer import _probe_stream

            hz = 44100
            wave = .25 * np.sin(2 * np.pi * 440 * np.arange(hz) / hz)
            # Common and opposite-phase sections independently exercise the center and rears.
            samples = np.concatenate([np.column_stack([wave, wave]), np.column_stack([wave, -wave])])
            sf.write(self.source / '上混.flac', samples, hz, subtype='PCM_16')
            plan = scan(self.source, self.output, tools, self.cancel, aac_kbps=256, aac_surround=True)
            result = Optimizer(tools, self.cancel).run(plan)
            self.assertEqual(result['counts'], {'已转换': 1}, result)
            target = self.output / '上混.m4a'
            stream, _ = _probe_stream(target, tools, self.cancel)
            self.assertEqual((stream['profile'], stream['sample_rate'], stream['channels'], stream['channel_layout']),
                             ('LC', '48000', 5, '5.0'))
            self.assertLessEqual(int(stream['bit_rate']), 280000)
            self.assertGreater(int(stream['bit_rate']), 100000)
            pcm = self.root / 'decoded.f32'
            _run([tools.ffmpeg, '-v', 'error', '-i', target, '-f', 'f32le', pcm], self.cancel)
            decoded = np.fromfile(pcm, dtype='<f4').reshape(-1, 5)
            common = np.std(decoded[hz//4:hz*3//4], axis=0)
            difference = np.std(decoded[hz*5//4:hz*7//4], axis=0)
            self.assertTrue(np.all(common[:3] > .08), common)
            self.assertTrue(np.all(common[3:] < .005), common)
            self.assertLess(difference[2], .005)
            self.assertTrue(np.all(difference[3:] > .05), difference)
            self.assertEqual(scan(self.source, self.output, tools, self.cancel, aac_kbps=256,
                                  aac_surround=True).summary(), {'跳过': 1})
            self.assertEqual(scan(self.source, self.output, tools, self.cancel, aac_kbps=128).summary(), {'冲突': 1})
            self.assertEqual(scan(self.source, self.output, tools, self.cancel, aac_kbps=128,
                                  aac_surround=True).summary(), {'冲突': 1})
            low_output = self.root / 'aac-5.0-128'
            low = scan(self.source, low_output, tools, self.cancel, aac_kbps=128, aac_surround=True)
            self.assertEqual(low.policy(), 'aac-lc-48000-5.0-back-128-nmr-abr-v3')
            self.assertEqual(Optimizer(tools, self.cancel).run(low)['counts'], {'已转换': 1})
            low_stream, _ = _probe_stream(low_output / '上混.m4a', tools, self.cancel)
            self.assertEqual(low_stream['channel_layout'], '5.0')
            self.assertGreater(int(stream['bit_rate']), int(low_stream['bit_rate']))

        def test_binary_copies_all_lower_rates(self):
            for rate in [22050,32000,44100]:
                synthesize(self.source / f'{rate}.flac',rate=rate,bits=16,seconds=.1)
            _, result = self.run_batch()
            self.assertEqual(result['counts'],{'已复制':3})
            for p in self.source.glob('*.flac'):
                self.assertEqual(sha256(p,self.cancel),sha256(self.output/p.name,self.cancel))

        def test_cd_profile_same_rate_and_low_rate_high_depth(self):
            for rate in (32000,44100):
                synthesize(self.source/f'{rate}-24.flac',rate=rate,bits=24,seconds=.15,tags=True)
            synthesize(self.source/'cd-16.flac',rate=44100,bits=16,seconds=.15)
            plan,result=self.run_batch()
            self.assertEqual(result['counts'],{'已转换':2,'已复制':1},result)
            for job in plan.jobs:
                output=self.output/job.relative
                info=probe(output,tools,self.cancel)
                self.assertEqual((info.rate,info.bits,info.samples),(job.info.rate,16,job.info.samples))
                self.assertEqual(metadata(self.source/job.relative),metadata(output))
            rows={r['relative']:r for r in result['results']}
            self.assertIn('TPDF',rows['44100-24.flac']['audio']['dither'])
            self.assertTrue(rows['44100-24.flac']['audio']['pcm_verified'])
            self.assertEqual(rows['44100-24.flac']['audio']['gain'],1.)
            import numpy as np
            import soundfile as sf
            before,_=sf.read(str(self.source/'44100-24.flac'),dtype='float64',always_2d=True)
            after,_=sf.read(str(self.output/'44100-24.flac'),dtype='float64',always_2d=True)
            error=(after-before)*(1<<15)
            self.assertLessEqual(float(np.max(np.abs(error))),1.5)
            self.assertLess(float(np.sqrt(np.mean(error**2))),.6)
            self.assertEqual(sha256(self.source/'cd-16.flac',self.cancel),sha256(self.output/'cd-16.flac',self.cancel))

        def test_two_44100_profiles_have_distinct_bits_and_incremental_identity(self):
            for rate in (44100,96000):
                synthesize(self.source/f'{rate}-24.flac',rate=rate,bits=24,seconds=.15,tags=True)
            for cd in (False,True):
                output=self.root/f'44100-{cd}'
                plan=scan(self.source,output,tools,self.cancel,target_rate=44100,cd_16bit=cd)
                result=Optimizer(tools).run(plan)
                self.assertEqual(result['counts'],{'已转换':2} if cd else {'已复制':1,'已转换':1},result)
                self.assertEqual(result['cd_16bit'],cd)
                for job in plan.jobs:
                    info=probe(output/job.relative,tools,self.cancel)
                    self.assertEqual((info.rate,info.bits),(44100,16 if cd else 24))
                    self.assertEqual(metadata(self.source/job.relative),metadata(output/job.relative))
                repeat=scan(self.source,output,tools,self.cancel,target_rate=44100,cd_16bit=cd)
                self.assertEqual(repeat.summary(),{'跳过':2})
                other=scan(self.source,output,tools,self.cancel,target_rate=44100,cd_16bit=not cd)
                self.assertEqual(other.summary(),{'冲突':2})
                if not cd:
                    self.assertEqual(sha256(self.source/'44100-24.flac',self.cancel),sha256(output/'44100-24.flac',self.cancel))
                    row=next(r for r in result['results'] if r['relative']=='96000-24.flac')
                    self.assertEqual(row['audio']['dither'],'none')
            for bits in (8,16,24,32):
                self.assertEqual(target_bit_depth(bits,44100,False),bits)

        def test_real_32bit_flac_to_16_and_other_profiles_preserve_32(self):
            import numpy as np
            data=np.random.default_rng(42).integers(-(1<<29),1<<29,size=(4410,2),dtype=np.int32).astype('<i4')
            p=self.source/'real-32.flac'
            _run([tools.ffmpeg,'-v','error','-f','s32le','-ar','44100','-ac','2','-i','pipe:0',
                  '-c:a','flac','-sample_fmt','s32','-bits_per_raw_sample','32','-strict','experimental',
                  '-f','flac',p],self.cancel,input_blocks=iter([data.tobytes()]))
            self.assertEqual(probe(p,tools,self.cancel).bits,32)
            self.assertEqual(_pcm_stats(p,self.cancel,details=True,tools=tools)['pcm_sha256'],__import__('hashlib').sha256(data.tobytes()).hexdigest())
            _,result=self.run_batch()
            self.assertEqual(result['counts'],{'已转换':1},result)
            self.assertEqual(probe(self.output/p.name,tools,self.cancel).bits,16)
            self.assertEqual(result['results'][0]['audio']['source_bits'],32)
            for ceiling in (48000,96000):
                output=self.root/f'preserve-{ceiling}'
                result=Optimizer(tools).run(scan(self.source,output,tools,self.cancel,target_rate=ceiling))
                self.assertEqual(result['counts'],{'已复制':1},result)
                self.assertEqual(sha256(output/p.name,self.cancel),sha256(p,self.cancel))
            # Also verify genuine 32bit output when a higher-rate source must
            # be resampled in the two preserve-depth profiles.
            p.unlink()
            _run([tools.ffmpeg,'-v','error','-f','s32le','-ar','192000','-ac','2','-i','pipe:0',
                  '-c:a','flac','-sample_fmt','s32','-bits_per_raw_sample','32','-strict','experimental',
                  '-f','flac',p],self.cancel,input_blocks=iter([data.tobytes()]))
            for ceiling in (48000,96000):
                output=self.root/f'resample32-{ceiling}'
                result=Optimizer(tools).run(scan(self.source,output,tools,self.cancel,target_rate=ceiling))
                self.assertEqual(result['counts'],{'已转换':1},result)
                info=probe(output/p.name,tools,self.cancel)
                self.assertEqual((info.rate,info.bits),(ceiling,32))

        def test_tpdf_silence_statistics_stereo_independence_and_repeatability(self):
            import numpy as np
            import soundfile as sf
            p=self.source/'silence.flac'
            sf.write(str(p),np.zeros((44100,2)),44100,subtype='PCM_24')
            _,result=self.run_batch()
            self.assertEqual(result['counts'],{'已转换':1},result)
            actual,_=sf.read(str(self.output/p.name),dtype='int16',always_2d=True)
            self.assertLess(abs(float(actual.mean())),.02)
            self.assertGreater(float(actual.std()),.47)
            self.assertLess(float(actual.std()),.53)
            self.assertTrue(set(np.unique(actual))=={-1,0,1})
            self.assertLess(abs(float(np.corrcoef(actual.T)[0,1])),.03)
            second=self.root/'repeat-tpdf'
            repeat=Optimizer(tools).run(scan(self.source,second,tools,self.cancel))
            self.assertEqual(repeat['counts'],{'已转换':1},repeat)
            other,_=sf.read(str(second/p.name),dtype='int16',always_2d=True)
            np.testing.assert_array_equal(actual,other)

        def test_tpdf_headroom_guards_positive_negative_fullscale(self):
            import numpy as np
            import soundfile as sf
            for sign in (-1,1):
                sf.write(str(self.source/f'full-{sign}.flac'),np.full((4410,2),sign,dtype='float64'),44100,subtype='PCM_24')
            _,result=self.run_batch()
            self.assertEqual(result['counts'],{'已转换':2},result)
            for row in result['results']:
                self.assertGreater(row['audio']['gain'],.9998)
                self.assertLess(row['audio']['gain'],1.)
                self.assertEqual(row['audio']['dither_headroom_lsb'],1)
                self.assertTrue(row['audio']['pcm_verified'])

        def test_high_rates_and_bits(self):
            for rate in [48000,64000,88200,96000,128000,176400,192000,352800,384000]:
                for bits in [16,24]:synthesize(self.source/f'{rate}-{bits}.flac',rate=rate,bits=bits,seconds=.12)
            plan,result = self.run_batch(8)
            self.assertEqual(result['counts'],{'已转换':18},result)
            for job in plan.jobs:
                i=probe(self.output/job.relative,tools,self.cancel)
                self.assertEqual((i.rate,i.bits,i.channels),(target_sample_rate(job.info.rate),target_bit_depth(job.info.bits),2))
                self.assertAlmostEqual(i.duration,job.info.duration,places=3)

        def test_mono_and_multichannel_layout(self):
            for channels in [1,6]:synthesize(self.source/f'{channels}.flac',seconds=.1,channels=channels)
            plan,result=self.run_batch()
            self.assertEqual(result['counts'],{'已转换':2},result)
            for job in plan.jobs:
                self.assertEqual(probe(self.output/job.relative,tools,self.cancel).layout,job.info.layout)

        def test_metadata_picture_and_sidecars(self):
            p=synthesize(self.source/'子目录'/'歌 手 - 中文歌曲.flac',seconds=.1,tags=True)
            (p.parent/(p.stem+'.lrc')).write_text('[00:00]中文歌词',encoding='utf-8')
            (p.parent/'cover.jpg').write_bytes(b'unchanged cover bytes')
            (p.parent/'unrelated.jpg').write_bytes(b'not copied')
            (p.parent/'other.lrc').write_bytes(b'not copied')
            (p.parent/'notes.txt').write_bytes(b'not copied')
            _,r=self.run_batch()
            self.assertEqual(r['counts'],{'已转换':1,'已复制':2},r)
            target=self.output/p.relative_to(self.source)
            self.assertEqual(metadata(p),metadata(target))
            self.assertEqual((target.parent/'cover.jpg').read_bytes(),b'unchanged cover bytes')
            self.assertFalse((target.parent/'unrelated.jpg').exists())
            self.assertFalse((target.parent/'other.lrc').exists())

        def test_originals_unchanged_and_incremental_validation(self):
            p=synthesize(self.source/'song.flac',seconds=.1,tags=True)
            before=sha256(p,self.cancel)
            _,r=self.run_batch()
            self.assertEqual(r['counts'],{'已转换':1})
            _,r=self.run_batch()
            self.assertEqual(r['counts'],{'跳过':1})
            self.assertEqual(r['saved_bytes'],0) # no fake savings for skipped files
            self.assertEqual(sha256(p,self.cancel),before)
            f=FLAC(p);f['comment']=['changed'];f.save()
            plan=scan(self.source,self.output,tools,self.cancel)
            self.assertEqual(plan.jobs[0].action,'冲突')

        def test_existing_and_changed_output_never_overwritten(self):
            synthesize(self.source/'song.flac',seconds=.1)
            self.output.mkdir()
            target=self.output/'song.flac';target.write_bytes(b'keep this')
            _,r=self.run_batch()
            self.assertEqual(r['counts'],{'冲突':1})
            self.assertEqual(target.read_bytes(),b'keep this')

        def test_preview_stale_and_racing_destination(self):
            p=synthesize(self.source/'song.flac',seconds=.1)
            plan=scan(self.source,self.output,tools,self.cancel)
            f=FLAC(p);f['comment']=['changed after preview'];f.save()
            r=Optimizer(tools,self.cancel).run(plan)
            self.assertEqual(r['counts'],{'失败':1})
            plan=scan(self.source,self.output,tools,self.cancel)
            self.output.mkdir(exist_ok=True);target=self.output/p.name;target.write_bytes(b'race winner')
            r=Optimizer(tools,self.cancel).run(plan)
            self.assertEqual(r['counts'],{'冲突':1})
            self.assertEqual(target.read_bytes(),b'race winner')

        def test_corruption_does_not_abort_other_files(self):
            (self.source/'bad.flac').write_bytes(b'fLaC'+bytes(100))
            synthesize(self.source/'good.flac',seconds=.1)
            _,r=self.run_batch()
            self.assertEqual(r['counts'].get('失败'),1)
            self.assertEqual(r['counts'].get('已转换'),1)
            self.assertFalse((self.output/'bad.flac').exists())
            self.assertFalse(list(self.output.rglob('*.part')))

        def test_valid_header_corrupt_frames_copy_is_rejected(self):
            p=synthesize(self.source/'broken.flac',rate=44100,seconds=.3)
            data=bytearray(p.read_bytes());data[-20]^=255;p.write_bytes(data)
            _,r=self.run_batch()
            self.assertEqual(r['counts'],{'失败':1},r)
            self.assertFalse((self.output/p.name).exists())

        def test_verified_pcm_handles_container_trailer_without_copy_fallback(self):
            p=synthesize(self.source/'trailer.flac',seconds=.15)
            with p.open('ab') as file:file.write(b'non-audio trailer' * 20)
            _,result=self.run_batch()
            self.assertEqual(result['counts'],{'已转换':1},result)
            self.assertIn('libsndfile',result['results'][0]['audio']['decoder'])
            self.assertEqual(probe(self.output/p.name,tools,self.cancel).rate,44100)

        def test_real_filter_overshoot_is_measured_and_corrected(self):
            import numpy as np
            import soundfile as sf
            rate=192000
            data=np.tile(np.r_[np.full(4800,.99),np.full(4800,-.99)],4)
            sf.write(str(self.source/'fullscale.flac'),data,rate,subtype='PCM_24')
            plan,result=self.run_batch()
            self.assertNotIn('失败',result['counts'],result)
            audio=result['results'][0]['audio']
            self.assertGreater(audio['resampled_peak'],1.)
            self.assertLess(audio['gain'],1.)
            self.assertTrue(audio['pcm_verified'])
            self.assertLessEqual(audio['final_peak'],1.)
            self.assertGreater(result['max_attenuation_db'],1.)
            self.assertEqual(len(result['red_warnings']),1)
            self.assertEqual(result['counts'],{'成功但有警告':1})
            with patch('flac_optimizer.Optimizer._one', side_effect=AssertionError('must reuse')):
                repeated=Optimizer(tools).run(scan(self.source,self.output,tools,self.cancel))
            self.assertEqual(len(repeated['red_warnings']),1)
            disabled=self.root/'disabled'
            result=Optimizer(tools,auto_anticlip=False).run(scan(self.source,disabled,tools,self.cancel))
            self.assertEqual(result['counts'],{'失败':1})
            self.assertFalse(list(disabled.glob('*.flac')))
            self.assertFalse(list(disabled.glob('*.part')))

        def test_gain_endpoints_and_warning_boundaries(self):
            import math
            import numpy as np
            for bits in (16,24,32):
                positive=1-2.**(1-bits)
                self.assertEqual(attenuation_gain(-1,positive,bits),1.)
                self.assertEqual(attenuation_gain(-.7,.8,bits),1.)
                for low,high in [(-1.12,1.08),(-.5,1.3),(-1.4,.6)]:
                    gain=attenuation_gain(low,high,bits)
                    exact=min(1.,positive/high,-1/low)
                    self.assertAlmostEqual(gain,exact,places=14)
                    self.assertGreaterEqual(low*gain,-1.)
                    self.assertLessEqual(high*gain,positive)
                self.assertLess(attenuation_gain(-.5,1.,bits),1.)
            for value,expected in [(0.,''),(.27,''),(.43,''),(.499999,''),(.5,'notice'),(.73,'notice'),(.999999,'notice'),(1.,'red'),(1.36,'red')]:
                self.assertEqual(warning_level(value),expected)
            for low,high in [(float('nan'),1.),(-1.,float('inf')),(2.,1.)]:
                with self.assertRaises(ValueError):attenuation_gain(low,high,24)
            for notice,red in [(1,1),(-.1,1),(0,float('nan'))]:
                with self.assertRaises(ValueError):Optimizer(tools,notice_db=notice,red_db=red)

        def test_uniform_multichannel_gain_matches_independent_target_pcm(self):
            import hashlib
            import numpy as np
            import soundfile as sf
            signal=np.tile(np.r_[np.full(480,.99),np.full(480,-.99)],8)
            data=np.column_stack([signal,signal*.31,-signal*.73,signal*.12,signal*.4,signal*.6])
            source=self.source/'six.flac'
            sf.write(str(source),data,192000,subtype='PCM_24')
            info=probe(source,tools,self.cancel)
            floating=np.concatenate(list(_float_blocks(source,info,tools,self.cancel)))
            gain=attenuation_gain(float(floating.min()),float(floating.max()),16,1)
            seed=int(hashlib.sha256(floating.tobytes()).hexdigest()[:16],16)
            rng=np.random.Generator(np.random.PCG64(seed))
            noise=rng.random((*floating.shape,2))
            expected=np.rint(floating*gain*(1<<15)+noise[...,0]-noise[...,1]).astype('<i4')
            _,result=self.run_batch()
            self.assertNotIn('失败',result['counts'],result)
            actual,rate=sf.read(str(self.output/source.name),dtype='int32',always_2d=True)
            np.testing.assert_array_equal(actual>>16,expected)
            self.assertEqual(rate,44100)
            self.assertEqual(result['results'][0]['audio']['gain'],gain)

        def test_existing_full_scale_source_is_not_damage(self):
            import numpy as np
            import soundfile as sf
            p=self.source/'existing-fullscale.flac'
            sf.write(str(p),np.full((19200,2),-1.),192000,subtype='PCM_16')
            _,result=self.run_batch()
            self.assertNotIn('失败',result['counts'],result)
            self.assertGreater(result['results'][0]['audio']['source_full_scale_samples'],0)

        def test_pcm_mismatch_and_nonfinite_float_never_publish(self):
            import numpy as np
            import flac_optimizer as mod
            p=synthesize(self.source/'safe.flac',seconds=.1)
            original=mod._pcm_stats
            def mismatch(path,*args,**kwargs):
                result=original(path,*args,**kwargs)
                if Path(path).suffix=='.part' and isinstance(result,dict):result['pcm_sha256']='incorrect'
                return result
            with patch('flac_optimizer._pcm_stats',side_effect=mismatch):
                _,result=self.run_batch()
            self.assertEqual(result['counts'],{'失败':1})
            self.assertIn('目标PCM',result['results'][0]['detail'])
            for value in (float('nan'),float('inf')):
                with patch('flac_optimizer._float_blocks',return_value=iter([np.full((100,2),value)])):
                    _,result=self.run_batch()
                self.assertEqual(result['counts'],{'失败':1})
            self.assertFalse(list(self.output.rglob('*.flac')))
            self.assertFalse(list(self.output.rglob('*.part')))

        def test_two_pass_drift_is_rejected(self):
            import flac_optimizer as mod
            p=synthesize(self.source/'drift.flac',seconds=.1)
            original=mod.measure_float
            def bad_measurement(*a,**kw):
                result=original(*a,**kw);result['float_sha256']='0'*64;return result
            with patch('flac_optimizer.measure_float',side_effect=bad_measurement):
                _,result=self.run_batch()
            self.assertEqual(result['counts'],{'失败':1})
            self.assertIn('两遍',result['results'][0]['detail'])
            self.assertFalse(list(self.output.rglob('*.part')))

        def test_directory_overlap_both_directions(self):
            for out in [self.source,self.source/'nested',self.source.parent]:
                with self.assertRaises(ValueError):validate_roots(self.source,out)

        def test_junction_cannot_hide_overlap_or_escape(self):
            alias=self.root/'alias'
            if os.name=='nt':
                subprocess.run(['cmd','/c','mklink','/J',str(alias),str(self.source)],capture_output=True,check=True)
            else:alias.symlink_to(self.source,target_is_directory=True)
            try:
                with self.assertRaises(ValueError):validate_roots(self.source,alias/'out')
            finally:alias.rmdir() if os.name=='nt' else alias.unlink()
            p=synthesize(self.source/'sub'/'song.flac',seconds=.1)
            self.output.mkdir()
            outside=self.root/'elsewhere';outside.mkdir()
            alias=self.output/'sub'
            if os.name=='nt':subprocess.run(['cmd','/c','mklink','/J',str(alias),str(outside)],capture_output=True,check=True)
            else:alias.symlink_to(outside,target_is_directory=True)
            try:
                plan=scan(self.source,self.output,tools,self.cancel)
                self.assertEqual(plan.jobs[0].action,'失败')
                self.assertFalse(list(outside.iterdir()))
            finally:alias.rmdir() if os.name=='nt' else alias.unlink()

        def test_no_space_stops_safely(self):
            synthesize(self.source/'a.flac',seconds=.1)
            synthesize(self.source/'b.flac',seconds=.1)
            plan=scan(self.source,self.output,tools,self.cancel)
            with patch('flac_optimizer.shutil.disk_usage',return_value=type('Usage',(),{'free':0})()):
                r=Optimizer(tools,self.cancel,workers=1).run(plan)
            self.assertTrue(r['cancelled'])
            self.assertEqual(r['counts'].get('失败'),1)
            self.assertEqual(r['counts'].get('取消'),1)
            self.assertFalse(list(self.output.rglob('*.part')))

        def test_cancel_pending_and_active_children(self):
            for n in range(24):synthesize(self.source/f'{n}.flac',seconds=.1)
            plan=scan(self.source,self.output,tools,self.cancel)
            seen=[]
            def emit(kind,data):
                if kind=='started':
                    seen.append(data)
                    self.cancel.set()
            r=Optimizer(tools,self.cancel,emit,workers=16).run(plan)
            self.assertTrue(r['cancelled'])
            self.assertLessEqual(len(seen),16)
            self.assertEqual(sum(r['counts'].values()),24)
            self.assertFalse(list(self.output.rglob('*.part')))
            self.cancel.clear()
            timer=threading.Timer(.3,self.cancel.set);timer.start()
            start=time.monotonic()
            with self.assertRaises(Cancelled):
                _run([tools.ffmpeg,'-v','error','-re','-f','lavfi','-i','anullsrc=r=192000','-t','100','-f','null','-'],self.cancel)
            timer.join()
            self.assertLess(time.monotonic()-start,4)

        def test_pause_drains_active_file_then_resume_and_cancel_while_paused(self):
            for n in range(3):synthesize(self.source/f'{n}.flac',seconds=.15)
            plan=scan(self.source,self.output,tools,self.cancel)
            pause=threading.Event();ack=threading.Event();started=[];results=[];errors=[]
            def emit(kind,data):
                if kind=='started':
                    started.append(data)
                    if len(started)==1:pause.set()
                elif kind=='paused' and data:ack.set()
            def run():
                try:results.append(Optimizer(tools,self.cancel,emit,workers=1,pause=pause).run(plan))
                except Exception as exc:errors.append(exc)
            thread=threading.Thread(target=run);thread.start()
            try:
                self.assertTrue(ack.wait(15),'pause never acknowledged')
                self.assertEqual(len(started),1)
                self.assertTrue((self.output/started[0]).is_file())
                self.assertFalse(list(self.output.rglob('*.part')))
                # Once acknowledged, the scheduler cannot start queued files.
                self.assertFalse(self.cancel.wait(.12))
                self.assertEqual(len(started),1)
                pause.clear();thread.join(15)
                self.assertFalse(thread.is_alive())
                self.assertFalse(errors,errors)
                self.assertEqual(results[0]['counts'],{'已转换':3})
            finally:
                self.cancel.set();pause.clear();thread.join(15)
            self.cancel.clear();pause.set();ack.clear();results.clear();started.clear()
            plan=scan(self.source,self.root/'cancel-paused',tools,self.cancel)
            thread=threading.Thread(target=run);thread.start()
            try:
                self.assertTrue(ack.wait(5))
                self.cancel.set();thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(results[0]['counts'],{'取消':3})
                self.assertEqual(started,[])
            finally:
                self.cancel.set();pause.clear();thread.join(5)

        def test_pause_resume_can_change_workers(self):
            for n in range(6):
                synthesize(self.source / f'{n}.flac', seconds=.2)
            plan = scan(self.source, self.output, tools, self.cancel, workers=2)
            pause = threading.Event(); ack = threading.Event(); results = []; errors = []
            optimizer = Optimizer(tools, self.cancel, workers=1, pause=pause)
            active = [0]; peak = [0]; guard = threading.Lock()
            original_one = optimizer._one
            def counted(plan_arg, job):
                with guard:
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                try:
                    return original_one(plan_arg, job)
                finally:
                    with guard:
                        active[0] -= 1
            optimizer._one = counted
            def emit(kind, data):
                if kind == 'started' and not ack.is_set():
                    pause.set()
                elif kind == 'paused' and data:
                    ack.set()
            optimizer.emit = emit
            def run():
                try:
                    results.append(optimizer.run(plan))
                except Exception as exc:
                    errors.append(exc)
            thread = threading.Thread(target=run); thread.start()
            try:
                self.assertTrue(ack.wait(20), 'pause never acknowledged')
                self.assertEqual(peak[0], 1)
                with self.assertRaises(ValueError):
                    optimizer.set_workers(0)
                optimizer.set_workers(3)
                pause.clear(); thread.join(30)
                self.assertFalse(thread.is_alive())
                self.assertFalse(errors, errors)
                self.assertEqual(results[0]['counts'], {'已转换': 6})
                self.assertEqual(results[0]['workers'], 3)
                self.assertGreaterEqual(peak[0], 2)
            finally:
                self.cancel.set(); pause.clear(); thread.join(10)

        def test_pause_buttons_and_bounded_telemetry(self):
            import hifi_app as gui
            from ui_support import LatestEvents
            app=gui.Application();app.withdraw()
            try:
                page=app.optimizer
                page.batch_running=True;page._set_busy(True)
                self.assertEqual(str(page.worker_selector['state']),'disabled')
                page.pause_button.invoke()
                self.assertTrue(page.pause_event.is_set())
                self.assertEqual(page.pause_button['text'],'继续')
                page.events.put(('paused',True))
                page._poll()
                self.assertEqual(str(page.worker_selector['state']),'normal')
                calls=[]
                page.optimizer=type('FakeOptimizer',(),{'set_workers':lambda self,w:calls.append(w)})()
                page.workers.set(4)
                with patch.object(page,'persist'):
                    page.pause_button.invoke()
                self.assertFalse(page.pause_event.is_set())
                self.assertEqual(calls,[4])
                self.assertEqual(str(page.worker_selector['state']),'disabled')
                page.optimizer=None
                page.pause_button.invoke();page.stop()
                self.assertTrue(page.cancel.is_set());self.assertFalse(page.pause_event.is_set())
                queue=LatestEvents()
                for n in range(10000):queue.put(('progress',(f'{n%24}.flac',n/10000)))
                self.assertEqual(queue.qsize(),0)
                self.assertEqual(len(queue.latest),24)
                queue.put(('done',{}))
                self.assertEqual(len(queue.latest),0)
                self.assertEqual(queue.get_nowait()[0],'done')
                self.assertTrue(queue.empty())
            finally:app.destroy()

        def test_gui_poll_budget_and_exception_recovery_under_large_list(self):
            import hifi_app as gui
            from flac_optimizer import Job
            app=gui.Application();app.withdraw()
            try:
                page=app.optimizer
                for n in range(2000):page.events.put(('planned',Job(f'{n}.flac','flac',1,action='转换')))
                original=page.table.insert
                def slow_insert(*a,**kw):
                    time.sleep(.001)
                    return original(*a,**kw)
                with patch.object(page.table,'insert',side_effect=slow_insert):page._poll()
                self.assertGreater(len(page.rows),0)
                self.assertLess(len(page.rows),64)
                self.assertGreater(page.events.qsize(),1900)
                ticks=[]
                def heartbeat():
                    ticks.append(time.monotonic());app.after(10,heartbeat)
                heartbeat()
                page.batch_running=True;page._set_busy(True)
                app.after(25,page.pause_button.invoke)
                end=time.monotonic()+.25
                with patch.object(page.table,'insert',side_effect=slow_insert):
                    while time.monotonic()<end:app.update();time.sleep(.003)
                self.assertGreater(len(ticks),3)
                self.assertTrue(page.pause_event.is_set(),'pause button was starved by row updates')
                page.stop();page._set_busy(False)
                page.events=type(page.events)()
                page.events.put(('planned',None))
                page.events.put(('planned',Job('after-error.flac','flac',1,action='转换')))
                with patch('optimizer_gui.log_ui_error') as logged:
                    page._poll();self.assertTrue(logged.called)
                page._poll()
                self.assertIn('after-error.flac',page.rows)
            finally:app.destroy()

        def test_cancel_second_pass_reaps_resampler_and_encoder(self):
            synthesize(self.source/'cancel.flac',seconds=2.)
            plan=scan(self.source,self.output,tools,self.cancel)
            original=subprocess.Popen
            processes=[]
            def launch(*a,**kw):
                process=original(*a,**kw);processes.append(process);return process
            def emit(kind,data):
                if kind=='progress' and data[1]>.5:self.cancel.set()
            with patch('flac_optimizer.subprocess.Popen',side_effect=launch):
                result=Optimizer(tools,self.cancel,emit).run(plan)
            self.assertTrue(result['cancelled'])
            self.assertEqual(result['counts'],{'取消':1},result)
            self.assertTrue(all(p.poll() is not None for p in processes))
            self.assertFalse(list(self.output.rglob('*.part')))
            self.assertFalse(list(self.output.rglob('*.flac')))

        def test_missing_ffmpeg_and_unavailable_soxr(self):
            with self.assertRaises(ValueError):Toolchain.discover(str(self.root/'missing'))
            fake=self.root/'fake';fake.mkdir()
            (fake/'ffmpeg.exe').touch();(fake/'ffprobe.exe').touch()
            with patch('flac_optimizer._run',return_value='fake build without required resampler'):
                with self.assertRaisesRegex(ValueError,'SoXR'):Toolchain.discover(str(fake))

        def test_effective_encoder_limits_must_be_confirmed(self):
            import flac_optimizer as mod
            original=mod._run
            def unsafe_profile(*args,**kwargs):
                log=original(*args,**kwargs)
                if kwargs.get('include_stderr'):
                    log=log.replace('prediction order: 1, 12','prediction order: 1, 32')
                return log
            with patch('flac_optimizer._run',side_effect=unsafe_profile):
                with self.assertRaisesRegex(ValueError,'兼容限制'):
                    Toolchain.discover(str(Path(tools.ffmpeg).parent))

        def test_selected_files_only(self):
            a=synthesize(self.source/'a.flac',seconds=.1)
            synthesize(self.source/'b.flac',seconds=.1)
            plan=scan(self.source,self.output,tools,self.cancel,selected={a.resolve()})
            # Windows path canonicalization is case insensitive.
            if os.name=='nt':
                from flac_optimizer import canonical
                plan=scan(self.source,self.output,tools,self.cancel,selected={canonical(a)})
            self.assertEqual([j.relative for j in plan.jobs],['a.flac'])

        def test_workers_range_and_default(self):
            self.assertEqual(Optimizer(tools).workers,16)
            self.assertEqual(Optimizer(tools).compression,12)
            for workers in (24, 48, 64, 96, 128, 512):
                self.assertEqual(Optimizer(tools, workers=workers).workers, workers)
            for workers in (0, -1, True, 1.5):
                with self.assertRaises(ValueError):Optimizer(tools,workers=workers)

        def test_parallel_scan_reuses_probe_and_batches_index(self):
            from flac_optimizer import INDEX, canonical

            for name in ('a.flac', 'b.flac'):
                synthesize(self.source / name, seconds=.1, rate=44100, bits=16)
            overlap = threading.Barrier(2)
            source = canonical(self.source)

            def concurrent_probe(path, *args, **kwargs):
                if path.parent == source:
                    overlap.wait(timeout=5)
                return probe(path, *args, **kwargs)

            with patch('flac_optimizer.probe', side_effect=concurrent_probe) as probes:
                plan = scan(self.source, self.output, tools, self.cancel, workers=2)
                first = probes.call_count
                with patch('flac_optimizer.save_settings', wraps=save_settings) as writes:
                    result = Optimizer(tools, workers=96).run(plan)
                self.assertEqual(first, 2)
                self.assertEqual(probes.call_count, 4)  # Execution probes only the two outputs.
            self.assertEqual([job.relative for job in plan.jobs], ['a.flac', 'b.flac'])
            self.assertEqual(plan.categories['44100 Hz / 16 bit']['count'], 2)
            self.assertEqual(result['counts'], {'已复制': 2})
            self.assertEqual(writes.call_count, 1)
            self.assertEqual(set(json.loads((self.output / INDEX).read_text(encoding='utf-8'))),
                             {'a.flac', 'b.flac'})
            self.assertEqual(scan(self.source, self.output, tools, self.cancel, workers=2).summary(),
                             {'跳过': 2})

        def test_real_parallel_processes_and_duplicate_basenames(self):
            for n in range(4):synthesize(self.source/f'dir-{n:02d}'/'同名.flac',seconds=.3)
            original=subprocess.Popen
            processes=[];lock=threading.Lock();barrier=threading.Barrier(4)
            overlap=[]
            def launch(args,*a,**kw):
                process=original(args,*a,**kw)
                if 'f64le' in args:
                    with lock:
                        processes.append(process);first=len(processes)<=4
                    if first:
                        barrier.wait(timeout=10)
                        with lock:overlap.append(sum(p.poll() is None for p in processes))
                return process
            with patch('flac_optimizer.subprocess.Popen',side_effect=launch):
                _,result=self.run_batch(16)
            self.assertEqual(result['counts'],{'已转换':4},result)
            self.assertGreaterEqual(max(overlap),4)
            self.assertTrue(all(p.poll() is not None for p in processes))
            self.assertEqual(len(list(self.output.rglob('*.flac'))),4)
            self.assertEqual(len(json.loads((self.output/'.flac-optimizer-index.json').read_text(encoding='utf-8'))),4)

        def test_unchanged_source_modified_destination_is_conflict(self):
            synthesize(self.source/'song.flac',seconds=.1)
            self.run_batch()
            target=self.output/'song.flac'
            f=FLAC(target);f['comment']=['user edit'];f.save()
            before=target.read_bytes()
            _,result=self.run_batch()
            self.assertEqual(result['counts'],{'冲突':1})
            self.assertEqual(target.read_bytes(),before)

        def test_special_metadata_is_preview_failure(self):
            p=synthesize(self.source/'replaygain.flac',seconds=.1)
            f=FLAC(p);f['REPLAYGAIN_TRACK_GAIN']=['-3.0 dB'];f.save()
            plan=scan(self.source,self.output,tools,self.cancel)
            self.assertEqual(plan.jobs[0].action,'失败')
            self.assertIn('ReplayGain',plan.jobs[0].detail)

        def test_quality_precision_33(self):
            for target in (44100,48000,96000):
                result=quality_check(tools,self.cancel,target)
                self.assertTrue(result['passed'],result)
            result=quality_check(tools,self.cancel,44100,False)
            self.assertTrue(result['passed'],result)
            self.assertEqual(result['results'][0]['output_bits'],24)

        def test_batch_clock_monotonic_freeze_and_restart(self):
            from ui_support import BatchClock
            now = [100.]
            clock = BatchClock(lambda: now[0])
            self.assertEqual(clock.text(), '00:00:00')
            clock.start()
            now[0] += 3661.9
            self.assertEqual(clock.text(), '01:01:01')
            clock.stop()
            now[0] += 500
            clock.stop()  # Repeated completion/cleanup must not change final time.
            self.assertEqual(clock.text(), '01:01:01')
            clock.start()
            self.assertEqual(clock.text(), '00:00:00')
            now[0] += 2
            self.assertEqual(clock.text(), '00:00:02')
            clock.reset()
            self.assertEqual(clock.text(), '00:00:00')

        def test_gui_batch_timer_ticks_without_results_and_freezes_when_idle(self):
            import hifi_app as gui
            with patch('hifi_app.load_settings', return_value={}):
                app = gui.Application(); app.withdraw()
            try:
                for view in (app.optimizer,):
                    now = [100.]
                    view.batch_clock.now = lambda: now[0]
                    view.total_files = 10
                    view.run_counts.update({'已转换': 2, '失败': 1, '取消': 7})
                    view.batch_running = True
                    view._set_busy(True)
                    view.batch_clock.start()
                    view._tick_clock()
                    view.pause_event.set()  # Wall time includes waiting while paused.
                    now[0] += 3661
                    end = time.monotonic() + 1.15
                    while time.monotonic() < end:
                        app.update(); time.sleep(.01)
                    self.assertEqual(view.progress_text.get(), '已完成 3 / 10 · 已用时 01:01:01')
                    view._set_busy(False)
                    self.assertIsNone(view.clock_after)
                    now[0] += 500
                    view._render_progress()
                    self.assertTrue(view.progress_text.get().endswith('01:01:01'))
                    view.batch_clock.start()
                    view._tick_clock()
                    self.assertTrue(view.progress_text.get().endswith('00:00:00'))
                    view._set_busy(False)
            finally:
                app.destroy()

        def test_gui_44100_profile_persistence_migration_and_invalidation(self):
            import hifi_app as gui
            for saved,expected in [({'optimizer_target_rate':44100},True),
                                   ({'optimizer_target_rate':44100,'optimizer_cd_16bit':False},False)]:
                with patch('hifi_app.load_settings',return_value=dict(saved)):
                    app=gui.Application();app.withdraw()
                try:
                    page=app.optimizer
                    self.assertEqual(page._cd_16bit(),expected)
                    self.assertEqual(tuple(page.target_selector['values'])[-3:],
                                     ('电视盒子 AAC-LC · 128 kbps', '电视盒子 AAC-LC · 256 kbps',
                                      '电视盒子 AAC-LC · 320 kbps'))
                    self.assertEqual(len(page.target_selector['values']), 9)
                    for label, expected_m in zip(page.target_selector['values'][4:6], (64, 128)):
                        page.target.set(label)
                        self.assertEqual(page._dsd_multiplier(), expected_m)
                        self.assertEqual(page.workers.get(), 8)
                        self.assertEqual(str(page.quality_button['state']), 'disabled')
                        with patch.object(app, '_persist'):
                            page.persist()
                        self.assertEqual(app.settings['optimizer_dsd_multiplier'], expected_m)
                    page.target.set('44.1 kHz · 保留位深')
                    page.plan=object()
                    with patch.object(app,'_persist'):
                        page.persist()
                    self.assertFalse(app.settings['optimizer_cd_16bit'])
                    page.target.set('44.1 kHz · 最高16bit')
                    self.assertIsNone(page.plan)
                    self.assertEqual(page._target_rate(),44100)
                    self.assertTrue(page._cd_16bit())
                    page.plan = object()
                    page.target.set('电视盒子 AAC-LC · 128 kbps')
                    self.assertIsNone(page.plan)
                    self.assertEqual(str(page.quality_button['state']), 'disabled')
                    self.assertEqual(str(page.anticlip_check['state']), 'normal')
                    self.assertEqual(page._aac_rate(), 48000)
                    with patch.object(app, '_persist'):
                        page.persist()
                    self.assertEqual(app.settings['optimizer_aac_kbps'], 128)
                    self.assertEqual(app.settings['optimizer_aac_rate'], 48000)
                    self.assertFalse(app.settings['optimizer_aac_surround'])
                    page.plan = object()
                    page.target.set('电视盒子 AAC-LC · 256 kbps')
                    self.assertIsNone(page.plan)
                    with patch.object(app, '_persist'):
                        page.persist()
                    self.assertEqual(app.settings['optimizer_aac_kbps'], 256)
                    self.assertEqual(app.settings['optimizer_aac_rate'], 48000)
                    self.assertFalse(app.settings['optimizer_aac_surround'])
                    page.plan = object()
                    page.target.set('电视盒子 AAC-LC · 320 kbps')
                    self.assertIsNone(page.plan)
                    with patch.object(app, '_persist'):
                        page.persist()
                    self.assertEqual(app.settings['optimizer_aac_kbps'], 320)
                    self.assertEqual(app.settings['optimizer_aac_rate'], 48000)
                    self.assertFalse(app.settings['optimizer_aac_surround'])
                finally:app.destroy()
            for rate, surround, saved_rate, expected_aac in [
                    (192, False, None, 128), (128, True, None, 128),
                    (128, False, None, 128), (128, False, 48000, 128), (128, False, 44100, 128),
                    (256, True, None, 128), (256, False, None, 256),
                    (256, False, 48000, 256), (256, False, 44100, 256),
                    (320, True, None, 128), (320, False, None, 320),
                    (320, False, 48000, 320), (320, False, 44100, 320), (320, False, 32000, 320)]:
                saved = {'optimizer_aac_kbps': rate, 'optimizer_aac_surround': surround}
                if saved_rate is not None:
                    saved['optimizer_aac_rate'] = saved_rate
                with patch('hifi_app.load_settings', return_value=saved):
                    app = gui.Application()
                    app.withdraw()
                try:
                    self.assertEqual(app.optimizer._aac_kbps(), expected_aac)
                    self.assertEqual(app.optimizer._aac_rate(), 48000)
                finally:
                    app.destroy()

        def test_gui_compression_level_validation_and_recovery(self):
            import hifi_app as gui
            for saved, expected in [(48, 12), (12, 12), (0, 0), (-1, 12), ('12', 12), (True, 12), (None, 12)]:
                with patch('hifi_app.load_settings',
                           return_value={'optimizer_compression': saved,
                                         'optimizer_encoding_profile': 'cd16-level12-v1'}):
                    app = gui.Application(); app.withdraw()
                try:
                    self.assertEqual(app.optimizer.compression.get(), expected)
                finally:
                    app.destroy()
            with patch('hifi_app.load_settings', return_value={'optimizer_compression': 12}):
                app = gui.Application(); app.withdraw()
            try:
                page = app.optimizer
                page.source.set(str(self.source))
                page.output.set(str(self.output))
                page.compression.set(48)
                with patch('hifi_app.messagebox.showerror') as err, patch.object(app, '_persist') as persist:
                    page.preview()
                    self.assertFalse(persist.called)
                    self.assertFalse(page.busy)
                    self.assertTrue(err.called)
                    self.assertIn('压缩级别', err.call_args[0][1])
                page._clamp_compression()
                self.assertEqual(page.compression.get(), 12)
                self.assertEqual(page._compression_level(), 12)
                page.compression.set(99)
                with patch.object(app, '_persist'):
                    page.persist()
                self.assertEqual(app.settings['optimizer_compression'], 12)
                self.assertEqual(page.compression.get(), 12)
                with self.assertRaisesRegex(ValueError, '压缩级别'):
                    Optimizer(tools, compression=48)
            finally:
                app.destroy()

        def test_selected_targets_copy_convert_and_do_not_reuse_other_target(self):
            for rate in (48000,88200,96000,192000):
                synthesize(self.source/f'{rate}.flac',rate=rate,seconds=.1,tags=True)
            for target in (48000,96000):
                output=self.root/f'out-{target}'
                plan=scan(self.source,output,tools,self.cancel,target_rate=target)
                result=Optimizer(tools).run(plan)
                self.assertNotIn('失败',result['counts'],result)
                self.assertEqual(result['target_rate'],target)
                for job in plan.jobs:
                    self.assertEqual(probe(output/job.relative,tools,self.cancel).rate,min(job.info.rate,target))
                    if job.info.rate<=target:
                        self.assertEqual(sha256(output/job.relative,self.cancel),job.source_hash)
                repeat=scan(self.source,output,tools,self.cancel,target_rate=target)
                self.assertEqual(repeat.summary(),{'跳过':4})
                changed=scan(self.source,output,tools,self.cancel,target_rate=44100)
                self.assertEqual(changed.summary(),{'冲突':4})

        def test_unreadable_file_does_not_abort_batch_and_can_retry(self):
            import flac_optimizer as mod
            for name in ('blocked.flac','good.flac'):synthesize(self.source/name,seconds=.1)
            original=mod.sha256
            def locked(path,*args):
                if Path(path)==self.source/'blocked.flac':raise PermissionError('source is in use')
                return original(path,*args)
            with patch('flac_optimizer.sha256',side_effect=locked):
                _,result=self.run_batch()
            self.assertEqual(result['counts'],{'失败':1,'已转换':1},result)
            self.assertEqual(result['failed_files'][0]['relative'],'blocked.flac')
            self.assertFalse(result['cancelled'])
            _,retried=self.run_batch()
            self.assertEqual(retried['counts'],{'跳过':1,'已转换':1},retried)

        @unittest.skipUnless(os.name=='nt','Windows sharing violation')
        def test_real_windows_exclusive_file_lock_is_isolated(self):
            import ctypes
            from ctypes import wintypes
            blocked=synthesize(self.source/'locked.flac',seconds=.1)
            synthesize(self.source/'good.flac',seconds=.1)
            kernel=ctypes.WinDLL('kernel32',use_last_error=True)
            kernel.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,
                                        wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
            kernel.CreateFileW.restype=wintypes.HANDLE
            kernel.CloseHandle.argtypes=[wintypes.HANDLE]
            handle=kernel.CreateFileW(str(blocked),0x80000000,0,None,3,0,None)
            self.assertNotEqual(handle,ctypes.c_void_p(-1).value)
            try:
                _,result=self.run_batch()
            finally:
                kernel.CloseHandle(handle)
            self.assertEqual(result['counts'],{'失败':1,'已转换':1},result)
            self.assertEqual(result['failed_files'][0]['relative'],'locked.flac')
            self.assertFalse(result['cancelled'])
            _,result=self.run_batch()
            self.assertEqual(result['counts'],{'跳过':1,'已转换':1},result)

        def test_read_failure_during_conversion_and_worker_exception_are_isolated(self):
            import flac_optimizer as mod
            for name in ('blocked.flac','good.flac'):synthesize(self.source/name,seconds=.1)
            original=mod._raw_pcm
            def unreadable(path,*args):
                if Path(path).name=='blocked.flac':raise PermissionError('source became unreadable')
                yield from original(path,*args)
            with patch('flac_optimizer._raw_pcm',side_effect=unreadable):
                _,result=self.run_batch()
            self.assertEqual(result['counts'],{'失败':1,'已转换':1},result)
            self.assertFalse(list(self.output.rglob('*.part')))
            original_one=Optimizer._one
            def broken_worker(optimizer,plan,job):
                if job.relative=='blocked.flac':raise OSError('unexpected worker read error')
                return original_one(optimizer,plan,job)
            second=self.root/'worker-errors'
            with patch.object(Optimizer,'_one',broken_worker):
                result=Optimizer(tools).run(scan(self.source,second,tools,self.cancel))
            self.assertEqual(result['counts'],{'失败':1,'已转换':1},result)
            self.assertFalse(result['cancelled'])

        def test_unreadable_subdirectory_is_reported_without_aborting_scan(self):
            import flac_optimizer as mod
            synthesize(self.source/'good.flac',seconds=.1)
            original=mod.os.walk
            def walk(path,*args,**kwargs):
                if Path(path)==mod.canonical(self.source):
                    kwargs['onerror'](PermissionError(13,'access denied',str(Path(path)/'locked')))
                yield from original(path,*args,**kwargs)
            with patch('flac_optimizer.os.walk',side_effect=walk):
                _,result=self.run_batch()
            self.assertEqual(result['counts'],{'失败':1,'已转换':1},result)
            self.assertEqual(result['failed_files'][0]['relative'],'locked')

        def test_multi_flat_merge_and_repeat(self):
            a, b = self.root/'A', self.root/'B'
            nested = a/'子目录'
            nested.mkdir(parents=True)
            b.mkdir()
            for folder, duration, lyric in ((nested,.2,'A'),(b,.3,'B')):
                synthesize(folder/'歌曲.flac',seconds=duration,rate=44100,bits=16)
                (folder/'歌曲.lrc').write_text(lyric)
                (folder/'cover.jpg').write_bytes(lyric.encode())
            synthesize(b/'歌曲 (2).flac',seconds=.1,rate=44100,bits=16)
            plan = scan([b,a,nested,a],self.output,tools,self.cancel)
            self.assertTrue(plan.merged)
            self.assertEqual(len(plan.sources),3)
            self.assertEqual(len(plan.jobs),7)
            self.assertEqual(len({j.relative for j in plan.jobs}),7)
            result=Optimizer(tools,workers=4).run(plan)
            self.assertEqual(result['counts'],{'已复制':7},result['failed_files'])
            self.assertEqual(len(result['destinations']),7)
            self.assertFalse(any(p.is_dir() for p in self.output.iterdir()))
            self.assertEqual((self.output/'歌曲.lrc').read_text(),'A')
            self.assertEqual((self.output/'歌曲 (3).lrc').read_text(),'B')
            self.assertEqual((self.output/'歌曲 (3).flac').read_bytes(),(b/'歌曲.flac').read_bytes())
            self.assertEqual((self.output/'cover (2).jpg').read_bytes(),b'B')
            self.assertEqual(scan([a,b],self.output,tools,self.cancel).summary(),{'跳过':7})
            (self.output/'歌曲.flac').write_bytes(b'unchanged')
            again = scan([a,b],self.output,tools,self.cancel)
            self.assertEqual(again.summary(),{'跳过':6,'冲突':1})
            Optimizer(tools).run(again)
            self.assertEqual((self.output/'歌曲.flac').read_bytes(),b'unchanged')

        def test_multi_folder_preserve_structure(self):
            a, b = self.root/'A源', self.root/'B源'
            nested = a/'子目录'
            nested.mkdir(parents=True)
            b.mkdir()
            for folder, duration, lyric, cover in ((nested,.2,'A词','A图'.encode()),(b,.3,'B词','B图'.encode()),(a,.15,'A根词','A根图'.encode())):
                synthesize(folder/'歌曲.flac',seconds=duration,rate=44100,bits=16)
                (folder/'歌曲.lrc').write_text(lyric)
                (folder/'cover.jpg').write_bytes(cover)
            synthesize(nested/'另一首.flac',seconds=.1,rate=44100,bits=16)
            out = self.output
            plan = scan([a,b],out,tools,self.cancel,preserve_structure=True)
            self.assertTrue(plan.merged)
            self.assertTrue(plan.preserve_structure)
            self.assertEqual({Path(j.destination) for j in plan.jobs}, {
                Path('A源/子目录/歌曲.flac'), Path('A源/子目录/歌曲.lrc'), Path('A源/子目录/cover.jpg'),
                Path('A源/子目录/另一首.flac'),
                Path('A源/歌曲.flac'), Path('A源/歌曲.lrc'), Path('A源/cover.jpg'),
                Path('B源/歌曲.flac'), Path('B源/歌曲.lrc'), Path('B源/cover.jpg'),
            })
            self.assertEqual({j.destination.split(os.sep)[0] for j in plan.jobs}, {'A源','B源'})
            result = Optimizer(tools, workers=4).run(plan)
            self.assertEqual(result['counts'], {'已复制':10}, result['failed_files'])
            self.assertEqual((out/'A源'/'子目录'/'歌曲.lrc').read_text(), 'A词')
            self.assertEqual((out/'A源'/'歌曲.lrc').read_text(), 'A根词')
            self.assertEqual((out/'B源'/'歌曲.lrc').read_text(), 'B词')
            self.assertEqual((out/'A源'/'子目录'/'歌曲.flac').read_bytes(), (nested/'歌曲.flac').read_bytes())
            self.assertFalse(any(p.is_file() and not p.name.startswith('.') for p in out.iterdir()))
            self.assertEqual(scan([a,b],out,tools,self.cancel,preserve_structure=True).summary(), {'跳过':10})
            # 同名根目录来自不同父目录时，顶层目录自动编号
            c1, c2 = self.root/'x'/'同名', self.root/'y'/'同名'
            c1.mkdir(parents=True)
            c2.mkdir(parents=True)
            synthesize(c1/'歌.flac',seconds=.1,rate=44100,bits=16)
            synthesize(c2/'歌.flac',seconds=.1,rate=44100,bits=16)
            dup_out = self.root/'dup输出'
            dup = scan([c2,c1],dup_out,tools,self.cancel,preserve_structure=True)
            self.assertEqual({Path(j.destination) for j in dup.jobs},
                             {Path('同名/歌.flac'), Path('同名 (2)/歌.flac')})
            self.assertEqual(Optimizer(tools).run(dup)['counts'], {'已复制':2})
            # AAC 档位同样镜像目录并把扩展名改为 .m4a
            aac = scan([a,b], self.root/'aac结构', tools, self.cancel, aac_kbps=128, preserve_structure=True)
            self.assertIn(Path('A源/子目录/另一首.m4a'),
                          {Path(j.destination) for j in aac.jobs if j.kind == 'flac'})
            # 单个文件夹或含文件的多源不能开启保留文件结构
            song = self.source/'单.flac'
            synthesize(song,seconds=.1,rate=44100,bits=16)
            with self.assertRaises(ValueError):
                scan(a, self.root/'bad1', tools, self.cancel, preserve_structure=True)
            with self.assertRaises(ValueError):
                scan([song,b], self.root/'bad2', tools, self.cancel, preserve_structure=True)

        def test_single_file_source_with_sidecars(self):
            song=synthesize(self.source/'独曲.flac',seconds=.2,rate=44100,bits=16)
            (self.source/'独曲.lrc').write_text('词')
            (self.source/'cover.jpg').write_bytes('图'.encode())
            synthesize(self.source/'另一首.flac',seconds=.2,rate=44100,bits=16)
            plan=scan(song,self.output,tools,self.cancel)
            self.assertFalse(plan.merged)
            self.assertEqual({j.relative for j in plan.jobs},{'独曲.flac','独曲.lrc','cover.jpg'})
            result=Optimizer(tools).run(plan)
            self.assertEqual(result['counts'],{'已复制':3},result['failed_files'])
            self.assertEqual((self.output/'独曲.lrc').read_text(),'词')
            self.assertEqual((self.output/'cover.jpg').read_bytes(),'图'.encode())
            self.assertEqual(scan(song,self.output,tools,self.cancel).summary(),{'跳过':3})

        def test_mixed_file_and_folder_sources(self):
            first=synthesize(self.source/'甲.flac',seconds=.2,rate=44100,bits=16)
            other=self.root/'另一目录';other.mkdir()
            synthesize(other/'乙.flac',seconds=.2,rate=44100,bits=16)
            plan=scan([first,other],self.output,tools,self.cancel)
            self.assertTrue(plan.merged)
            self.assertEqual(len(plan.jobs),2)
            result=Optimizer(tools).run(plan)
            self.assertEqual(result['counts'],{'已复制':2},result['failed_files'])
            self.assertEqual({p.name for p in self.output.glob('*.flac')},{'甲.flac','乙.flac'})

        def test_file_source_dedup_with_parent_folder(self):
            song=synthesize(self.source/'曲.flac',seconds=.2,rate=44100,bits=16)
            synthesize(self.source/'曲2.flac',seconds=.2,rate=44100,bits=16)
            plan=scan([song,self.source],self.output,tools,self.cancel)
            self.assertEqual(len(plan.jobs),2)
            self.assertEqual(Optimizer(tools).run(plan)['counts'],{'已复制':2})

        def test_multi_profiles_and_path_safety(self):
            other=self.root/'另一个'
            other.mkdir()
            for d in (self.source,other):
                synthesize(d/'歌.flac',rate=96000,seconds=.25)
            for paths,out in [([],self.output),([self.source,other],other/'out'),
                              ([self.source,other],self.root),([self.source,self.root/'missing'],self.output)]:
                with self.assertRaises(ValueError):
                    scan(paths,out,tools,self.cancel)
            for opts,ext in [({},'flac'),({'aac_kbps':256},'m4a'),({'dsd_multiplier':64},'dsf')]:
                out=self.root/ext
                p=scan([self.source,other],out,tools,self.cancel,**opts)
                result=Optimizer(tools).run(p)
                self.assertEqual(result['counts'],{'已转换':2},result['failed_files'])
                self.assertEqual({f.name for f in out.glob('*.'+ext)},{'歌.'+ext,'歌 (2).'+ext})
                self.assertEqual(scan([other,self.source],out,tools,self.cancel,**opts).summary(),{'跳过':2})

        def test_multi_dialog_and_gui(self):
            import hifi_app as gui
            from optimizer_gui import SourcePicker
            app=gui.Application()
            app.withdraw()
            other=self.root/'other'
            other.mkdir()
            for folder in (self.source,other):
                synthesize(folder/'歌曲.flac',rate=44100,seconds=.2,bits=16)
            try:
                page=app.optimizer
                page.target.set('96 kHz · 保留位深')
                page.tool_dir.set(str(Path(tools.ffmpeg).parent))
                page.output.set(str(self.output))
                page.source.set(str(self.source))
                picker=SourcePicker(page,[self.source])
                picker.clear()
                picker.show(self.root)
                picker.available.selection_set(0,'end')
                picker.add_selected()
                self.assertEqual(set(picker.paths),{self.source,other})
                picker.chosen.selection_set(0)
                picker.remove()
                self.assertEqual(len(picker.paths),1)
                picker.add([other,self.source])
                picker.accept()
                with patch('optimizer_gui.SourcePicker',return_value=picker),patch.object(page,'wait_window'):
                    page.multi_button.invoke()
                self.assertEqual(set(page._paths()),{self.source,other})
                with patch.object(app,'_persist'):
                    page.preview()
                    for action in ('scan','run'):
                        end=time.monotonic()+30
                        while page.busy and time.monotonic()<end:
                            app.update()
                            time.sleep(.01)
                        self.assertFalse(page.busy,page.status.get())
                        if action=='scan':
                            self.assertEqual(len(page.rows),2)
                            self.assertTrue(page.plan.merged)
                            page.start()
                    self.assertEqual(page.summary['counts'],{'已复制':2})
                    self.assertEqual(len(app.settings['optimizer_sources']),2)
                    self.assertEqual(len(page.rows),2)
                    with patch('optimizer_gui.SourcePicker') as picker_cls, patch.object(page,'wait_window'):
                        picker_cls.return_value.result=[other]
                        page._choose(page.source)
                    self.assertEqual(page._paths(),[other])
            finally:
                app.destroy()

        def test_preserve_structure_checkbox_gui(self):
            import hifi_app as gui
            app=gui.Application()
            app.withdraw()
            a, b = self.root/'目录甲', self.root/'目录乙'
            (a/'子').mkdir(parents=True)
            b.mkdir()
            synthesize(a/'子'/'曲.flac',seconds=.2,rate=44100,bits=16)
            song = synthesize(b/'曲.flac',seconds=.2,rate=44100,bits=16)
            try:
                page=app.optimizer
                page.target.set('96 kHz · 保留位深')
                page.tool_dir.set(str(Path(tools.ffmpeg).parent))
                page.output.set(str(self.output))
                page.source.set(str(a))
                self.assertFalse(bool(page.preserve_check.grid_info()))
                page.source.set(f'{song} | {b}')
                self.assertFalse(bool(page.preserve_check.grid_info()))
                page.source.set(f'{a} | {b}')
                self.assertTrue(bool(page.preserve_check.grid_info()))
                self.assertTrue(page._can_preserve_structure())
                page.preserve_structure.set(True)
                self.assertTrue(page._preserve_active())
                with patch.object(app,'_persist'):
                    page.preview()
                    for action in ('scan','run'):
                        end=time.monotonic()+30
                        while page.busy and time.monotonic()<end:
                            app.update()
                            time.sleep(.01)
                        self.assertFalse(page.busy,page.status.get())
                        if action=='scan':
                            self.assertTrue(page.plan.preserve_structure)
                            self.assertEqual({Path(j.destination) for j in page.plan.jobs},
                                             {Path('目录甲/子/曲.flac'),Path('目录乙/曲.flac')})
                            page.preserve_structure.set(False)
                            self.assertIsNone(page.plan)
                            page.preserve_structure.set(True)
                            page.preview()
                            end=time.monotonic()+30
                            while page.busy and time.monotonic()<end:
                                app.update();time.sleep(.01)
                            self.assertFalse(page.busy,page.status.get())
                            page.start()
                    self.assertEqual(page.summary['counts'],{'已复制':2})
                    self.assertTrue((self.output/'目录甲'/'子'/'曲.flac').is_file())
                    self.assertTrue((self.output/'目录乙'/'曲.flac').is_file())
                    self.assertFalse(any(p.is_file() and not p.name.startswith('.') for p in self.output.iterdir()))
                    self.assertEqual(app.settings['optimizer_preserve_structure'],True)
                    page.source.set(str(a))
                    self.assertFalse(bool(page.preserve_check.grid_info()))
                    self.assertFalse(page._preserve_active())
            finally:
                app.destroy()

        def test_gui_scan_run_responsive(self):
            import hifi_app as gui
            app=gui.Application();app.withdraw()
            try:
                page=app.optimizer
                page.target.set('96 kHz · 保留位深')
                synthesize(self.source/'song.flac',seconds=.2,tags=True)
                page.source.set(str(self.source));page.output.set(str(self.output))
                page.tool_dir.set(str(Path(tools.ffmpeg).parent))
                ticks=[]
                def heartbeat():
                    ticks.append(time.monotonic())
                    app.after(10,heartbeat)
                heartbeat()
                with patch.object(page,'persist'),patch.object(app,'_persist'):
                    page.preview()
                    end=time.monotonic()+30
                    while page.busy and time.monotonic()<end:app.update();time.sleep(.01)
                    self.assertIsNotNone(page.plan,page.status.get())
                    self.assertEqual(page.plan.target_rate,96000)
                    page.target.set('48 kHz · 保留位深')
                    self.assertIsNone(page.plan)
                    page.preview()
                    end=time.monotonic()+30
                    while page.busy and time.monotonic()<end:app.update();time.sleep(.01)
                    self.assertEqual(page.plan.target_rate,48000)
                    page.start()
                    end=time.monotonic()+30
                    while page.busy and time.monotonic()<end:app.update();time.sleep(.01)
                self.assertFalse(page.busy,page.status.get())
                self.assertEqual(page.summary['counts'],{'已转换':1})
                self.assertEqual(page.summary['target_rate'],48000)
                self.assertEqual(str(page.target_selector['state']),'readonly')
                with patch.object(app,'_persist'):
                    page.persist()
                self.assertEqual(app.settings['optimizer_target_rate'],48000)
                self.assertGreater(len(ticks),5)
                self.assertLess(max(b-a for a,b in zip(ticks,ticks[1:])),1.)
            finally:app.destroy()

    class JoinTests(unittest.TestCase):
        def setUp(self):
            self.temp = tempfile.TemporaryDirectory(prefix='join-tests-')
            self.root = Path(self.temp.name).resolve()
            self.source = self.root / '源 乐章'
            self.output = self.root / '输出 单文件'
            self.source.mkdir()
            self.output.mkdir()
            self.cancel = threading.Event()

        def tearDown(self):
            self.temp.cleanup()

        def _movements(self, names=('01.flac', '02.flac'), rate=96000, bits=24):
            paths = []
            for name in names:
                path = self.source / name
                synthesize(path, rate=rate, bits=bits, seconds=.12, tags=True)
                f = FLAC(path)
                f['work'] = ['测试交响曲']
                f['movement'] = ['I. Allegro']
                f['isrc'] = ['TEST01']
                f.save()
                paths.append(path)
            return paths

        def test_join_bit_exact_metadata_and_readonly_sources(self):
            from flac_join import JoinGroup, plan_join, run_join, _pcm_digest, join_tags
            files = self._movements()
            before = {p: sha256(p, self.cancel) for p in files}
            plan = plan_join([JoinGroup('完整交响曲', tuple(files))], self.output, tools, self.cancel)
            self.assertEqual(plan.summary(), {'拼接': 1})
            self.assertEqual(plan.groups[0].samples, 2 * int(.12 * 96000))
            summary = run_join(plan, self.cancel)
            self.assertEqual(summary['counts'], {'已拼接': 1})
            dest = self.output / '完整交响曲.flac'
            self.assertTrue(dest.is_file())
            src_digest, src_bytes = _pcm_digest(files, tools, self.cancel, 24)
            out_digest, out_bytes = _pcm_digest([dest], tools, self.cancel, 24)
            self.assertEqual(out_digest, src_digest)
            self.assertEqual(out_bytes, src_bytes)
            f = FLAC(dest)
            self.assertEqual(f.info.total_samples, plan.groups[0].samples)
            self.assertEqual(f['title'], ['完整交响曲'])
            self.assertEqual(f['tracknumber'], ['1'])
            self.assertEqual(f.get('artist'), ['测试歌手甲', '测试歌手乙'])
            self.assertNotIn('movement', {k.lower() for k in dict(f.tags)})
            self.assertNotIn('isrc', {k.lower() for k in dict(f.tags)})
            self.assertEqual(len(f.pictures), 1)
            self.assertEqual({p: sha256(p, self.cancel) for p in files}, before)
            self.assertFalse(list(self.output.glob('.join-*')))

        def test_join_conflicts_and_no_overwrite(self):
            from flac_join import JoinGroup, plan_join, run_join
            a, b = self._movements()
            c = self.source / '03.flac'
            synthesize(c, rate=48000, bits=16, seconds=.12)
            dest = self.output / '目标.flac'
            dest.write_bytes(b'keep')
            groups = [JoinGroup('目标', (a, b)), JoinGroup('参数不一致', (a, c)),
                      JoinGroup('单文件', (a,)), JoinGroup('目标', (b, a))]
            plan = plan_join(groups, self.output, tools, self.cancel)
            self.assertEqual(plan.summary(), {'冲突': 4})
            summary = run_join(plan, self.cancel)
            self.assertEqual(summary['counts'], {'冲突': 4})
            self.assertEqual(dest.read_bytes(), b'keep')
            with self.assertRaises(ValueError):
                plan_join([JoinGroup('输出在源内', (a, b))], self.source, tools, self.cancel)

        def test_join_cancel_leaves_no_partial_output(self):
            from flac_join import JoinGroup, plan_join, run_join, Cancelled
            files = self._movements()
            plan = plan_join([JoinGroup('取消测试', tuple(files))], self.output, tools, self.cancel)
            self.cancel.set()
            with self.assertRaises(Cancelled):
                run_join(plan, self.cancel)
            self.assertEqual(list(self.output.iterdir()), [])

        def test_join_gui_tab(self):
            import hifi_app as gui
            from flac_join import JoinGroup
            files = self._movements()
            app = gui.Application()
            app.withdraw()
            try:
                self.assertEqual([app.notebook.tab(i, 'text') for i in range(app.notebook.index('end'))],
                                 ['优化转换', '无损拼接'])
                page = app.joiner
                page.output.set(str(self.output))
                page.tool_dir.set(str(Path(tools.ffmpeg).parent))
                page.groups = [JoinGroup('界面拼接', tuple(files))]
                page._render_groups()
                with patch.object(app, '_persist'):
                    page.preview()
                    end = time.monotonic() + 30
                    while page.busy and time.monotonic() < end:
                        app.update(); time.sleep(.01)
                    self.assertIsNotNone(page.plan, page.status.get())
                    self.assertEqual(page.plan.summary(), {'拼接': 1})
                    page.start()
                    end = time.monotonic() + 30
                    while page.busy and time.monotonic() < end:
                        app.update(); time.sleep(.01)
                self.assertFalse(page.busy, page.status.get())
                self.assertEqual(page.summary['counts'], {'已拼接': 1})
                self.assertTrue((self.output / '界面拼接.flac').is_file())
                self.assertEqual(app.settings['join_groups'][0]['name'], '界面拼接')
                self.assertEqual(len(app.settings['join_groups'][0]['files']), 2)
            finally:
                app.destroy()

    report.parent.mkdir(parents=True,exist_ok=True)
    suite = unittest.TestSuite([unittest.defaultTestLoader.loadTestsFromTestCase(Tests),
                                unittest.defaultTestLoader.loadTestsFromTestCase(JoinTests)])
    result=unittest.TextTestRunner(stream=stream,verbosity=2).run(suite)
    save_settings(report,{'passed':result.wasSuccessful(),'tests_run':result.testsRun,'tool_version':tools.version,'details':stream.getvalue()})
    if sys.stdout:print(stream.getvalue())
    return 0 if result.wasSuccessful() else 1
