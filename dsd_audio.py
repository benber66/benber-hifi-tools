"""DSD containers and streaming conversion. No intermediate PCM files."""
import os
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from mutagen.dsf import DSF
from mutagen.dsdiff import DSDIFF
from mutagen.flac import FLAC, Picture
from mutagen import File
from mutagen import id3

KINDS = ('dsf', 'dff')
ENCODER = Path(__file__).with_name('dsd_encoder.exe')
FIELDS = dict(title='TIT2', artist='TPE1', album='TALB', albumartist='TPE2',
              tracknumber='TRCK', discnumber='TPOS', date='TDRC', genre='TCON', composer='TCOM')


def inspect(path, stream):
    # ffprobe reports byte rate and can include the cover in DSF duration.
    # Read actual 1-bit sample counts and check declared container boundaries.
    with path.open('rb') as f:
        h = f.read(92)
    size = path.stat().st_size
    if h[:4] == b'DSD ':
        a = DSF(path)
        declared, tags = struct.unpack_from('<QQ', h, 12)
        samples, block, _, chunk, length = struct.unpack_from('<QII4sQ', h, 64)
        payload = ((samples + 32767) // 32768) * 4096 * a.info.channels
        if (declared != size or block != 4096 or chunk != b'data' or length != payload + 12
                or (tags or size) != 92 + payload or tags > size):
            raise ValueError('DSF 数据块长度异常，可能已截断。')
    elif h[:4] == b'FRM8' and int.from_bytes(h[4:12], 'big') + 12 == size:
        a = DSDIFF(path)
    else:
        raise ValueError('DSD 容器无效或文件已截断。')
    rate, channels = a.info.sample_rate, a.info.channels
    if (not stream['codec_name'].startswith('dsd_') or int(stream['sample_rate']) * 8 != rate
            or channels != stream['channels'] or channels not in (1, 2) or a.info.length <= 0):
        raise ValueError('需要未压缩、单声道或双声道的 DSF / DFF。')
    return rate, channels, a.info.length


def tags(source):
    a = File(source)
    if isinstance(a, (DSF, DSDIFF)):
        frames = a.tags or {}
        return ({k: [str(t) for t in frames[v].text] for k, v in FIELDS.items() if v in frames},
                [p for p in frames.values() if isinstance(p, id3.APIC)])
    return ({k: list(a[k]) for k in FIELDS if k in a}, getattr(a, 'pictures', ()))


def transfer(source, output, as_dsf):
    fields, pictures = tags(source)
    if not fields and not pictures:
        return
    a = DSF(output) if as_dsf else FLAC(output)
    if a.tags is None:
        a.add_tags()
    for key, values in fields.items():
        if as_dsf:
            a.tags.add(getattr(id3, FIELDS[key])(encoding=3, text=values))
        else:
            a[key] = values
    for p in pictures:
        if as_dsf:
            a.tags.add(id3.APIC(encoding=3, mime=p.mime, type=p.type, desc=p.desc, data=p.data))
        else:
            pic = Picture()
            pic.mime, pic.type, pic.desc, pic.data = p.mime, p.type, p.desc, p.data
            a.add_picture(pic)
    a.save()


def encode(args, output, rate, info, progress, check, flags, *, input_blocks=None):
    """Connect FFmpeg directly to the encoder; bound diagnostics and kill both on cancel."""
    if not ENCODER.is_file():
        raise ValueError('缺少 dsd_encoder.exe，请重新构建或安装完整版本。')
    command = [str(ENCODER), str(rate), str(info.channels), str(output)]
    start = time.monotonic()
    with tempfile.TemporaryFile() as log:
        stdin = subprocess.PIPE if input_blocks is not None else subprocess.DEVNULL
        decoder = subprocess.Popen(args, stdin=stdin, stdout=subprocess.PIPE,
                                   stderr=log, creationflags=flags)
        children = [decoder]
        feeder = None
        errors = []

        def feed():
            try:
                with decoder.stdin:
                    for block in input_blocks:
                        decoder.stdin.write(block)
            except Exception as exc:
                errors.append(exc)

        try:
            children.append(subprocess.Popen(command, stdin=decoder.stdout, stdout=subprocess.DEVNULL,
                                             stderr=log, creationflags=flags))
            decoder.stdout.close()
            if input_blocks is not None:
                feeder = threading.Thread(target=feed, daemon=True)
                feeder.start()
            while any(p.poll() is None for p in children):
                check()
                if any(p.returncode for p in children):
                    break
                if time.monotonic() - start > 7200:
                    raise TimeoutError('DSD 转换超时。')
                progress(output.stat().st_size * 8 / (info.channels * rate))
                time.sleep(.15)
            if any(p.returncode for p in children):
                log.seek(max(0, log.seek(0, os.SEEK_END) - 3000))
                raise ValueError('DSD 编码失败：' + log.read().decode('utf-8', 'replace'))
        finally:
            decoder.stdout.close()
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait()
            if feeder is not None:
                feeder.join()
            elif decoder.stdin:
                decoder.stdin.close()
        check()
        if errors:
            raise errors[0]


def repack(source, output, info, progress, check):
    """DFF interleaved MSB first -> DSF channel blocks, LSB first. No resampling."""
    from mutagen.dsdiff import DSDIFFFile
    reverse = bytes(int(f'{x:08b}'[::-1], 2) for x in range(256))
    ch = info.channels
    block = ch * 4096
    with source.open('rb') as reader, output.open('wb') as writer:
        chunk = DSDIFFFile(reader)['DSD']
        reader.seek(chunk.data_offset)
        left = chunk.data_size
        if left % ch or left * 8 != info.samples * ch:
            raise ValueError('DFF 声道数据不完整。')
        size = 92 + (left + block - 1) // block * block
        writer.write(struct.pack('<4sQQQ4sQIIIIIIQII4sQ', b'DSD ', 28, size, 0, b'fmt ', 52,
                                 1, 0, ch, ch, info.rate, 1, info.samples, 4096, 0, b'data', size - 80))
        while left:
            check()
            n = min(left, block)
            raw = reader.read(n)
            if len(raw) != n:
                raise ValueError('DFF 数据截断。')
            raw = raw.translate(reverse)
            for c in range(ch):
                writer.write(raw[c::ch].ljust(4096, b'\0'))
            left -= n
            if writer.tell() % (block * 128) == 92:
                progress((chunk.data_size - left) * 8 / (ch * info.rate))
