"""Non-destructive, incremental FLAC library optimization with bounded workers.

ffprobe decides rate/depth conversion;
the CD profile also reduces depth at unchanged rates. No existing destination
is overwritten.
"""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import nullcontext
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import asdict, dataclass, field
from pathlib import Path

from mutagen.flac import FLAC
from mutagen import File as audio_tags
from mutagen.mp4 import MP4, MP4Cover
import numpy as np
import soundfile as sf
import dsd_audio as dsd
from preferences import load_settings, save_settings

POLICY = 'soxr33-f64-four-profiles-v5'
AAC_RATES = (128, 192, 256, 320)
AAC_SURROUND_RATES = (128, 256)
AAC_TARGET_RATES = (44100, 48000)
AAC_RATE_CONTROL = 'abr'
AAC_NMR_SPEED = 0  # 0 = slowest/best; pinned explicitly so a future default change cannot lower quality.
AAC_HEADROOM_DB = 0.1  # Extra ceiling below 0 dBFS for lossy AAC reconstruction / decoder differences.
AAC_PEAK_CEILING = 10 ** (-AAC_HEADROOM_DB / 20)
TARGET_RATES = (44100, 48000, 96000)
DEFAULT_TARGET_RATE = 44100
INDEX = '.flac-optimizer-index.json'
DEFAULT_WORKERS = 16
DEFAULT_COMPRESSION = 12
CHILD_FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'NORMAL_PRIORITY_CLASS', 0)
SUBSET_LIMITS = {'block_size': 4096, 'max_lpc_order': 12, 'max_rice_partition_order': 8, 'lpc_precision': 15}
INSTALL_HELP = '需要带 libsoxr 的 FFmpeg 完整构建。将 ffmpeg.exe 和 ffprobe.exe 放入程序旁的 ffmpeg 文件夹，或在优化页选择其 bin 目录。https://www.gyan.dev/ffmpeg/builds/'


class Cancelled(Exception):
    pass


class DiskFull(Exception):
    pass


def target_sample_rate(f: int, target_rate: int = DEFAULT_TARGET_RATE) -> int:
    if isinstance(f, bool) or not isinstance(f, int) or f <= 0:
        raise ValueError('Invalid sample rate')
    if type(target_rate) is not int or target_rate not in TARGET_RATES:
        raise ValueError('目标采样率必须为44100、48000或96000 Hz。')
    return min(f, target_rate)


def target_bit_depth(bits: int, target_rate: int = DEFAULT_TARGET_RATE, cd_16bit: bool = True) -> int:
    target_sample_rate(1, target_rate)
    if bits == 1 and type(bits) is int:
        bits = 24  # DSD decoded to floating PCM
    if type(bits) is not int or bits not in (8, 16, 24, 32):
        raise ValueError('不支持的源有效位深。')
    if type(cd_16bit) is not bool:
        raise ValueError('16bit档位选项必须为布尔值。')
    return min(bits, 16) if target_rate == 44100 and cd_16bit else bits


def needs_conversion(info, target_rate, cd_16bit=True):
    return info.rate > target_rate or info.bits != target_bit_depth(info.bits, target_rate, cd_16bit)


def needs_tpdf(info, target_rate, cd_16bit=True):
    # A 16bit source resampled through float also needs a new 16bit quantization.
    # Already compliant files are copied, so they are never dithered twice.
    return target_rate == 44100 and cd_16bit and target_bit_depth(info.bits, target_rate, cd_16bit) == 16 and needs_conversion(info, target_rate, cd_16bit)


def would_grow(job, aac_kbps, dsd_multiplier, target_rate, cd_16bit):
    """Predict whether a conversion would inflate a lossy source.

    Judged from encoding/codec nature, not by trial-encoding:
      * DSD output is exempt -- up-converting a non-DSD source is a deliberate
        format change the user accepts even though the file grows.
      * FLAC/DSD are lossless; re-encoding to AAC at any offered tier stays
        below their PCM payload, so they never grow. FLAC output only lowers
        sample rate / bit depth, likewise never growing.
      * Only a lossy Ogg source can be inflated: re-encoding it at an AAC tier
        above its own bitrate just burns space without adding information.
    """
    if dsd_multiplier or not aac_kbps or job.kind != 'ogg':
        return False
    if not job.info or not job.size or not job.info.duration:
        return False
    source_kbps = job.size * 8 / job.info.duration / 1000
    return aac_kbps > source_kbps * 1.05


def canonical(path: Path) -> Path:
    # GetFinalPathNameByHandle can retain the extended prefix when a missing
    # descendant's parent is concurrently created. Normalize both spellings.
    value = str(path.expanduser().resolve())
    if value.startswith('\\\\?\\UNC\\'):
        value = '\\\\' + value[8:]
    elif value.startswith('\\\\?\\'):
        value = value[4:]
    return Path(os.path.normcase(value))


def validate_roots(source: Path, output: Path):
    if not source.is_absolute() or not output.is_absolute():
        raise ValueError('源和输出必须使用完整路径。')
    a, b = canonical(source), canonical(output)
    if a == b or a in b.parents or b in a.parents:
        raise ValueError('源目录与输出目录不得相同或互相包含（含符号链接与目录联接）。')
    if not (a.is_dir() or a.is_file()):
        raise ValueError('源路径不存在。')
    if b.exists() and not b.is_dir():
        raise ValueError('输出路径不是目录。')
    return a, b


def validate_sources(source, output):
    paths = source if isinstance(source, (list, tuple)) else [source]
    if not paths:
        raise ValueError('请选择至少一个音频源目录。')
    roots = []
    for path in paths:
        try:
            root, target = validate_roots(Path(path), output)
        except ValueError as exc:
            raise ValueError(f'{path}：{exc}') from exc
        if root not in roots:
            roots.append(root)
    return tuple(roots), target


def _lift_file_roots(roots):
    """把已校验源中的文件抬升为父目录,返回 (扫描目录元组, {目录: 允许文件集合})。

    目录若在 file_map 中则只处理其中列出的文件;否则按整目录处理。同一目录若
    既被显式选为目录源、又含文件源,目录源优先(处理整目录),实现混选去重。
    normalize 后的 roots 用于遍历,原始 roots 仍保留给 plan.sources 与校验。
    """
    expanded, file_map, dir_roots = [], {}, set()
    for root in roots:
        if root.is_file():
            parent = root.parent
            expanded.append(parent)
            key = canonical(parent)
            file_map.setdefault(key, set()).add(Path(os.path.normcase(str(root.absolute()))))
        else:
            expanded.append(root)
            dir_roots.add(canonical(root))
    for key in dir_roots:
        file_map.pop(key, None)
    return tuple(dict.fromkeys(expanded)), file_map


def validate_workers(workers):
    if type(workers) is not int or workers < 1:
        raise ValueError('并行任务数必须为正整数。')


def validate_compression(compression):
    if type(compression) is not int or not 0 <= compression <= 12:
        raise ValueError('FLAC 压缩级别必须为 0～12 的整数。')


def aac_coder(kbps):
    """All AAC tiers use FFmpeg 9.1's NMR coder with ABR rate control.

    NMR's default CBR mode degrades the side channel at 256/320 kbps; ABR
    (constant-quality target) is the intended high-quality mode of the coder.
    """
    if kbps not in AAC_RATES:
        raise ValueError('不支持的 AAC 码率。')
    return 'nmr'


def check_cancel(cancel):
    if cancel.is_set():
        raise Cancelled('已取消')


def sha256(path: Path, cancel) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        while True:
            check_cancel(cancel)
            b = f.read(1024 * 1024)
            if not b:
                return h.hexdigest()
            h.update(b)


def _run(args, cancel, *, progress=None, timeout=120, input_blocks=None, include_stderr=False):
    """Drain both pipes without parsing localized stderr. Stop every child on cancel."""
    check_cancel(cancel)
    process = subprocess.Popen([str(a) for a in args], stdin=subprocess.PIPE if input_blocks is not None else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               creationflags=CHILD_FLAGS)
    stdout, stderr = bytearray(), bytearray()

    def drain(pipe, target, is_progress=False):
        for line in iter(pipe.readline, b''):
            if is_progress and progress:
                if line.startswith(b'out_time_us='):
                    try:
                        progress(int(line.split(b'=', 1)[1]) / 1e6)
                    except ValueError:
                        pass
            else:
                target.extend(line)
                if len(target) > 8 * 1024 * 1024:
                    del target[:len(target) - 8 * 1024 * 1024]
        pipe.close()

    readers = [threading.Thread(target=drain, args=(process.stdout, stdout, bool(progress)), daemon=True),
               threading.Thread(target=drain, args=(process.stderr, stderr), daemon=True)]
    for t in readers:
        t.start()
    feed_errors = []
    if input_blocks is not None:
        def feed():
            try:
                for block in input_blocks:
                    check_cancel(cancel)
                    process.stdin.write(block)
            except Exception as exc:
                feed_errors.append(exc)
            finally:
                if hasattr(input_blocks, 'close'):
                    input_blocks.close()
                try:
                    process.stdin.close()
                except OSError:
                    pass
        feeder = threading.Thread(target=feed, daemon=True)
        feeder.start()
    start = time.monotonic()
    try:
        while process.poll() is None:
            check_cancel(cancel)
            remaining = timeout - (time.monotonic() - start)
            if remaining <= 0:
                raise TimeoutError('FFmpeg/ffprobe 超时。')
            try:
                process.wait(timeout=min(.05, remaining))
            except subprocess.TimeoutExpired:
                pass
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for t in readers:
            t.join()
        if input_blocks is not None:
            feeder.join()
    check_cancel(cancel)
    if feed_errors and not isinstance(feed_errors[0], BrokenPipeError):
        raise feed_errors[0]
    if process.returncode:
        message = stderr.decode('utf-8', errors='replace')[-3000:]
        if 'No space left on device' in message or 'not enough space' in message.lower():
            raise DiskFull('磁盘空间不足，已安全停止。')
        raise ValueError(message or f'子进程退出码 {process.returncode}')
    return stdout.decode('utf-8', errors='replace') + ('\n' + stderr.decode('utf-8', errors='replace') if include_stderr else '')


@dataclass(frozen=True)
class Toolchain:
    ffmpeg: str
    ffprobe: str
    version: str = ''

    @classmethod
    def discover(cls, directory='', cancel=None):
        cancel = cancel or threading.Event()
        app = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).parent
        candidates = [Path(directory)] if directory else [app / 'ffmpeg', app]
        paths = None
        for folder in candidates:
            a, b = folder / 'ffmpeg.exe', folder / 'ffprobe.exe'
            if a.is_file() and b.is_file():
                paths = (str(a.resolve()), str(b.resolve()))
                break
        if paths is None and not directory:
            a, b = shutil.which('ffmpeg'), shutil.which('ffprobe')
            if a and b:
                paths = (a, b)
        if paths is None:
            raise ValueError(INSTALL_HELP)
        version = _run([paths[0], '-version'], cancel).splitlines()[0]
        _run([paths[1], '-version'], cancel)
        help_text = _run([paths[0], '-hide_banner', '-h', 'filter=aresample'], cancel)
        if 'soxr' not in help_text or 'precision' not in help_text:
            raise ValueError('此 FFmpeg 不支持所需 SoXR 选项。' + INSTALL_HELP)
        # Some builds print the option but lack the linked runtime library.
        _run([paths[0], '-hide_banner', '-v', 'error', '-f', 'lavfi', '-i',
              'anullsrc=r=96000:cl=stereo', '-t', '0.02', '-af',
              soxr_filter(48000), '-c:a', 'pcm_f64le', '-f', 'null', '-'], cancel)
        encoder = _run([paths[0], '-hide_banner', '-h', 'encoder=flac'], cancel)
        if any(option not in encoder for option in ('max_prediction_order', 'max_partition_order')):
            raise ValueError('FFmpeg FLAC编码器缺少Streamable Subset约束选项。')
        log = _run([paths[0], '-v', 'debug', '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo',
                    '-t', '0.02', '-c:a', 'flac', *flac_options(DEFAULT_COMPRESSION), '-f', 'null', '-'],
                   cancel, include_stderr=True)
        # Confirm the effective encoder configuration, not just accepted flags.
        limits = [('prediction order', 12), ('partition order', 8)]
        for label, limit in limits:
            values = re.search(rf'{label}:\s*(\d+),\s*(\d+)', log)
            if not values or int(values[2]) > limit:
                raise ValueError(f'无法确认FFmpeg实际{label}满足兼容限制。')
        for label, expected in [('compression', DEFAULT_COMPRESSION), ('block size', 4096), ('lpc precision', 15)]:
            value = re.search(rf'{label}:\s*(\d+)', log)
            if not value or int(value[1]) != expected:
                raise ValueError(f'无法确认FFmpeg实际{label}参数。')
        return cls(*paths, version)


@dataclass
class AudioInfo:
    rate: int
    bits: int
    channels: int
    layout: str
    duration: float
    samples: int


def probe(path: Path, tools: Toolchain, cancel, *, parsed=None) -> AudioInfo:
    data = json.loads(_run([tools.ffprobe, '-v', 'error', '-show_streams', '-show_format', '-of', 'json', path], cancel))
    streams = data.get('streams', [])
    audio = [s for s in streams if s.get('codec_type') == 'audio']
    unexpected = [s for s in streams if s.get('codec_type') != 'audio' and not
                  (s.get('codec_type') == 'video' and s.get('disposition', {}).get('attached_pic'))]
    if len(audio) != 1 or unexpected or audio[0].get('codec_name') != 'flac' or data.get('format', {}).get('format_name') != 'flac':
        raise ValueError('仅支持单音频流的标准 FLAC 和内嵌封面；发现特殊/不支持的流结构。')
    stream = audio[0]
    i = (parsed if parsed is not None else FLAC(path)).info
    rate = int(stream['sample_rate'])
    target_sample_rate(rate)
    bits = int(stream.get('bits_per_raw_sample', 0) or stream.get('bits_per_sample', 0) or 0)
    if bits <= 0 or bits != i.bits_per_sample or int(stream['channels']) != i.channels or rate != i.sample_rate:
        raise ValueError('无法可靠确认有效位深或音频参数不一致，未处理。')
    if bits not in (8, 16, 24, 32) or i.total_samples <= 0:
        raise ValueError(f'暂不支持有效位深 {bits} 或未知时长。')
    return AudioInfo(rate, bits, i.channels, stream.get('channel_layout', ''), i.length, i.total_samples)


def metadata(path):
    f = FLAC(path)
    tags = {k.lower(): list(v) for k, v in (f.tags or {}).items()}
    pics = sorted(p.write().hex() for p in f.pictures)
    return tags, pics


def restore_metadata(source: Path, output: Path):
    """Preserve Vorbis comments and full FLAC picture blocks, not video transcodes."""
    src, dst = FLAC(source), FLAC(output)
    dst.clear()
    for k, values in (src.tags or {}).items():
        dst[k] = list(values)
    dst.clear_pictures()
    for pic in src.pictures:
        dst.add_picture(pic)
    dst.save()


@dataclass
class Job:
    relative: str
    kind: str
    size: int
    source_hash: str = ''
    info: AudioInfo | None = None
    action: str = ''
    detail: str = ''
    warning: str = ''
    audio: dict = field(default_factory=dict)
    warning_level: str = ''
    source_root: str = ''
    destination: str = ''
    grow_copy: bool = False


@dataclass
class Plan:
    source: str
    output: str
    jobs: list[Job]
    categories: dict = field(default_factory=dict)
    tool_version: str = ''
    target_rate: int = DEFAULT_TARGET_RATE
    cd_16bit: bool = True
    aac_kbps: int = 0
    aac_surround: bool = False
    dsd_multiplier: int = 0
    aac_rate: int = 48000
    sources: tuple[str, ...] = ()
    merged: bool = False
    preserve_structure: bool = False

    def profile(self):
        if self.dsd_multiplier:
            return f'DSD{self.dsd_multiplier} · {44100*self.dsd_multiplier} Hz · 1 bit · DSF'
        if self.aac_kbps:
            layout = '5.0 后环绕' if self.aac_surround else '双声道'
            return f'AAC-LC · {self.aac_kbps} kbps · {self.aac_rate / 1000:g} kHz · {layout} · M4A'
        depth = '≤16bit' if self.cd_16bit else '源位深'
        return f'{self.target_rate} Hz / {depth}'

    def policy(self, job=None):
        # Same-rate DSF copies, DFF repacks and sidecars are independent of the modulator.
        if self.dsd_multiplier == 128 and (job is None or (job.info and job.info.rate != 5644800)
                                          or job.kind in ('flac', 'ogg')):
            return 'dsf-128-sdm5-v2'
        if self.dsd_multiplier:
            return f'dsf-{self.dsd_multiplier}-sdm5-v1'
        if self.aac_kbps:
            layout = '5.0-back' if self.aac_surround else 'stereo'
            return f'aac-lc-{self.aac_rate}-{layout}-{self.aac_kbps}-{aac_coder(self.aac_kbps)}-{AAC_RATE_CONTROL}-v3'
        return POLICY

    def summary(self):
        return dict(Counter(j.action for j in self.jobs))


def output_relative(relative, kind, aac_kbps, dsd_multiplier=0):
    if kind not in ('flac', 'ogg', *dsd.KINDS):
        return relative
    suffix = '.dsf' if dsd_multiplier else '.m4a' if aac_kbps else '.flac' if kind in dsd.KINDS else ''
    return str(Path(relative).with_suffix(suffix)) if suffix else relative


def _dsd_info(path, tools, cancel):
    stream, _ = _probe_stream(path, tools, cancel)
    rate, channels, duration = dsd.inspect(path, stream)
    return AudioInfo(rate, 1, channels, 'mono' if channels == 1 else 'stereo',
                     duration, round(duration * rate))


def _validate_dsd(path, info, multiplier, tools, cancel):
    out = _dsd_info(path, tools, cancel)
    # Vorbis may discard the priming half-window (128 frames for 48 kHz).
    tolerance = max(.002, 128 / info.rate + 1 / out.rate) if info.bits == 0 else .002
    if out.rate != multiplier * 44100 or out.channels != info.channels or abs(out.duration-info.duration) > tolerance:
        raise ValueError('DSF 采样率、声道或时长不符。')
    _run([tools.ffmpeg, '-v', 'error', '-xerror', '-i', path, '-map', '0:a:0',
          '-f', 'null', '-'], cancel, timeout=7200)


def _verify_source(source, job, tools, cancel):
    """Verify a FLAC source's full PCM/MD5 before any processing pass reads it."""
    if job.kind == 'flac':
        _pcm_stats(source, cancel, tools=tools)
        if not FLAC(source).info.md5_signature:
            _full_decode(source, tools, cancel)


def _audio_input(args, source, job, tools, cancel):
    """Feed only verified FLAC samples. Container trailers must never enter the decoder again."""
    info = job.info
    blocks = None
    if job.kind == 'flac':
        _verify_source(source, job, tools, cancel)
        pcm_format = {8: 's8', 16: 's16le', 24: 's24le', 32: 's32le'}[info.bits]
        args += ['-f', pcm_format, '-ar', str(info.rate), '-ac', str(info.channels), '-i', 'pipe:0']
        blocks = _raw_pcm(source, info.bits, cancel, tools)
    else:
        args += ['-i', source]
    return blocks


def _encode_dsd(src, output, job, multiplier, tools, cancel, progress):
    rate = multiplier * 44100
    if job.kind == 'dff' and rate == job.info.rate:
        dsd.repack(src, output, job.info, progress, lambda: check_cancel(cancel))
        dsd.transfer(src, output, True)
        return
    # Filter ultrasonic quantization noise before re-modulating DSD.
    filters = [soxr_filter(56448), 'volume=2:precision=double'] if job.info.bits == 1 else []
    filters.append(soxr_filter(rate))
    args = [tools.ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-threads', '1', '-filter_threads', '1']
    blocks = _audio_input(args, src, job, tools, cancel)
    args += ['-map', '0:a:0', '-af', ','.join(filters), '-f', 'f32le', 'pipe:1']
    dsd.encode(args, output, rate, job.info, progress, lambda: check_cancel(cancel), CHILD_FLAGS,
               input_blocks=blocks)
    dsd.transfer(src, output, True)


def _probe_stream(path, tools, cancel):
    data = json.loads(_run([tools.ffprobe, '-v', 'error', '-show_streams', '-show_format',
                            '-of', 'json', path], cancel))
    streams = [s for s in data['streams'] if s['codec_type'] == 'audio']
    if len(streams) != 1:
        raise ValueError('需要单个音频流。')
    return streams[0], data['format']


def _ogg_info(path, tools, cancel):
    stream, container = _probe_stream(path, tools, cancel)
    duration = float(container['duration'])
    if container['format_name'] != 'ogg' or stream['codec_name'] not in ('vorbis', 'opus') or not duration > 0:
        raise ValueError('仅支持有有效时长的 Ogg Vorbis 或 Opus。')
    return AudioInfo(int(stream['sample_rate']), 0, int(stream['channels']),
                     stream.get('channel_layout', ''), duration, 0)


def _aac_tags(source, output):
    if source.suffix.lower() in ('.dsf', '.dff'):
        original, pictures = dsd.tags(source)
    else:
        original = audio_tags(source)
        pictures = getattr(original, 'pictures', ())
    result = MP4(output)
    atoms = {'title': '©nam', 'artist': '©ART', 'album': '©alb', 'albumartist': 'aART',
             'date': '©day', 'genre': '©gen', 'comment': '©cmt', 'composer': '©wrt', 'lyrics': '©lyr'}
    for key, atom in atoms.items():
        if original.get(key):
            result[atom] = list(original[key])
    for key, atom in (('tracknumber', 'trkn'), ('discnumber', 'disk')):
        if original.get(key):
            numbers = original[key][0].split('/', 1)
            total = numbers[1] if len(numbers) == 2 else '0'
            if all(n.isdecimal() and int(n) <= 65535 for n in (numbers[0], total)):
                result[atom] = [(int(numbers[0]), int(total))]
    covers = [MP4Cover(p.data, imageformat=MP4Cover.FORMAT_JPEG if p.mime == 'image/jpeg'
                       else MP4Cover.FORMAT_PNG) for p in pictures
              if p.mime in ('image/jpeg', 'image/png')]
    if covers:
        result['covr'] = covers
    result.save()


def _decoded_peak(path, tools, cancel):
    """Fully decode an output file and return its floating-point peak (full scale = 1.0)."""
    args = [tools.ffmpeg, '-hide_banner', '-v', 'error', '-xerror', '-nostdin',
            '-threads', '1', '-i', path, '-map', '0:a:0', '-f', 'f32le', 'pipe:1']
    check_cancel(cancel)
    process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               creationflags=CHILD_FLAGS)
    stop = threading.Event()
    errors, stderr = [], bytearray()

    def drain():
        for block in iter(lambda: process.stderr.read(4096), b''):
            stderr.extend(block)
            del stderr[:-65536]

    def watchdog():
        start = time.monotonic()
        while not stop.wait(.05):
            if cancel.is_set() or time.monotonic() - start > 7200:
                if not cancel.is_set():
                    errors.append(TimeoutError('解码峰值测量超时。'))
                if process.poll() is None:
                    process.kill()
                return

    threads = [threading.Thread(target=f, daemon=True) for f in (drain, watchdog)]
    for t in threads:
        t.start()
    peak = 0.
    try:
        while True:
            check_cancel(cancel)
            block = process.stdout.read(32768 * 4)
            if not block:
                break
            if len(block) % 4:
                raise ValueError('浮点PCM数据不完整。')
            values = np.frombuffer(block, dtype='<f4')
            if not np.isfinite(values).all():
                raise ValueError('AAC 解码浮点PCM出现NaN或无穷大。')
            peak = max(peak, float(np.max(np.abs(values))))
        process.wait(timeout=3)
        check_cancel(cancel)
        if errors and not isinstance(errors[0], BrokenPipeError):
            raise errors[0]
        if process.returncode:
            raise ValueError('AAC 解码校验失败：' + stderr.decode('utf-8', errors='replace')[-3000:])
        return peak
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        stop.set()
        for t in threads:
            t.join()
        process.stdout.close()
        process.stderr.close()


def _validate_aac(path, info, tools, cancel, surround=False, rate=48000):
    stream, container = _probe_stream(path, tools, cancel)
    channels, layout = (5, '5.0') if surround else (2, 'stereo')
    if ('m4a' not in container['format_name'].split(',') or stream['codec_name'] != 'aac'
            or stream.get('profile') != 'LC' or int(stream['sample_rate']) != rate
            or stream['channels'] != channels or stream.get('channel_layout') != layout):
        raise ValueError(f'M4A 输出未通过 AAC-LC、{rate / 1000:g} kHz、{layout} 声道布局校验。')
    if abs(float(stream.get('duration') or container['duration']) - info.duration) > .15:
        raise ValueError('AAC 音频时长与源文件不一致。')
    return _decoded_peak(path, tools, cancel)


def _encode_aac(source, output, job, kbps, tools, cancel, progress, surround=False, rate=48000,
                gain=1.0, measurement=None):
    if not (math.isfinite(gain) and 0 < gain <= 1):
        raise ValueError('AAC 防削波增益无效。')
    info = job.info
    # Feed the same verified two-pass SoXR float signal FLAC uses; gain is a
    # single linear attenuation applied to those float samples before f32le.
    args = [tools.ffmpeg, '-hide_banner', '-v', 'error', '-xerror', '-nostdin',
            '-y', '-threads', '1', '-filter_threads', '1',
            '-f', 'f32le', '-ar', str(rate), '-ac', str(info.channels), '-i', 'pipe:0']
    args += ['-map', '0:a:0', '-map_metadata', '-1']
    if surround:
        if info.channels == 1:
            args += ['-af', 'pan=5.0|FL=0.85*c0|FR=0.85*c0|FC=0.8*c0|BL=0*c0|BR=0*c0']
        else:
            # Preserve left/right placement, derive center from the common
            # signal, and send the stereo difference to the rear pair.
            args += ['-af', 'pan=5.0|FL=0.85*c0|FR=0.85*c1|FC=0.4*c0+0.4*c1|BL=0.35*c0-0.35*c1|BR=0.35*c1-0.35*c0']
    args += ['-ac', '5' if surround else '2', '-c:a', 'aac', '-profile:a', 'aac_low',
             '-aac_coder', aac_coder(kbps), '-aac_rc', AAC_RATE_CONTROL,
             '-aac_nmr_speed', str(AAC_NMR_SPEED), '-b:a', f'{kbps}k',
             '-movflags', '+faststart', '-progress', 'pipe:1', '-nostats', '-f', 'ipod', output]
    verification = {}
    blocks = _aac_blocks(source, info, tools, cancel, measurement, gain, verification, progress, rate)
    _run(args, cancel, timeout=7200, input_blocks=blocks, progress=progress)
    _aac_tags(source, output)
    return _validate_aac(output, info, tools, cancel, surround, rate)


def _safe_target(root: Path, relative: str):
    path = root / relative
    resolved = canonical(path)
    if resolved == root or root not in resolved.parents:
        raise ValueError(f'输出路径经链接解析后逃出目标目录，拒绝写入：{resolved}（预期根目录 {root}）')
    # Even internal links are rejected so publication never follows a replaced link.
    for part in [path, *path.parents]:
        if part == root:
            break
        if part.exists() and (part.is_symlink() or canonical(part) != Path(os.path.normcase(str(part.absolute())))):
            raise ValueError('输出路径包含符号链接或目录联接，拒绝写入。')
    return path


def _full_decode(path: Path, tools, cancel):
    # -xerror rejects invalid/truncated frames, including FLAC decoder MD5 errors.
    try:
        _run([tools.ffmpeg, '-hide_banner', '-v', 'error', '-xerror', '-threads', '1', '-i', path,
              '-map', '0:a:0', '-f', 'null', '-'], cancel, timeout=7200)
        return ''
    except ValueError:
        # Some files contain non-audio trailer bytes. A fully verified PCM MD5
        # is stronger evidence than a sync error beyond the declared audio.
        if not FLAC(path).info.md5_signature:
            raise
        _pcm_stats(path, cancel, tools=tools)
        return 'FFmpeg未接受源流；全部声明音频帧及PCM MD5已由libsndfile验证'


def _pcm_stats(path: Path, cancel, *, details=False, tools=None):
    info = FLAC(path).info
    bits = info.bits_per_sample
    md5 = hashlib.md5()
    frames = clipped = 0
    digest = hashlib.sha256()
    low, high = 0, 0
    with (nullcontext() if bits == 32 else sf.SoundFile(str(path))) as audio:
        blocks = (np.frombuffer(b, dtype='<i4').reshape(-1, info.channels)
                  for b in _pcm32_blocks(path, info.channels, tools, cancel)) if bits == 32 else audio.blocks(blocksize=65536, dtype='int32', always_2d=True)
        for data in blocks:
            check_cancel(cancel)
            frames += len(data)
            values = (data >> (32 - bits)).astype('<i4')
            packed = values.view('uint8').reshape(-1, 4)[:, :bits // 8].tobytes()
            md5.update(packed)
            digest.update(packed)
            low, high = min(low, int(values.min())), max(high, int(values.max()))
            clipped += int(np.count_nonzero((values == (1 << (bits-1)) - 1) | (values == -(1 << (bits-1)))))
    if frames != info.total_samples or not frames:
        raise ValueError('FLAC帧数校验失败，可能存在截断。')
    if info.md5_signature and int.from_bytes(md5.digest(), 'big') != info.md5_signature:
        raise ValueError('FLAC PCM MD5不一致。')
    if details:
        scale = 1 << (bits - 1)
        return {'frames': frames, 'minimum': low / scale, 'maximum': high / scale,
                'peak': max(-low, high) / scale, 'full_scale_samples': clipped,
                'pcm_sha256': digest.hexdigest()}
    return clipped


def scan(source: Path | tuple | list, output: Path, tools: Toolchain, cancel, emit=lambda *a: None, selected=None,
         target_rate=DEFAULT_TARGET_RATE, cd_16bit=True, *, workers=DEFAULT_WORKERS, aac_kbps=0,
         aac_surround=False, dsd_multiplier=0, aac_rate=48000, preserve_structure=False) -> Plan:
    if type(dsd_multiplier) is not int or dsd_multiplier not in (0, 64, 128) or (dsd_multiplier and aac_kbps):
        raise ValueError('请选择单一输出档位，DSD 仅支持 64 或 128。')
    validate_workers(workers)
    if not aac_surround and aac_kbps not in (0, *AAC_RATES):
        raise ValueError('AAC 双声道档的码率必须为 128、192、256 或 320 kbps。')
    if aac_surround and aac_kbps not in AAC_SURROUND_RATES:
        raise ValueError('AAC 5.0 档的码率必须为 128 或 256 kbps。')
    if aac_kbps and (type(aac_rate) is not int or aac_rate not in AAC_TARGET_RATES):
        raise ValueError('AAC 目标采样率必须为 44100 或 48000 Hz。')
    if not aac_kbps:
        aac_rate = 48000
    target_sample_rate(1, target_rate)  # Validate even for an empty source.
    target_bit_depth(16, target_rate, cd_16bit)
    cd_16bit = target_rate == 44100 and cd_16bit
    roots, output = validate_sources(source, output)
    preserve_structure = bool(preserve_structure)
    if preserve_structure and (len(roots) < 2 or any(not root.is_dir() for root in roots)):
        raise ValueError('保留文件结构仅适用于多选的文件夹音频源。')
    source_names = {}
    for item in (source if isinstance(source, (list, tuple)) else [source]):
        path = Path(item)
        try:
            source_names.setdefault(canonical(path), Path(os.path.abspath(str(path))).name)
        except OSError:
            pass
    walk_roots, file_map = _lift_file_roots(roots)
    source = walk_roots[0]
    merged = len(walk_roots) > 1
    _safe_target(output, INDEX)
    index = load_settings(output / INDEX)
    jobs = []
    categories = {}
    plan = Plan(str(source), str(output), jobs, categories, tools.version, target_rate, cd_16bit, aac_kbps,
                aac_surround, dsd_multiplier, aac_rate)
    plan.sources = tuple(map(str, roots))
    plan.merged = merged
    plan.preserve_structure = preserve_structure
    extensions = ('.flac', '.dsf', '.dff') + (('.ogg',) if aac_kbps or dsd_multiplier else ())

    def unreadable_directory(exc):
        check_cancel(cancel)
        path = Path(exc.filename) if exc.filename else source
        try:
            relative = str(path.relative_to(source))
        except ValueError:
            relative = str(path)
        if merged:
            relative = str(path)
        job = Job(relative, 'directory', 0, action='失败', detail=f'无法扫描目录，其余目录继续处理：{exc}')
        jobs.append(job)
        emit('planned', job)

    def candidates(root):
        allowed = file_map.get(canonical(root))
        def permitted(path):
            norm = Path(os.path.normcase(str(path.absolute())))
            if selected is not None and norm not in selected:
                return False
            if allowed is not None and norm not in allowed:
                return False
            return True
        for directory, dirs, names in os.walk(root, followlinks=False, onerror=unreadable_directory):
            check_cancel(cancel)
            # Junctions and symlinks are not recursively followed, even on Windows.
            safe_dirs = []
            for name in sorted(dirs):
                path = Path(directory) / name
                try:
                    if not path.is_symlink() and canonical(path) == Path(os.path.normcase(str(path.absolute()))):
                        safe_dirs.append(name)
                except OSError as exc:
                    exc.filename = str(path)
                    unreadable_directory(exc)
            dirs[:] = safe_dirs
            flacs = {Path(n).stem.casefold() for n in names if Path(n).suffix.lower() in extensions and
                     permitted(Path(directory) / n)}
            audio_names = Counter(Path(n).stem.casefold() for n in names if Path(n).suffix.lower() in extensions
                                  and permitted(Path(directory) / n))
            for name in sorted(names, key=str.casefold):
                check_cancel(cancel)
                path = Path(directory) / name
                is_audio = path.suffix.lower() in extensions
                if is_audio and not permitted(path):
                    continue
                is_sidecar = (path.suffix.lower() == '.lrc' and path.stem.casefold() in flacs) or (
                    bool(flacs) and path.stem.casefold() in ('cover', 'folder', 'front', 'back', 'album', 'albumart') and
                    path.suffix.lower() in ('.jpg', '.jpeg', '.png', '.webp'))
                if not (is_audio or is_sidecar):
                    continue
                relative = str(path) if merged else str(path.relative_to(root))
                job = Job(relative, path.suffix.lower()[1:] if is_audio else 'sidecar', 0)
                job.source_root = str(root)
                if not merged and is_audio and audio_names[path.stem.casefold()] > 1:
                    job.action, job.detail = '冲突', '同目录的音频会生成同名输出，请选择其中一份输入。'
                yield path, job

    def all_candidates():
        if not merged:
            yield from candidates(source)
            return
        # Allocate before submitting workers, so thread scheduling cannot change names.
        trees = [p for p in walk_roots if not any(parent in walk_roots for parent in p.parents)]
        items = [pair for root in trees for pair in candidates(root)]
        items.sort(key=lambda pair: str(pair[0]).casefold())
        prefixes = {}
        if preserve_structure:
            # Each selected folder becomes a unique top-level subdirectory of
            # the output; its internal layout is mirrored below that folder.
            taken = set()
            for root in trees:
                base = source_names.get(canonical(root)) or root.name or root.drive.rstrip(':\\/') or '音频源'
                name, n = base, 1
                while name.casefold() in taken:
                    n += 1
                    name = f'{base} ({n})'
                taken.add(name.casefold())
                prefixes[canonical(root)] = name

        def target_folder(path, job):
            if not preserve_structure:
                return ''
            root = Path(job.source_root)
            parent = path.parent.relative_to(root)
            return os.path.join(prefixes[canonical(root)], *parent.parts)

        reserved = {}
        for path, job in items:
            reserved.setdefault(target_folder(path, job).casefold(), set()).add(path.stem.casefold())
        used, audio_stems = set(), {}
        for path, job in items:
            check_cancel(cancel)
            if job.kind == 'sidecar':
                continue
            folder = target_folder(path, job)
            key = folder.casefold()
            reserved_stems = reserved.get(key, set())
            stem = path.stem
            n = 1
            while (key, stem.casefold()) in used:
                check_cancel(cancel)
                n += 1
                stem = f'{path.stem} ({n})'
                while stem.casefold() in reserved_stems:
                    n += 1
                    stem = f'{path.stem} ({n})'
            used.add((key, stem.casefold()))
            audio_stems.setdefault((path.parent, path.stem.casefold()), []).append((folder, stem))
            relative = output_relative(stem + path.suffix, job.kind, aac_kbps, dsd_multiplier)
            job.destination = os.path.join(folder, relative) if folder else relative
        sidecars = set()
        for path, job in items:
            check_cancel(cancel)
            if job.kind == 'sidecar':
                folder = target_folder(path, job)
                key = folder.casefold()
                name = path.name
                if path.suffix.lower() == '.lrc':
                    matches = audio_stems.get((path.parent, path.stem.casefold()), [])
                    if len(matches) != 1:
                        job.action, job.detail = '冲突', '歌词对应多个同名音频，无法确定归属。'
                    else:
                        name = matches[0][1] + path.suffix
                else:
                    n = 1
                    while (key, name.casefold()) in sidecars:
                        n += 1
                        name = f'{path.stem} ({n}){path.suffix}'
                sidecars.add((key, name.casefold()))
                job.destination = os.path.join(folder, name) if folder else name
            yield path, job

    def inspect(path, job):
        is_flac = job.kind == 'flac'
        is_aac = aac_kbps and job.kind in ('flac', 'ogg', *dsd.KINDS)
        relative = job.relative
        if job.action == '冲突':
            return
        try:
            if path.is_symlink() or canonical(path) != Path(os.path.normcase(str(path.absolute()))):
                raise ValueError('源文件为符号链接/联接，不跟随处理。')
            job.size = path.stat().st_size
            job.source_hash = sha256(path, cancel)
            if is_flac:
                f = FLAC(path)
                job.info = probe(path, tools, cancel, parsed=f)
                # ReplayGain/R128 and cuesheet sample offsets are not safe after filtering.
                transforming = not dsd_multiplier and not is_aac and needs_conversion(job.info, target_rate, cd_16bit)
                if any(k.lower().startswith(('replaygain_', 'r128_')) for k in f):
                    if transforming:
                        raise ValueError('存在 ReplayGain/R128 标签，重采样后可能失准；请另外准备无此标签的副本。')
                if transforming and any(b.code not in (0, 1, 3, 4, 6) for b in f.metadata_blocks):
                    raise ValueError('存在 CUESHEET/APPLICATION 等附属块，当前不安全重写，保留源文件并跳过。')
                if transforming and any(b.code == 3 for b in f.metadata_blocks):
                    job.warning = '重新编码后原SEEKTABLE字节偏移失效，不复制；输出仍为标准FLAC。'
            elif job.kind == 'ogg':
                job.info = _ogg_info(path, tools, cancel)
            elif job.kind in dsd.KINDS:
                job.info = _dsd_info(path, tools, cancel)
            if dsd_multiplier and job.info and job.info.channels not in (1, 2):
                raise ValueError('DSD 输出仅支持单、双声道。')
            if is_aac and job.info.channels not in (1, 2):
                raise ValueError('AAC 档目前支持单声道和双声道源。')
            destination = job.destination or output_relative(relative, job.kind, aac_kbps, dsd_multiplier)
            job.destination = destination
            target = _safe_target(output, destination)
            action = '转换' if is_aac or (is_flac and needs_conversion(job.info, target_rate, cd_16bit)) else '复制'
            if job.info and dsd_multiplier:
                target_dsd_rate = 44100 * dsd_multiplier
                if job.kind in dsd.KINDS and job.info.rate < target_dsd_rate:
                    # 升档重调制不增加信息量；按"低于目标档位不伪升档"的原则标记冲突。
                    job.action = '冲突'
                    job.detail = (f'源为 DSD{job.info.rate // 44100}（{job.info.rate} Hz），'
                                  f'低于目标 DSD{dsd_multiplier}；不做升档，请改用更低档位或直接复制源文件。')
                    return
                action = '复制' if job.kind == 'dsf' and job.info.rate == target_dsd_rate else '转换'
            elif job.kind in dsd.KINDS:
                action = '转换'
            grow_copy = False
            if action == '转换' and would_grow(job, aac_kbps, dsd_multiplier, target_rate, cd_16bit):
                # A non-DSD conversion that would grow the file is not worth it.
                # Copy the source verbatim instead, keeping its original format.
                action = '复制'
                grow_copy = True
                job.grow_copy = True
                destination = str(Path(destination).with_suffix(Path(job.relative).suffix))
                job.destination = destination
                target = _safe_target(output, destination)
            if target.exists():
                entry = index.get(destination, {})
                if (entry.get('source_sha256') == job.source_hash and entry.get('policy') == plan.policy(job)
                        and entry.get('target_rate') == target_rate and entry.get('cd_16bit') == cd_16bit
                        and entry.get('output_sha256') == sha256(target, cancel)):
                    if job.grow_copy:
                        # Verbatim source copy: SHA256 above already proves integrity.
                        pass
                    elif is_aac:
                        _validate_aac(target, job.info, tools, cancel, aac_surround, aac_rate)
                    elif dsd_multiplier and job.info:
                        _validate_dsd(target, job.info, dsd_multiplier, tools, cancel)
                    elif is_flac or job.kind in dsd.KINDS:
                        _validate_output(path, target, job.info, tools, cancel, action, entry.get('audio'), target_rate, cd_16bit)
                    job.audio = entry.get('audio', {})
                    job.warning_level = entry.get('warning_level', '')
                    job.action = '跳过'
                    job.detail = ('体积保护复制，源与目标SHA256一致。' if job.grow_copy else
                                  '来源、策略及输出SHA256匹配；音频验证通过。' if is_flac else
                                  '来源及输出SHA256匹配。')
                else:
                    job.action = '冲突'
                    job.detail = '目标已存在但来源、策略、目标采样率或成品不匹配；不会覆盖，请另选输出目录。'
            else:
                job.action = action
                if grow_copy:
                    job.detail = f'预计转码后体积变大，改为逐字节复制源文件 · {Path(destination).name}'
                elif job.info and dsd_multiplier:
                    method = '无损换封装' if job.kind == 'dff' and job.info.rate == 44100 * dsd_multiplier else action
                    job.detail = f'{plan.profile()} · {method} → {Path(destination).name}'
                elif is_aac:
                    job.detail = f'{plan.profile()} · 输出 {Path(destination).name}'
                elif job.kind in dsd.KINDS:
                    job.detail = f'DSD → FLAC · {target_rate} Hz / {target_bit_depth(1, target_rate, cd_16bit)} bit'
                elif is_flac:
                    job.detail = f'{job.info.rate} → {target_sample_rate(job.info.rate, target_rate)} Hz · {job.info.bits} → {target_bit_depth(job.info.bits, target_rate, cd_16bit)} bit · {job.info.channels} 声道'
                else:
                    job.detail = '相关歌词/封面逐字节复制'
                if action == '转换' and not is_aac and not dsd_multiplier and is_flac:
                    job.detail += ' · ' + ('仅降位深（采样率不变）' if job.info.rate <= target_rate else
                                          '整数倍降采样' if job.info.rate % target_rate == 0 else '非整数比例重采样')
                    if needs_tpdf(job.info, target_rate, cd_16bit):
                        job.detail += ' · TPDF抖动量化'
                if job.warning:
                    job.detail += ' · ' + job.warning
        except Cancelled:
            raise
        except Exception as exc:
            job.action, job.detail = '失败', str(exc)

    # Enumerate safely in one place while independent file checks run in parallel.
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='flac-scan') as pool:
        pending = {}
        def collect():
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                job = pending.pop(future)
                future.result()
                if job.info:
                    key = f'{job.info.rate} Hz / {job.info.bits} bit' if job.info.bits else f'Ogg / {job.info.rate} Hz'
                    group = categories.setdefault(key, {'count': 0, 'bytes': 0})
                    group['count'] += 1
                    group['bytes'] += job.size
                if merged and job.destination:
                    job.detail = f'→ {job.destination} · {job.detail}'
                emit('planned', job)

        for path, job in all_candidates():
            check_cancel(cancel)
            jobs.append(job)
            emit('scanning', job.relative)
            pending[pool.submit(inspect, path, job)] = job
            if len(pending) >= workers:
                collect()
        while pending:
            collect()
    check_cancel(cancel)
    return plan


def _validate_output(source, output, info, tools, cancel, action, expected_pcm=None, target_rate=DEFAULT_TARGET_RATE, cd_16bit=True):
    out = probe(output, tools, cancel)
    if (out.rate, out.bits, out.channels) != (target_sample_rate(info.rate, target_rate), target_bit_depth(info.bits, target_rate, cd_16bit), info.channels):
        raise ValueError('输出采样率、有效位深或声道数与计划不一致。')
    if info.layout and out.layout != info.layout:
        raise ValueError('输出声道布局不一致。')
    if abs(out.duration - info.duration) > max(.002, 2 / out.rate):
        raise ValueError('输出时长偏差超限。')
    if info.bits != 1 and metadata(source) != metadata(output):
        raise ValueError('标签或内嵌封面未完整保留。')
    warning = _full_decode(output, tools, cancel)
    # A full-scale integer sample is valid PCM, not evidence of clipping.
    # Conversion verifies bounds BEFORE rounding and checks encoded PCM below.
    actual = _pcm_stats(output, cancel, details=True, tools=tools)
    if expected_pcm:
        if actual['pcm_sha256'] != expected_pcm.get('pcm_sha256') or actual['frames'] != expected_pcm.get('frames'):
            raise ValueError('FLAC解码PCM与编码前目标PCM不一致，未发布。')
        if FLAC(output).info.max_blocksize > 4608:
            raise ValueError('FLAC块大小不符合Streamable Subset。')
    return warning


def _pcm32_blocks(path, channels, tools, cancel):
    """libsndfile's bundled FLAC reader lacks 32bit support; decode strictly.

    Caller checks frame count and FLAC's PCM MD5 before source conversion.
    No 24bit fallback is permitted. Cancellation also unblocks pipe reads.
    """
    tools = tools or Toolchain.discover(cancel=cancel)
    check_cancel(cancel)
    process = subprocess.Popen([tools.ffmpeg, '-hide_banner', '-v', 'error', '-xerror', '-threads', '1',
                                '-i', str(path), '-map', '0:a:0', '-c:a', 'pcm_s32le', '-f', 's32le', 'pipe:1'],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               creationflags=CHILD_FLAGS)
    stop, stderr, errors = threading.Event(), bytearray(), []
    def drain():
        for block in iter(lambda:process.stderr.read(4096), b''):
            stderr.extend(block)
            del stderr[:-65536]
    def watchdog():
        start = time.monotonic()
        while not stop.wait(.05):
            if cancel.is_set() or time.monotonic() - start > 7200:
                if not cancel.is_set():
                    errors.append(TimeoutError('32bit PCM解码超时。'))
                if process.poll() is None:
                    process.kill()
                return
    threads = [threading.Thread(target=f, daemon=True) for f in (drain, watchdog)]
    for thread in threads:
        thread.start()
    try:
        while True:
            check_cancel(cancel)
            block = process.stdout.read(32768 * channels * 4)
            if not block:
                break
            if len(block) % (channels * 4):
                raise ValueError('32bit PCM解码字节不完整。')
            yield block
        process.wait(timeout=3)
        threads[0].join()
        check_cancel(cancel)
        if errors:
            raise errors[0]
        if process.returncode:
            raise ValueError('32bit FLAC严格解码失败：' + stderr.decode('utf-8', errors='replace')[-3000:])
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        stop.set()
        for thread in threads:
            thread.join()
        process.stdout.close()
        process.stderr.close()


def _raw_pcm(path, bits, cancel, tools=None):
    if bits == 32:
        yield from _pcm32_blocks(path, FLAC(path).info.channels, tools, cancel)
        return
    with sf.SoundFile(str(path)) as audio:
        for block in audio.blocks(blocksize=65536, dtype='int32', always_2d=True):
            check_cancel(cancel)
            values = (block >> (32 - bits)).astype('<i4')
            yield values.view('uint8').reshape(-1, 4)[:, :bits // 8].tobytes()


def soxr_filter(rate):
    # Explicit double precision on both sides prevents implicit integer clipping.
    # No cutoff override, dither, rematrixing, or other audio effects.
    return f'aresample={rate}:resampler=soxr:precision=33:osf=dbl:tsf=dblp:dither_method=0'


def flac_options(compression):
    return ['-compression_level', str(compression), '-frame_size', '4096',
            '-max_prediction_order', '12', '-max_partition_order', '8', '-lpc_coeff_precision', '15', '-threads', '1']


def attenuation_gain(minimum, maximum, bits, headroom_lsb=0, ceiling=1.0):
    """Respect asymmetric signed PCM endpoints; only attenuate if needed.

    Quantization below is deterministic round-to-nearest, ties-to-even. We use
    representable endpoints (not the extra half-LSB rounding interval), reserving
    headroom_lsb only when TPDF is added. ceiling < 1 reserves extra headroom for
    lossy codecs (AAC), while lossless FLAC keeps the exact integer endpoints.
    One double-precision ULP towards zero protects only a computed attenuation.
    """
    if not all(math.isfinite(x) for x in (minimum, maximum)) or minimum > maximum:
        raise ValueError('重采样峰值包含NaN、无穷大或无效范围。')
    if not (math.isfinite(ceiling) and 0 < ceiling <= 1):
        raise ValueError('防削波目标上限无效。')
    scale = 1 << (bits - 1)
    positive_limit = ceiling * (scale - 1 - headroom_lsb) / scale
    negative_limit = -ceiling * (scale - headroom_lsb) / scale
    gain = min(1., positive_limit / maximum if maximum > positive_limit else 1.,
               negative_limit / minimum if minimum < negative_limit else 1.)
    return float(np.nextafter(gain, 0.)) if gain < 1. else 1.


def warning_level(attenuation_db, notice_db=.5, red_db=1.):
    return 'red' if attenuation_db >= red_db else 'notice' if attenuation_db >= notice_db else ''


def _float_blocks(path, info, tools, cancel, progress=lambda _: None, target_rate=DEFAULT_TARGET_RATE, exact_rate=False):
    """Bounded streaming SoXR output, never an integer or lossy intermediate.

    FLAC uses verified PCM. DSD/Ogg use the dedicated FFmpeg decoder. exact_rate
    (used by AAC) resamples to target_rate even when that means upsampling.
    """
    args = [tools.ffmpeg, '-hide_banner', '-v', 'error', '-xerror', '-nostdin',
            '-threads', '1', '-filter_threads', '1']
    if exact_rate:
        if type(target_rate) is not int or target_rate not in TARGET_RATES:
            raise ValueError('目标采样率必须为44100、48000或96000 Hz。')
        output_rate = target_rate
    else:
        output_rate = target_sample_rate(info.rate, target_rate)
    filters = []
    if info.bits in (0, 1):
        args += ['-i', path]
        if info.bits == 1 and output_rate > 48000:
            filters.append(soxr_filter(56448))
        if info.rate != output_rate or info.bits == 1:
            filters.append(soxr_filter(output_rate))
    else:
        rawfmt = {8: 's8', 16: 's16le', 24: 's24le', 32: 's32le'}[info.bits]
        args += ['-f', rawfmt, '-ar', str(info.rate), '-ac', str(info.channels)]
        if info.layout:
            args += ['-channel_layout', info.layout]
        args += ['-i', 'pipe:0']
        if not exact_rate or info.rate != output_rate:
            filters.append(soxr_filter(output_rate))
    args += ['-map', '0:a:0']
    if filters:
        args += ['-af', ','.join(filters)]
    args += ['-c:a', 'pcm_f64le', '-threads', '1', '-f', 'f64le', 'pipe:1']
    check_cancel(cancel)
    process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               creationflags=CHILD_FLAGS)
    stop = threading.Event()
    errors, stderr = [], bytearray()

    def feed():
        try:
            if info.bits in (0, 1):
                return
            for block in _raw_pcm(path, info.bits, cancel, tools):
                process.stdin.write(block)
        except Exception as exc:
            errors.append(exc)
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass

    def drain():
        for block in iter(lambda: process.stderr.read(4096), b''):
            stderr.extend(block)
            del stderr[:-65536]

    def watchdog():
        start = time.monotonic()
        while not stop.wait(.05):
            if cancel.is_set() or time.monotonic() - start > 7200:
                if not cancel.is_set():
                    errors.append(TimeoutError('浮点重采样超时。'))
                if process.poll() is None:
                    process.kill()
                return

    threads = [threading.Thread(target=f, daemon=True) for f in (feed, drain, watchdog)]
    for t in threads:
        t.start()
    frames = 0
    try:
        while True:
            check_cancel(cancel)
            block = process.stdout.read(32768 * info.channels * 8)
            if not block:
                break
            if len(block) % (8 * info.channels):
                raise ValueError('浮点PCM数据不完整。')
            values = np.frombuffer(block, dtype='<f8').reshape(-1, info.channels)
            if not np.isfinite(values).all():
                raise ValueError('重采样浮点PCM出现NaN或无穷大。')
            frames += len(values)
            progress(frames / output_rate)
            yield values
        process.wait(timeout=3)
        check_cancel(cancel)
        if errors and not isinstance(errors[0], BrokenPipeError):
            raise errors[0]
        if process.returncode:
            raise ValueError('浮点重采样失败：' + stderr.decode('utf-8', errors='replace')[-3000:])
        if info.samples:
            expected = info.samples * output_rate / info.rate
            if not frames or abs(frames - expected) > 2:
                raise ValueError('浮点重采样帧数与源时长不一致。')
        elif not frames or abs(frames / output_rate - info.duration) > .15:
            raise ValueError('浮点重采样帧数与源时长不一致。')
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        stop.set()
        for t in threads:
            t.join()
        process.stdout.close()
        process.stderr.close()


def measure_float(path, info, tools, cancel, progress=lambda _: None, target_rate=DEFAULT_TARGET_RATE, exact_rate=False):
    low, high, frames = 0., 0., 0
    digest = hashlib.sha256()
    for block in _float_blocks(path, info, tools, cancel, progress, target_rate, exact_rate):
        if not np.isfinite(block).all():
            raise ValueError('重采样浮点PCM出现NaN或无穷大。')
        low, high = min(low, float(block.min())), max(high, float(block.max()))
        frames += len(block)
        digest.update(block.tobytes())
    return {'minimum': low, 'maximum': high, 'peak': max(-low, high),
            'frames': frames, 'float_sha256': digest.hexdigest()}


def _aac_blocks(path, info, tools, cancel, measurement, gain, verification, progress, rate=48000):
    """Second SoXR pass for AAC: verify the float hash like FLAC and apply one linear gain."""
    float_digest = hashlib.sha256()
    frames = 0
    blocks = _float_blocks(path, info, tools, cancel, progress, rate, True)
    try:
        for block in blocks:
            float_digest.update(block.tobytes())
            scaled = block * gain
            if not np.isfinite(scaled).all():
                raise ValueError('AAC 输入浮点PCM出现NaN或无穷大。')
            frames += len(scaled)
            yield scaled.astype('<f4').tobytes()
        if measurement is not None and (float_digest.hexdigest() != measurement['float_sha256']
                                        or frames != measurement['frames']):
            raise ValueError('两遍SoXR浮点PCM不一致，未发布。')
        verification.update(frames=frames, gain=gain)
    finally:
        blocks.close()


def _quantized_blocks(path, info, tools, cancel, measurement, gain, verification, progress, target_rate=DEFAULT_TARGET_RATE, cd_16bit=True):
    float_digest, pcm_digest = hashlib.sha256(), hashlib.sha256()
    frames, low, high = 0, 0, 0
    bits = target_bit_depth(info.bits, target_rate, cd_16bit)
    scale = 1 << (bits - 1)
    dithering = needs_tpdf(info, target_rate, cd_16bit)
    # Stable per-signal PCG64 seed: independent samples/channels, repeatable
    # validation, and no shared RNG/lock between concurrent files.
    seed = int(measurement['float_sha256'][:16], 16) if dithering else 0
    rng = np.random.Generator(np.random.PCG64(seed)) if dithering else None
    blocks = _float_blocks(path, info, tools, cancel, progress, target_rate)
    try:
        for block in blocks:
            float_digest.update(block.tobytes())
            scaled = block * gain * scale
            if dithering:
                # Non-subtractive TPDF, support (-1,+1) target LSB, 2 LSB p-p.
                # Gain was measured with one LSB of headroom on both endpoints.
                uniforms = rng.random((*scaled.shape, 2))
                scaled = scaled + uniforms[..., 0] - uniforms[..., 1]
            # Check BEFORE rounding/casting. Never clip/saturate a sample.
            if not np.isfinite(scaled).all() or scaled.min() < -scale or scaled.max() > scale - 1:
                raise ValueError('目标浮点PCM超出整数边界；拒绝数值截断。')
            values = np.rint(scaled).astype('<i4')
            low, high = min(low, int(values.min())), max(high, int(values.max()))
            packed = values.view('uint8').reshape(-1, 4)[:, :bits // 8].tobytes()
            pcm_digest.update(packed)
            frames += len(values)
            yield packed
        if float_digest.hexdigest() != measurement['float_sha256'] or frames != measurement['frames']:
            raise ValueError('两遍SoXR浮点PCM不一致，未发布。')
        verification.update(pcm_sha256=pcm_digest.hexdigest(), frames=frames,
                            final_peak=max(-low, high) / scale, dither_seed=seed if dithering else None)
    finally:
        blocks.close()


@dataclass
class Outcome:
    relative: str
    status: str
    detail: str
    input_bytes: int = 0
    output_bytes: int = 0
    seconds: float = 0
    source_rate: int = 0
    kind: str = 'flac'
    audio: dict = field(default_factory=dict)
    warning_level: str = ''


class Optimizer:
    def __init__(self, tools, cancel=None, emit=lambda *a: None, workers=DEFAULT_WORKERS, compression=DEFAULT_COMPRESSION,
                 auto_anticlip=True, notice_db=.5, red_db=1., pause=None):
        validate_workers(workers)
        validate_compression(compression)
        self.tools, self.cancel, self.emit = tools, cancel or threading.Event(), emit
        self.workers, self.compression = workers, compression
        self.pause = pause if pause is not None else threading.Event()
        if not all(math.isfinite(x) for x in (notice_db, red_db)) or not 0 <= notice_db < red_db:
            raise ValueError('衰减提示阈值必须满足 0 ≤ 普通阈值 < 红色阈值。')
        self.auto_anticlip, self.notice_db, self.red_db = bool(auto_anticlip), notice_db, red_db

    def set_workers(self, workers):
        """Change the concurrency limit; applies at the next pause/resume or idle boundary."""
        validate_workers(workers)
        self.workers = workers

    def _one(self, plan, job):
        start = time.monotonic()
        temporary = None
        audio, severity = {}, ''
        source, root = Path(job.source_root or plan.source), Path(plan.output)
        src = source / job.relative
        destination = job.destination or output_relative(job.relative, job.kind, plan.aac_kbps, plan.dsd_multiplier)
        is_aac = plan.aac_kbps and job.kind in ('flac', 'ogg', *dsd.KINDS)
        self.emit('started', job.relative)
        try:
            check_cancel(self.cancel)
            validate_roots(source, root)
            declared = [Path(p) for p in (plan.sources or (plan.source,))]
            valid_root = source in declared or any(source == p.parent for p in declared)
            if not valid_root or source not in src.parents:
                raise ValueError('输入路径已超出预览目录。')
            if canonical(src) != Path(os.path.normcase(str(src.absolute()))):
                raise ValueError('源路径新增了链接，请重新扫描。')
            target = _safe_target(root, destination)
            if sha256(src, self.cancel) != job.source_hash:
                raise ValueError('源文件在扫描后已更新，请重新扫描。')
            if target.exists():
                return Outcome(job.relative, '冲突', '目标在预览后已存在，未覆盖。', kind=job.kind), None
            target.parent.mkdir(parents=True, exist_ok=True)
            # Reserve the uncompressed payload + metadata as conservative upper bound.
            required = job.size + 1024 * 1024
            if plan.dsd_multiplier and job.info:
                required = int(job.info.duration * 44100 * plan.dsd_multiplier / 8 * job.info.channels) + 16777216
            elif is_aac:
                required += int(job.info.duration * plan.aac_kbps * 125)
            elif job.kind in ('flac', *dsd.KINDS) and job.action == '转换':
                required += int(job.info.duration * target_sample_rate(job.info.rate, plan.target_rate)) * job.info.channels * ((target_bit_depth(job.info.bits, plan.target_rate, plan.cd_16bit) + 7) // 8)
            if shutil.disk_usage(target.parent).free < required:
                raise DiskFull('磁盘空间不足以安全处理当前文件。')
            fd, name = tempfile.mkstemp(prefix='.flac-opt-', suffix='.part', dir=target.parent)
            os.close(fd)
            temporary = Path(name)
            if job.action == '复制':
                with src.open('rb') as reader, temporary.open('wb') as writer:
                    while True:
                        check_cancel(self.cancel)
                        chunk = reader.read(1024 * 1024)
                        if not chunk:
                            break
                        writer.write(chunk)
                if sha256(temporary, self.cancel) != job.source_hash:
                    raise ValueError('二进制复制SHA256不一致。')
            elif plan.dsd_multiplier:
                _encode_dsd(src, temporary, job, plan.dsd_multiplier, self.tools, self.cancel,
                            lambda seconds: self.emit('progress', (job.relative, min(.95, seconds / job.info.duration))))
            elif is_aac:
                _verify_source(src, job, self.tools, self.cancel)
                gain, audio, severity, measurement = 1.0, {}, '', None
                base = 0.
                if self.auto_anticlip:
                    # Same FLAC measurement path: SoXR float peak + two-pass hash
                    # verification, then one linear attenuation before encoding.
                    base = .2
                    measurement = measure_float(src, job.info, self.tools, self.cancel,
                        lambda seconds: self.emit('progress', (job.relative, min(base, base * seconds / job.info.duration))),
                        plan.aac_rate, exact_rate=True)
                    gain = attenuation_gain(measurement['minimum'], measurement['maximum'], 24,
                                            ceiling=AAC_PEAK_CEILING)
                    attenuation = -20 * math.log10(gain) if gain < 1 else 0.
                    audio = {'resampled_peak': measurement['peak'],
                             'resampled_minimum': measurement['minimum'],
                             'resampled_maximum': measurement['maximum'],
                             'gain': gain, 'attenuation_db': attenuation,
                             'peak_ceiling': AAC_PEAK_CEILING}
                attempts = 0
                while True:
                    attempts += 1
                    decoded_peak = _encode_aac(src, temporary, job, plan.aac_kbps, self.tools, self.cancel,
                                lambda seconds: self.emit('progress', (job.relative, min(.95, base + (.95 - base) * seconds / job.info.duration))),
                                plan.aac_surround, plan.aac_rate, gain, measurement)
                    if not self.auto_anticlip or decoded_peak <= AAC_PEAK_CEILING or attempts >= 4:
                        break
                    # Lossy AAC reconstruction can ring above the encoder input;
                    # trim once more and re-encode until decoded output fits.
                    trim = attenuation_gain(-decoded_peak, decoded_peak, 24, ceiling=AAC_PEAK_CEILING)
                    if trim >= 1:
                        break
                    gain *= trim
                if self.auto_anticlip:
                    attenuation = -20 * math.log10(gain) if gain < 1 else 0.
                    severity = warning_level(attenuation, self.notice_db, self.red_db)
                    if decoded_peak > 1.0:
                        severity = 'red'  # Iteration exhausted with decoded output still above 0 dBFS.
                    audio.update(gain=gain, attenuation_db=attenuation, decoded_peak=decoded_peak,
                                 encode_attempts=attempts)
            else:
                i = job.info
                output_bits = target_bit_depth(i.bits, plan.target_rate, plan.cd_16bit)
                dithering = needs_tpdf(i, plan.target_rate, plan.cd_16bit)
                original = _pcm_stats(src, self.cancel, details=True, tools=self.tools) if i.bits != 1 else None
                if original and not FLAC(src).info.md5_signature:
                    _full_decode(src, self.tools, self.cancel)
                measurement = measure_float(src, i, self.tools, self.cancel,
                    lambda seconds: self.emit('progress', (job.relative, min(.4, .4 * seconds / i.duration))), plan.target_rate)
                if original is None:
                    original = dict(measurement, full_scale_samples=0)
                gain = attenuation_gain(measurement['minimum'], measurement['maximum'], output_bits, 1 if dithering else 0)
                if gain < 1 and not self.auto_anticlip:
                    raise ValueError('重采样浮点峰值超出目标PCM范围，自动防削波已关闭；未量化、未发布。')
                attenuation = -20 * math.log10(gain) if gain < 1 else 0.
                severity = warning_level(attenuation, self.notice_db, self.red_db)
                audio = {'source_peak': original['peak'], 'source_minimum': original['minimum'],
                         'source_maximum': original['maximum'], 'source_full_scale_samples': original['full_scale_samples'],
                         'resampled_peak': measurement['peak'], 'resampled_minimum': measurement['minimum'],
                         'resampled_maximum': measurement['maximum'], 'gain': gain, 'attenuation_db': attenuation,
                         'soxr_precision': 33, 'compression': self.compression, 'target_rate': plan.target_rate, 'cd_16bit': plan.cd_16bit,
                         'source_bits': i.bits, 'output_bits': output_bits,
                         'dither': 'TPDF 2 LSB peak-to-peak' if dithering else 'none',
                         'dither_headroom_lsb': 1 if dithering else 0,
                         'subset_limits': dict(SUBSET_LIMITS),
                         'quantization': 'nearest-ties-even; TPDF' if dithering else 'nearest-ties-even; no dither'}
                verification = {}
                rawfmt = {8: 's8', 16: 's16le', 24: 's24le', 32: 's32le'}[output_bits]
                args = [self.tools.ffmpeg, '-hide_banner', '-v', 'error', '-xerror', '-nostdin', '-y',
                        '-threads', '1', '-f', rawfmt, '-ar', str(target_sample_rate(i.rate, plan.target_rate)), '-ac', str(i.channels)]
                if i.layout:
                    args += ['-channel_layout', i.layout]
                args += ['-i', 'pipe:0', '-map', '0:a:0', '-map_metadata', '-1', '-c:a', 'flac',
                         '-sample_fmt', 's16' if output_bits <= 16 else 's32', '-bits_per_raw_sample', str(output_bits),
                         *flac_options(self.compression), '-f', 'flac', temporary]
                if output_bits == 32:
                    # FFmpeg otherwise silently encodes s32 as effective 24bit.
                    args[-3:-3] = ['-strict', 'experimental']
                _run(args, self.cancel, timeout=7200,
                     input_blocks=_quantized_blocks(src, i, self.tools, self.cancel, measurement, gain, verification,
                         lambda seconds: self.emit('progress', (job.relative, min(.85, .4 + .45 * seconds / i.duration))), plan.target_rate, plan.cd_16bit))
                if not verification:
                    raise ValueError('目标PCM流未完整完成，未发布。')
                audio.update(verification)
                audio['decoder'] = 'libsndfile完整帧数/PCM MD5验证后解码；仅音频流进入SoXR'
                if i.bits == 1:
                    audio['decoder'] = 'FFmpeg DSD → SoXR；峰值为滤波后 PCM'
                    dsd.transfer(src, temporary, False)
                else:
                    restore_metadata(src, temporary)
            validation_warning = ''
            if plan.dsd_multiplier and job.info:
                _validate_dsd(temporary, job.info, plan.dsd_multiplier, self.tools, self.cancel)
            elif job.info and not is_aac:
                validation_warning = _validate_output(src, temporary, job.info, self.tools, self.cancel, job.action, audio, plan.target_rate, plan.cd_16bit)
                if audio:
                    audio['pcm_verified'] = True
            if sha256(src, self.cancel) != job.source_hash:
                raise ValueError('处理期间源文件已变化，未发布输出。')
            digest = sha256(temporary, self.cancel)
            check_cancel(self.cancel)
            _safe_target(root, destination)
            # Windows os.rename refuses replacement, including concurrent creation.
            if os.name == 'nt':
                temporary.rename(target)
            else:
                os.link(temporary, target)
                temporary.unlink()
            temporary = None
            size = target.stat().st_size
            if job.grow_copy:
                note = f'转码后体积预计变大，已逐字节复制源文件 · {Path(destination).name}'
            elif job.info and (plan.dsd_multiplier or is_aac):
                note = f'{plan.profile()} · 完整解码通过 · {Path(destination).name}'
            else:
                note = 'DSD → FLAC · 完整解码及参数验证通过' if job.kind in dsd.KINDS else '完整解码、参数及标签/封面验证通过' if job.kind == 'flac' else 'SHA256一致'
            if is_aac and audio.get('attenuation_db', 0) > 0:
                prefix = f'SoXR浮点峰值 {audio["resampled_peak"]:.8f} → ' if 'resampled_peak' in audio else ''
                note += (f'；{prefix}统一衰减 {audio["attenuation_db"]:.4f} dB 防削波'
                         f'（解码峰值 {audio["decoded_peak"]:.6f}）')
            if job.warning:
                note += '；' + job.warning
            if validation_warning:
                note += '；' + validation_warning
            if audio and not is_aac:
                note += f'；{audio["source_bits"]} → {audio["output_bits"]} bit · {audio["dither"]}'
                note += (f'；源峰值 {audio["source_peak"]:.8f} → SoXR浮点峰值 {audio["resampled_peak"]:.8f}'
                         f'；统一衰减 {audio["attenuation_db"]:.4f} dB；最终峰值 {audio["final_peak"]:.8f}；目标PCM逐位一致')
                if severity:
                    note += '；' + ('红色警告' if severity == 'red' else '提醒') + '：实测衰减较大（阈值仅用于提示）'
            return Outcome(job.relative, '已复制' if job.action == '复制' else '成功但有警告' if severity else '已转换', note,
                           job.size, size, time.monotonic() - start, job.info.rate if job.info else 0, job.kind, audio, severity), digest
        except Cancelled:
            return Outcome(job.relative, '取消', '已停止，临时文件清理；源文件未修改。', seconds=time.monotonic()-start, kind=job.kind), None
        except Exception as exc:
            if isinstance(exc, DiskFull) or isinstance(exc, OSError) and (exc.errno == errno.ENOSPC or getattr(exc, 'winerror', None) == 112):
                self.cancel.set()
                return Outcome(job.relative, '失败', '磁盘空间不足，整个批次已安全停止。', seconds=time.monotonic()-start, kind=job.kind), None
            return Outcome(job.relative, '失败', str(exc), seconds=time.monotonic()-start, kind=job.kind), None
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)

    def run(self, plan):
        started = time.monotonic()
        target_sample_rate(1, plan.target_rate)
        target_bit_depth(16, plan.target_rate, plan.cd_16bit)
        validate_sources(plan.sources or (plan.source,), Path(plan.output))
        _safe_target(Path(plan.output), INDEX)
        # Establish the root before workers resolve descendants. Concurrent first
        # creation can race Windows GetFinalPathNameByHandle on missing parents.
        Path(plan.output).mkdir(parents=True, exist_ok=True)
        index_updates = {}
        last_save = started
        index_warning = ''

        def flush_index():
            nonlocal last_save, index_warning
            if not index_updates:
                return
            last_save = time.monotonic()
            try:
                path = _safe_target(Path(plan.output), INDEX)
                index = load_settings(path)
                index.update(index_updates)
                save_settings(path, index)
            except (OSError, ValueError) as exc:
                index_warning = f'增量索引未保存，部分成品下次可能显示冲突：{exc}'
            else:
                index_updates.clear()
                index_warning = ''

        results = []
        pending_jobs = []
        for j in plan.jobs:
            if j.action in ('复制', '转换'):
                pending_jobs.append(j)
            else:
                status, detail = j.action, j.detail
                severity = warning_level(j.audio.get('attenuation_db', 0), self.notice_db, self.red_db) if j.audio else ''
                if status == '跳过' and not self.auto_anticlip and j.audio.get('gain', 1) < 1:
                    status, detail, severity = '冲突', '已有成品使用了自动防削波，与当前关闭选项不符；未覆盖，请另选输出目录。', ''
                result = Outcome(j.relative, status, detail, kind=j.kind, audio=j.audio, warning_level=severity)
                results.append(result)
                self.emit('result', result)
        # At most workers futures exist. No unbounded executor queue. The pool
        # is rebuilt at an idle boundary if the worker count changed while paused.
        pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix='flac-opt')
        pool_workers = self.workers
        try:
            iterator = iter(pending_jobs)
            futures = {}
            remaining = len(pending_jobs)
            exhausted = not remaining
            while futures or not exhausted:
                # Pause only at verified file boundaries. Running subprocesses
                # finish normally; no suspended pipe/lock or timeout manipulation.
                if self.pause.is_set() and not futures and not exhausted and not self.cancel.is_set():
                    flush_index()
                    self.emit('paused', True)
                    while self.pause.is_set() and not self.cancel.is_set():
                        self.cancel.wait(.05)
                    if not self.cancel.is_set():
                        self.emit('paused', False)
                if not futures and self.workers != pool_workers:
                    pool.shutdown(wait=False)
                    pool_workers = self.workers
                    pool = ThreadPoolExecutor(max_workers=pool_workers, thread_name_prefix='flac-opt')
                while not exhausted and not self.cancel.is_set() and not self.pause.is_set() and len(futures) < self.workers:
                    job = next(iterator, None)
                    if job is None:
                        exhausted = True
                        break
                    futures[pool.submit(self._one, plan, job)] = job
                    remaining -= 1
                    exhausted = remaining == 0
                if self.cancel.is_set():
                    exhausted = True
                if not futures:
                    if self.pause.is_set() and not exhausted:
                        continue
                    break
                done, _ = wait(futures, timeout=.1, return_when=FIRST_COMPLETED)
                for future in done:
                    job = futures.pop(future)
                    try:
                        result, digest = future.result()
                        if digest is not None:
                            destination = job.destination or output_relative(job.relative, job.kind, plan.aac_kbps, plan.dsd_multiplier)
                            index_updates[destination] = {
                                'source_sha256': job.source_hash, 'output_sha256': digest, 'policy': plan.policy(job),
                                'target_rate': plan.target_rate, 'cd_16bit': plan.cd_16bit,
                                'compression': self.compression, 'audio': result.audio,
                                'warning_level': result.warning_level, 'auto_anticlip': self.auto_anticlip,
                            }
                    except Exception as exc:
                        # A worker failure must never discard other futures or
                        # leave the batch without a per-file final outcome.
                        result = Outcome(job.relative, '失败', f'文件任务异常，其余文件继续处理：{exc}', kind=job.kind)
                    results.append(result)
                    self.emit('result', result)
                if index_updates and time.monotonic() - last_save >= 5:
                    flush_index()
        finally:
            pool.shutdown(wait=True)
        flush_index()
        completed = {r.relative for r in results}
        for job in plan.jobs:
            if job.relative not in completed:
                result = Outcome(job.relative, '取消', '未开始；已取消。', kind=job.kind)
                results.append(result)
                self.emit('result', result)
        summary = summarize(plan, results, self.cancel.is_set())
        summary.update(elapsed_seconds=time.monotonic() - started, workers=self.workers,
                       soxr_precision=33, compression=self.compression, auto_anticlip=self.auto_anticlip,
                       subset_limits=dict(SUBSET_LIMITS),
                       notice_db=self.notice_db, red_db=self.red_db)
        if index_warning:
            summary['index_warning'] = index_warning
        return summary


def summarize(plan, results, cancelled):
    successful = [r for r in results if r.status in ('已复制', '已转换', '成功但有警告') and r.kind in ('flac', 'ogg', *dsd.KINDS)]
    source_bytes = sum(r.input_bytes for r in successful)
    output_bytes = sum(r.output_bytes for r in successful)
    by_rate = {}
    for r in successful:
        row = by_rate.setdefault(str(r.source_rate), {'count': 0, 'input_bytes': 0, 'output_bytes': 0})
        row['count'] += 1
        row['input_bytes'] += r.input_bytes
        row['output_bytes'] += r.output_bytes
    root = Path(plan.output)
    actual_bytes = 0
    size_warnings = []
    if root.exists():
        for directory, dirs, files in os.walk(root, followlinks=False, onerror=lambda exc:size_warnings.append(str(exc))):
            safe_dirs = []
            for d in dirs:
                try:
                    if canonical(Path(directory)/d) == Path(os.path.normcase(str((Path(directory)/d).absolute()))):
                        safe_dirs.append(d)
                except OSError as exc:
                    size_warnings.append(str(exc))
            dirs[:] = safe_dirs
            for name in files:
                p = Path(directory)/name
                try:
                    if not p.is_symlink():
                        actual_bytes += p.stat().st_size
                except OSError as exc:
                    size_warnings.append(str(exc))
    warnings = [r for r in results if r.status in ('已转换', '成功但有警告', '跳过') and r.warning_level]
    return {'source': plan.source, 'sources': list(plan.sources or (plan.source,)), 'merged': plan.merged,
            'preserve_structure': plan.preserve_structure,
            'destinations': {j.relative: j.destination for j in plan.jobs if j.destination} if plan.merged else {},
            'output': plan.output, 'policy': plan.policy(), 'target_rate': plan.target_rate,
            'cd_16bit': plan.cd_16bit, 'aac_kbps': plan.aac_kbps, 'aac_surround': plan.aac_surround,
            'aac_rate': plan.aac_rate, 'aac_coder': aac_coder(plan.aac_kbps) if plan.aac_kbps else '',
            'aac_rc': AAC_RATE_CONTROL if plan.aac_kbps else '',
            'aac_nmr_speed': AAC_NMR_SPEED if plan.aac_kbps else '',
            'profile': plan.profile(), 'dsd_multiplier': plan.dsd_multiplier, 'scanned_dsd': sum(j.kind in dsd.KINDS for j in plan.jobs), 'tool_version': plan.tool_version,
            'cancelled': cancelled, 'scanned_flac': sum(j.kind == 'flac' for j in plan.jobs),
            'scanned_source_bytes': sum(j.size for j in plan.jobs if j.info),
            'counts': dict(Counter(r.status for r in results)), 'successful_source_bytes': source_bytes,
            'successful_output_bytes': output_bytes, 'saved_bytes': source_bytes - output_bytes,
            'saved_percent': (source_bytes - output_bytes) / source_bytes * 100 if source_bytes else 0,
            'average_flac_bytes': output_bytes / len(successful) if successful else 0,
            'actual_output_library_bytes': actual_bytes, 'output_size_warnings': size_warnings, 'by_source_rate': by_rate,
            'anticlip_files': sum(r.audio.get('gain', 1) < 1 for r in successful),
            'max_attenuation_db': max((r.audio.get('attenuation_db', 0) for r in successful), default=0),
            'warning_files': sum(bool(r.warning_level) for r in successful),
            'red_warnings': [asdict(r) for r in sorted(warnings, key=lambda r:r.audio.get('attenuation_db', 0), reverse=True)
                             if r.warning_level == 'red'],
            'failed_files': [asdict(r) for r in results if r.status == '失败'],
            'results': [asdict(r) for r in results]}
