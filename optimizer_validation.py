"""Reproducible synthetic-signal quality checks and end-to-end benchmarks."""
from __future__ import annotations

import json
import platform
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import soundfile as sf
from mutagen.flac import FLAC, Picture

from preferences import save_settings
from flac_optimizer import Toolchain, Optimizer, scan, probe, _run, target_sample_rate, target_bit_depth, check_cancel, DEFAULT_TARGET_RATE


def synthesize(path, rate=192000, bits=24, seconds=1., channels=2, tags=False, ultrasonic_freq=35000):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Chunked synthesis keeps even the benchmark's long samples small in RAM.
    with sf.SoundFile(str(path), 'w', samplerate=rate, channels=channels, format='FLAC', subtype=f'PCM_{bits}') as f:
        total = int(rate * seconds)
        for start in range(0, total, 65536):
            t = np.arange(start, min(total, start + 65536), dtype=np.float64) / rate
            left = .12 * sum(np.sin(2 * np.pi * freq * t) for freq in (1000, 10000, 20000) if freq < rate * .44)
            right = .1 * np.sin(2 * np.pi * 1000 * t)
            if rate > 70000:
                right += .15 * np.sin(2 * np.pi * ultrasonic_freq * t)
            audio = np.column_stack([left if c % 2 == 0 else right for c in range(channels)])
            f.write(audio)
    if tags:
        f = FLAC(path)
        f['title'] = ['中文 标题 / 空格']
        f['artist'] = ['测试歌手甲', '测试歌手乙']
        f['album'] = ['合成测试专辑']
        f['date'] = ['2026']
        f['tracknumber'] = ['02/10']
        f['comment'] = ['合成音频测试样本']
        # A valid tiny PNG, carried as an attached picture by ffprobe.
        import base64
        pic = Picture()
        pic.type = 3
        pic.mime = 'image/png'
        pic.desc = '中文封面'
        pic.width = pic.height = 1
        pic.depth = 24
        pic.data = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a4ioAAAAASUVORK5CYII=')
        f.add_picture(pic)
        f.save()
    return path


def _amplitude(signal, rate, freq):
    t = np.arange(len(signal), dtype=np.float64) / rate
    return float(2 * abs(np.dot(signal, np.exp(-2j * np.pi * freq * t))) / len(signal))


def quality_check(tools, cancel=None, target_rate=DEFAULT_TARGET_RATE, cd_16bit=True):
    cancel = cancel or threading.Event()
    target_sample_rate(192000, target_rate)
    rejected_frequency = 72000 if target_rate == 96000 else 35000
    alias_frequency = abs((rejected_frequency + target_rate / 2) % target_rate - target_rate / 2)
    with tempfile.TemporaryDirectory(prefix='soxr-quality-') as directory:
        root = Path(directory)
        source_dir = root / 'source'
        source = synthesize(source_dir / '合成源.flac', seconds=2, ultrasonic_freq=rejected_frequency)
        # Exercise the selected production graph, not a separate test encoder.
        plan = scan(source_dir, root / 'converted', tools, cancel, target_rate=target_rate, cd_16bit=cd_16bit)
        batch = Optimizer(tools, cancel).run(plan)
        if batch['counts'] != {'已转换': 1}:
            raise ValueError(f'合成信号转换失败：{batch}')
        output = root / 'converted' / source.name
        info = probe(output, tools, cancel)
        data, rate = sf.read(str(output), dtype='float64', always_2d=True)
        trim = rate // 10
        middle = data[trim:-trim]
        errors = {str(freq): float(20 * np.log10(_amplitude(middle[:, 0], rate, freq) / .12)) for freq in (1000, 10000, 20000)}
        alias_db = float(20 * np.log10(max(_amplitude(middle[:, 1], rate, alias_frequency), 1e-20) / .15))
        gain_db = float(20 * np.log10(_amplitude(middle[:, 1], rate, 1000) / .1))
        peak = float(np.max(np.abs(data)))
        clipping = int(np.count_nonzero(np.abs(data) >= 1 - 2**-23))
        passed = max(abs(x) for x in errors.values()) < .02 and alias_db < -90 and abs(gain_db) < .02 and clipping == 0 and (info.rate, info.bits, info.channels, len(data)) == (target_rate, target_bit_depth(24,target_rate,cd_16bit), 2, target_rate * 2)
        rows = [{'precision': 33, 'passband_error_db': errors, 'stopband_alias_db': alias_db,
                 'rejected_frequency': rejected_frequency, 'alias_frequency': alias_frequency,
                 'passband_gain_db': gain_db, 'peak': peak, 'clipped_samples': clipping,
                 'output_rate': info.rate, 'output_bits': info.bits, 'channels': info.channels,
                 'duration_seconds': info.duration, 'passed': bool(passed)}]
        return {'passed': bool(passed), 'target_rate': target_rate, 'cd_16bit': plan.cd_16bit, 'tool_version': tools.version,
                'signal': f'192 kHz / 24 bit / stereo / 2 seconds; L=1k+10k+20k, R=1k+{rejected_frequency}Hz',
                'limits': {'passband_error_db': .02, 'alias_max_db': -90, 'clipped_samples': 0}, 'results': rows,
                'interpretation': '验证实际双遍SoXR 33处理链、目标PCM逐位一致、通带及抗混叠；不是全部真实音乐或车机实播结论。'}


def benchmark(tools, directory, cancel=None, seconds=20, count=16):
    cancel = cancel or threading.Event()
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='flac-benchmark-', dir=directory) as temp:
        root = Path(temp)
        source = root / 'input'
        source.mkdir()
        for n in range(count):
            check_cancel(cancel)
            synthesize(source / f'sample-{n:02d}.flac', seconds=seconds)
        input_bytes = sum(p.stat().st_size for p in source.iterdir())
        rows = []
        for workers in (1, 4, 8, 16):
            plan = scan(source, root / f'output-{workers}', tools, cancel)
            start = time.perf_counter()
            summary = Optimizer(tools, cancel, workers=workers).run(plan)
            elapsed = time.perf_counter() - start
            good = summary['counts'].get('已转换', 0) == count and not summary['counts'].get('失败', 0)
            rows.append({'workers': workers, 'elapsed_seconds': elapsed, 'audio_seconds': count * seconds,
                         'audio_seconds_per_wall_second': count * seconds / elapsed, 'input_MB_per_second': input_bytes / 1e6 / elapsed,
                         'validated_flacs': summary['counts'].get('已转换', 0), 'passed': good,
                         'output_bytes': summary['successful_output_bytes']})
        return {'passed': all(r['passed'] for r in rows), 'machine': platform.platform(), 'cpu': platform.processor(),
                'logical_cpus': __import__('os').cpu_count(), 'storage_path': str(directory.resolve()),
                'tool_version': tools.version, 'sample_count': count, 'sample_seconds': seconds,
                'sample_format': '24 bit / 192 kHz / stereo synthesized FLAC', 'input_bytes': input_bytes,
                'results': rows, 'fastest_measured_workers': min(rows, key=lambda r:r['elapsed_seconds'])['workers'],
                'limits': '包含输出验证和SHA256/元数据处理，不包含预览扫描。合成信号比真实音乐易压缩，缓存、进程启动、I/O和曲长影响排序；不是全曲库的性能保证。'}


def cli(argv, app_dir):
    flag = '--optimizer-quality' if '--optimizer-quality' in argv else '--optimizer-benchmark'
    report = Path(argv[argv.index(flag) + 1])
    directory = argv[argv.index('--ffmpeg-dir') + 1] if '--ffmpeg-dir' in argv else ''
    tools = Toolchain.discover(directory)
    if flag == '--optimizer-quality':
        target_rate = int(argv[argv.index('--target-rate') + 1]) if '--target-rate' in argv else DEFAULT_TARGET_RATE
        result = quality_check(tools, target_rate=target_rate, cd_16bit='--preserve-bit-depth' not in argv)
    else:
        result = benchmark(tools, report.parent)
    save_settings(report, result)
    return 0 if result['passed'] else 1
