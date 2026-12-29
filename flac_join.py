"""Lossless FLAC movement joining: multiple FLAC files -> one FLAC work.

Audio is decoded with the concat filter and re-encoded as FLAC (bit-exact PCM),
never stream-copied across files: FLAC has no per-file timestamps, so stream
copying produces broken durations and non-monotonic DTS. Every output is
verified by comparing the SHA-256 of the decoded PCM of the concatenated
sources against the decoded PCM of the output before it is published.
Existing destination files are never overwritten; source files are read-only.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from mutagen.flac import FLAC

from flac_optimizer import (Toolchain, AudioInfo, probe, canonical, validate_sources,
                            check_cancel, _run, CHILD_FLAGS, Cancelled)

INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_NAMES = {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)),
                  *(f'LPT{i}' for i in range(1, 10))}
DROP_TAGS = frozenset({'movement', 'isrc', 'title', 'tracknumber', 'track'})


def natural_key(path: Path):
    return [int(part) if part.isdigit() else part.casefold()
            for part in re.split(r'(\d+)', Path(path).name)]


def safe_output_name(name: str) -> str:
    text = INVALID_NAME.sub('_', name.strip()).strip(' .')
    if not text or text.split('.')[0].upper() in RESERVED_NAMES:
        raise ValueError('组名不是有效的 Windows 文件名。')
    return text


@dataclass
class JoinGroup:
    name: str
    files: tuple[Path, ...]


@dataclass
class JoinJob:
    name: str
    files: tuple[Path, ...]
    destination: Path
    action: str
    detail: str
    signature: tuple = ()
    samples: int = 0
    duration: float = 0.
    covers: bool = False


@dataclass
class JoinPlan:
    groups: tuple[JoinJob, ...]
    output: Path
    tools: Toolchain

    def summary(self):
        counts = {}
        for job in self.groups:
            counts[job.action] = counts.get(job.action, 0) + 1
        return counts


def _inspect(path: Path, tools: Toolchain, cancel) -> tuple[AudioInfo | None, str]:
    if not path.is_file():
        return None, '文件不存在'
    if path.suffix.lower() != '.flac':
        return None, '仅支持 FLAC 文件'
    try:
        return probe(path, tools, cancel), ''
    except Exception as exc:
        return None, str(exc)


def plan_join(groups, output, tools: Toolchain, cancel, emit=lambda kind, data: None) -> JoinPlan:
    """Validate groups and build a preview plan; never write to source or output."""
    check_cancel(cancel)
    groups = [JoinGroup(str(g.name).strip(), tuple(Path(p) for p in g.files)) for g in groups]
    if not groups:
        raise ValueError('请至少添加一个拼接组。')
    dest_dir = Path(output)
    if not dest_dir.is_absolute():
        raise ValueError('输出目录必须使用完整路径。')
    all_files = [f for g in groups for f in g.files]
    if not all_files:
        raise ValueError('请为拼接组选择至少一个 FLAC 文件。')
    validate_sources([f.parent for f in all_files], dest_dir)
    dest_dir = canonical(dest_dir)

    seen_files = {}
    used_names = set()
    jobs = []
    for index, group in enumerate(groups, 1):
        check_cancel(cancel)
        emit('scanning', group.name)
        job = None
        if not group.files:
            job = JoinJob(group.name or f'组 {index}', (), dest_dir / '_', '冲突', '组内没有文件')
        elif len(group.files) < 2:
            job = JoinJob(group.name or f'组 {index}', group.files, dest_dir / '_', '冲突', '每组至少需要 2 个 FLAC 文件')
        else:
            infos, problems = [], []
            for path in group.files:
                info, error = _inspect(path, tools, cancel)
                if error:
                    problems.append(f'{path.name}：{error}')
                else:
                    infos.append((path, info))
            duplicates = [p.name for p in group.files if canonical(p) in seen_files]
            for path in group.files:
                seen_files.setdefault(canonical(path), f'组 {index}')
            if duplicates:
                problems.append('组内重复文件：' + '、'.join(duplicates))
            signatures = {(i.rate, i.bits, i.channels, i.layout) for _, i in infos}
            if len(signatures) > 1:
                problems.append('组内音频参数不一致：' + '；'.join(
                    f'{p.name} ({i.rate}Hz/{i.bits}bit/{i.channels}ch)' for p, i in infos))
            name = group.name or f'组 {index}'
            try:
                safe = safe_output_name(name)
                destination = dest_dir / f'{safe}.flac'
                if safe.casefold() in used_names:
                    problems.append('组名重复，输出文件会冲突')
                used_names.add(safe.casefold())
            except ValueError as exc:
                destination, problems = dest_dir / '_', [*problems, str(exc)]
            signature = signatures.pop() if len(signatures) == 1 else ()
            covers = bool(FLAC(group.files[0]).pictures) if not problems else False
            if destination.exists() and not problems:
                problems.append('输出文件已存在，未覆盖')
            detail = '；'.join(problems) if problems else (
                f'{len(group.files)} 个文件 · {signature[0]/1000:g} kHz / {signature[1]} bit / '
                f'{signature[2]} 声道 · 无损拼接并逐比特校验')
            job = JoinJob(name, group.files, destination, '冲突' if problems else '拼接', detail,
                          signature, sum(i.samples for _, i in infos),
                          sum(i.duration for _, i in infos), covers)
        emit('planned', job)
        jobs.append(job)
    return JoinPlan(tuple(jobs), dest_dir, tools)


def _pcm_digest(paths, tools: Toolchain, cancel, bits: int) -> tuple[str, int]:
    """Stream-decode files to raw little-endian PCM and hash the exact bytes."""
    codec = 'pcm_s32le' if bits == 32 else 'pcm_s24le'
    raw_format = 's32le' if bits == 32 else 's24le'
    digest = hashlib.sha256()
    total = 0
    for path in paths:
        check_cancel(cancel)
        args = [str(tools.ffmpeg), '-hide_banner', '-v', 'error', '-xerror', '-i', str(path),
                '-map', '0:a:0', '-c:a', codec, '-f', raw_format, '-']
        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   creationflags=CHILD_FLAGS)
        try:
            while True:
                check_cancel(cancel)
                chunk = process.stdout.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
            process.stdout.close()
            error = process.stderr.read()
            process.stderr.close()
            code = process.wait(timeout=30)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        if code:
            raise ValueError(error.decode('utf-8', errors='replace')[-1000:] or f'解码失败（{path.name}）')
    return digest.hexdigest(), total


def join_tags(name: str, first: Path, index: int) -> dict[str, list[str]]:
    """Carry over the first movement's tags, retitle to the work and drop movement-only tags."""
    tags = {}
    for key, values in (FLAC(first).tags or {}).items():
        lower = key.lower()
        if lower not in DROP_TAGS:
            tags[lower] = list(values)
    tags['title'] = [name]
    tags['tracknumber'] = [str(index)]
    return tags


def _join_args(job: JoinJob, index: int, temp: Path, tools: Toolchain, compression: int):
    args = [str(tools.ffmpeg), '-hide_banner', '-loglevel', 'error', '-xerror', '-y']
    for path in job.files:
        args += ['-i', str(path)]
    graph = ''.join(f'[{i}:a:0]' for i in range(len(job.files))) + f'concat=n={len(job.files)}:v=0:a=1[a]'
    args += ['-filter_complex', graph, '-map', '[a]', '-map_metadata', '-1']
    if job.covers:
        args += ['-map', '0:v:0', '-c:v', 'copy', '-disposition:v', 'attached_pic']
    args += ['-c:a', 'flac', '-compression_level', str(compression)]
    args += ['-progress', 'pipe:1', '-nostats', '-f', 'flac', str(temp)]
    return args


def _apply_tags(path: Path, job: JoinJob, index: int):
    """Write multi-value Vorbis comments without touching audio frames."""
    tags = FLAC(path)
    tags.clear()
    for key, values in join_tags(job.name, job.files[0], index).items():
        tags[key] = values
    tags.save()


def run_join(plan: JoinPlan, cancel, emit=lambda kind, data: None, compression: int = 8) -> dict:
    """Execute every planned join; publish only after bit-exact PCM verification."""
    check_cancel(cancel)
    if not 0 <= compression <= 12:
        raise ValueError('FLAC 压缩级别须在 0–12 之间。')
    results = []
    started = time.monotonic()
    for index, job in enumerate(plan.groups, 1):
        check_cancel(cancel)
        if job.action != '拼接':
            results.append({'name': job.name, 'status': job.action, 'detail': job.detail, 'seconds': 0.})
            emit('result', {'name': job.name, 'status': job.action, 'detail': job.detail, 'seconds': 0.})
            continue
        emit('started', job.name)
        began = time.monotonic()
        temp = plan.output / f'.join-{uuid.uuid4().hex}.flac'
        try:
            _run(_join_args(job, index, temp, tools=plan.tools, compression=compression), cancel,
                 progress=lambda seconds: emit('progress', (job.name, min(1., seconds / max(.001, job.duration)))),
                 timeout=max(600, int(job.duration * 4)))
            check_cancel(cancel)
            _apply_tags(temp, job, index)
            emit('scanning', f'校验 {job.name} 的逐比特 PCM…')
            bits, channels = job.signature[1], job.signature[2]
            source_digest, source_bytes = _pcm_digest(job.files, plan.tools, cancel, bits)
            output_digest, output_bytes = _pcm_digest([temp], plan.tools, cancel, bits)
            width = 4 if bits == 32 else 3
            expected_bytes = job.samples * channels * width
            if output_digest != source_digest or output_bytes != expected_bytes or output_bytes != source_bytes:
                raise ValueError('逐比特 PCM 校验未通过，已丢弃临时文件，未发布。')
            if FLAC(temp).info.total_samples != job.samples:
                raise ValueError('输出总采样数与源不一致，已丢弃临时文件，未发布。')
            if job.destination.exists():
                raise FileExistsError('输出文件在执行期间被创建，未覆盖。')
            temp.replace(job.destination)
            status, detail = '已拼接', f'PCM SHA-256 {source_digest[:16]}… · 逐比特一致 · {job.samples} 采样帧'
        except Cancelled:
            temp.unlink(missing_ok=True)
            raise
        except Exception as exc:
            temp.unlink(missing_ok=True)
            status, detail = '冲突' if isinstance(exc, FileExistsError) else '失败', str(exc)[-1000:]
        seconds = time.monotonic() - began
        item = {'name': job.name, 'status': status, 'detail': detail, 'seconds': seconds,
                'destination': str(job.destination) if status == '已拼接' else ''}
        results.append(item)
        emit('result', item)
    summary = {'groups': results, 'counts': {s: sum(r['status'] == s for r in results)
                                             for s in ('已拼接', '冲突', '失败', '跳过') if any(r['status'] == s for r in results)},
               'cancelled': False, 'seconds': time.monotonic() - started, 'output': str(plan.output)}
    emit('done', summary)
    return summary
