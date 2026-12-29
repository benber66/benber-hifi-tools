"""Lossless FLAC joining page; all probe, encode and verification work is off the Tk thread."""
from __future__ import annotations

import os
import queue
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from tkinter import ttk, filedialog, messagebox
import tkinter as tk

from mutagen.flac import FLAC

from flac_join import JoinGroup, natural_key, plan_join, run_join
from flac_optimizer import Toolchain, Cancelled
from preferences import save_settings
from ui_support import LatestEvents, POLL_BUDGET, log_ui_error, BatchClock

FLAC_TYPES = [('FLAC 音频', '*.flac'), ('所有文件', '*')]


def suggested_group_name(paths):
    """Suggest a work title from the first file's WORK tag or shared filename prefix."""
    if not paths:
        return ''
    try:
        works = FLAC(paths[0]).get('work')
        if works and works[0].strip():
            return works[0].strip()
    except Exception:
        pass
    stems = [p.stem for p in paths]
    if len(stems) > 1:
        common = os.path.commonprefix([s.casefold() for s in stems])
        cut = max(common.rfind(' - '), common.rfind(' – '), common.rfind(' — '))
        if cut > 6:
            return stems[0][:cut].strip(' -–—')
    return stems[0].strip()


class JoinPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=18)
        self.app = app
        s = app.settings
        self.groups = [JoinGroup(str(g.get('name', '')), tuple(Path(p) for p in g.get('files', [])))
                       for g in s.get('join_groups', [])]
        self.output = tk.StringVar(value=s.get('join_output', ''))
        self.tool_dir = tk.StringVar(value=s.get('ffmpeg_dir', ''))
        self.compression = tk.IntVar(value=s.get('join_compression', 8))
        self.group_name = tk.StringVar(value='')
        self.status = tk.StringVar(value='逐个添加拼接组（每组选 2 个以上同参数 FLAC），先扫描预览再开始拼接。源文件只读，已有输出不覆盖。')
        self.stats = tk.StringVar(value='尚未扫描')
        self.progress_text = tk.StringVar(value='已完成 0 / 0 · 已用时 00:00:00')
        self.active = tk.StringVar(value='')
        self.batch_clock = BatchClock()
        self.clock_after = None
        self.total_files = 0
        self.cancel = threading.Event()
        self.events = LatestEvents()
        self.busy = False
        self.plan = None
        self.tools = None
        self.rows = {}
        self.file_rows = {}
        self.active_jobs = {}
        self.run_counts = Counter()
        self.controls = []
        self.summary = None
        self.columnconfigure(1, weight=1)
        self.rowconfigure(6, weight=1)
        self.rowconfigure(9, weight=1)
        ttk.Label(self, text='大部头无损拼接', style='Title.TLabel').grid(row=0, column=0, columnspan=4, sticky='w')
        ttk.Label(self, text='多个 FLAC 乐章 → 单个 FLAC 作品 · concat 滤镜解码拼接 · 逐比特 PCM 校验后才发布 · 沿用首段标签并改标题',
                  style='Muted.TLabel').grid(row=1, column=0, columnspan=4, sticky='w', pady=(4, 12))
        for row, label, var in [(2, '输出目录', self.output), (3, 'FFmpeg bin目录', self.tool_dir)]:
            ttk.Label(self, text=label).grid(row=row, column=0, sticky='w', padx=(0, 12), pady=3)
            entry = ttk.Entry(self, textvariable=var)
            entry.grid(row=row, column=1, sticky='ew', ipady=4)
            button = ttk.Button(self, text='选择…', command=lambda v=var: self._choose(v))
            button.grid(row=row, column=2, padx=(10, 0), sticky='ew')
            self.controls.extend([entry, button])
        ttk.Label(self, text='FLAC压缩级别（不影响音质）').grid(row=4, column=0, sticky='w', pady=(6, 0))
        level = ttk.Spinbox(self, from_=0, to=12, textvariable=self.compression, width=4)
        level.grid(row=4, column=1, sticky='w', pady=(6, 0))
        self.controls.append(level)

        toolbar = ttk.Frame(self)
        toolbar.grid(row=5, column=0, columnspan=4, sticky='ew', pady=(10, 4))
        ttk.Button(toolbar, text='添加组（选文件）', command=self._add_group_files).pack(side='left')
        ttk.Button(toolbar, text='从文件夹添加组', command=self._add_group_folder).pack(side='left', padx=8)
        self.rename_button = ttk.Button(toolbar, text='保存组名', command=self._rename_group)
        self.rename_button.pack(side='left')
        self.remove_group_button = ttk.Button(toolbar, text='移除选中组', command=self._remove_group)
        self.remove_group_button.pack(side='left', padx=8)
        self.clear_group_button = ttk.Button(toolbar, text='清空所有组', command=self._clear_groups)
        self.clear_group_button.pack(side='left')
        self.controls.extend([self.rename_button, self.remove_group_button, self.clear_group_button])

        group_frame = ttk.Frame(self)
        group_frame.grid(row=6, column=0, columnspan=4, sticky='nsew')
        group_frame.rowconfigure(0, weight=1)
        group_frame.columnconfigure(0, weight=1)
        self.group_table = ttk.Treeview(group_frame, columns=('name', 'count', 'params', 'status'),
                                        show='headings', height=5)
        for key, title, width in [('name', '作品组名 / 输出文件', 320), ('count', '文件数', 70),
                                  ('params', '音频参数', 240), ('status', '预览状态', 340)]:
            self.group_table.heading(key, text=title)
            self.group_table.column(key, width=width, minwidth=60, stretch=key != 'count')
        self.group_table.grid(row=0, column=0, sticky='nsew')
        sy = ttk.Scrollbar(group_frame, orient='vertical', command=self.group_table.yview)
        sy.grid(row=0, column=1, sticky='ns')
        sx = ttk.Scrollbar(group_frame, orient='horizontal', command=self.group_table.xview)
        sx.grid(row=1, column=0, sticky='ew')
        self.group_table.configure(yscrollcommand=sy.set, xscrollcommand=sx.set)
        self.group_table.bind('<<TreeviewSelect>>', self._group_selected)
        for tag, color in [('失败', '#b42318'), ('冲突', '#a16207'), ('已拼接', '#18794e'), ('拼接', '#175871')]:
            self.group_table.tag_configure(tag, foreground=color)

        name_bar = ttk.Frame(self)
        name_bar.grid(row=7, column=0, columnspan=4, sticky='ew', pady=(8, 4))
        ttk.Label(name_bar, text='当前组名 / 输出标题').pack(side='left', padx=(0, 8))
        name_entry = ttk.Entry(name_bar, textvariable=self.group_name, width=46)
        name_entry.pack(side='left')
        name_entry.bind('<Return>', lambda _: self._rename_group())
        self.controls.append(name_entry)

        file_bar = ttk.Frame(self)
        file_bar.grid(row=8, column=0, columnspan=4, sticky='ew', pady=(2, 4))
        self.add_file_button = ttk.Button(file_bar, text='添加文件到本组', command=self._add_files)
        self.add_file_button.pack(side='left')
        self.up_button = ttk.Button(file_bar, text='上移', command=lambda: self._move_file(-1))
        self.up_button.pack(side='left', padx=8)
        self.down_button = ttk.Button(file_bar, text='下移', command=lambda: self._move_file(1))
        self.down_button.pack(side='left')
        self.remove_file_button = ttk.Button(file_bar, text='移出本组', command=self._remove_file)
        self.remove_file_button.pack(side='left', padx=8)
        self.controls.extend([self.add_file_button, self.up_button, self.down_button, self.remove_file_button])

        file_frame = ttk.Frame(self)
        file_frame.grid(row=9, column=0, columnspan=4, sticky='nsew')
        file_frame.rowconfigure(0, weight=1)
        file_frame.columnconfigure(0, weight=1)
        self.file_table = ttk.Treeview(file_frame, columns=('no', 'file', 'folder', 'seconds'),
                                      show='headings', height=6)
        for key, title, width in [('no', '顺序', 55), ('file', '文件名', 380),
                                  ('folder', '所在目录', 300), ('seconds', '时长', 80)]:
            self.file_table.heading(key, text=title)
            self.file_table.column(key, width=width, minwidth=50, stretch=key != 'no')
        self.file_table.grid(row=0, column=0, sticky='nsew')
        fsy = ttk.Scrollbar(file_frame, orient='vertical', command=self.file_table.yview)
        fsy.grid(row=0, column=1, sticky='ns')
        self.file_table.configure(yscrollcommand=fsy.set)

        progress_info = ttk.Frame(self)
        progress_info.grid(row=10, column=0, columnspan=4, sticky='ew', pady=(8, 0))
        ttk.Label(progress_info, textvariable=self.progress_text, style='Progress.TLabel').pack(anchor='w')
        ttk.Label(progress_info, textvariable=self.stats, wraplength=900).pack(anchor='w')
        self.progress = ttk.Progressbar(self, mode='determinate')
        self.progress.grid(row=11, column=0, columnspan=4, sticky='ew', pady=8)
        ttk.Label(self, textvariable=self.active, wraplength=900, style='Muted.TLabel').grid(row=12, column=0, columnspan=4, sticky='ew')
        ttk.Label(self, textvariable=self.status, wraplength=900).grid(row=13, column=0, columnspan=4, sticky='ew', pady=5)
        bottom = ttk.Frame(self)
        bottom.grid(row=14, column=0, columnspan=4, sticky='ew', pady=(8, 0))
        self.preview_button = ttk.Button(bottom, text='扫描 / 预览', command=self.preview)
        self.preview_button.pack(side='left')
        self.start_button = ttk.Button(bottom, text='开始拼接', command=self.start, state='disabled')
        self.start_button.pack(side='left', padx=8)
        self.stop_button = ttk.Button(bottom, text='取消', command=self.stop, state='disabled')
        self.stop_button.pack(side='left')
        ttk.Button(bottom, text='打开输出目录', command=self.open_output).pack(side='right')

        for var in (self.output, self.tool_dir, self.compression):
            var.trace_add('write', lambda *args: self._invalidate())
        self._render_groups()
        self.after(80, self._poll)

    def _emit(self, kind, data):
        self.events.put((kind, data))

    def _invalidate(self):
        if not self.busy:
            self.plan = None
            self.start_button.configure(state='disabled')

    def _set_busy(self, value):
        self.busy = value
        state = 'disabled' if value else 'normal'
        for widget in (*self.controls, self.preview_button, self.start_button, self.add_file_button):
            widget.configure(state=state)
        if not value and self.plan is None:
            self.start_button.configure(state='disabled')
        self.stop_button.configure(state=state if value else 'disabled')
        if not value:
            self._stop_clock()

    def _tick_clock(self):
        self.clock_after = None
        completed = sum(n for s, n in self.run_counts.items() if s != '取消')
        self.progress_text.set(f'已完成 {completed} / {self.total_files} · 已用时 {self.batch_clock.text()}')
        if self.batch_clock.started is not None:
            self.clock_after = self.after(1000, self._tick_clock)

    def _stop_clock(self):
        self.batch_clock.stop()
        if self.clock_after is not None:
            self.after_cancel(self.clock_after)
            self.clock_after = None
        completed = sum(n for s, n in self.run_counts.items() if s != '取消')
        self.progress_text.set(f'已完成 {completed} / {self.total_files} · 已用时 {self.batch_clock.text()}')

    def _selected_group(self):
        selection = self.group_table.selection()
        if not selection:
            return None
        row = selection[0]
        return next((pos for pos, rid in self.rows.items() if rid == row), None)

    def _render_groups(self, keep=None):
        self.group_table.delete(*self.group_table.get_children())
        self.rows.clear()
        plan_by_name = {j.name: j for j in self.plan.groups} if self.plan else {}
        for pos, group in enumerate(self.groups):
            job = plan_by_name.get(group.name)
            params = (f'{job.signature[0]/1000:g} kHz / {job.signature[1]} bit / {job.signature[2]} ch'
                      if job and job.signature else '')
            status = f'{job.action} · {job.detail}' if job else '未预览'
            row = self.group_table.insert('', 'end',
                                          values=(group.name, len(group.files), params, status),
                                          tags=(job.action,) if job else ())
            self.rows[pos] = row
        selected = keep if keep is not None and keep in self.rows else (0 if self.rows else None)
        if selected is not None:
            self.group_table.selection_set(self.rows[selected])
        else:
            self._render_files()

    def _group_selected(self, *_):
        self._render_files()

    def _render_files(self):
        self.file_table.delete(*self.file_table.get_children())
        pos = self._selected_group()
        group = self.groups[pos] if pos is not None and pos < len(self.groups) else None
        self.group_name.set(group.name if group else '')
        if group is None:
            return
        for i, path in enumerate(group.files, 1):
            self.file_table.insert('', 'end', values=(i, path.name, str(path.parent), ''))
        self.file_rows = {i: row for i, row in enumerate(self.file_table.get_children())}

    def _add_group_files(self):
        paths = filedialog.askopenfilenames(parent=self, title='选择一个拼接组的 FLAC 文件', filetypes=FLAC_TYPES)
        if not paths:
            return
        files = tuple(sorted((Path(p) for p in paths), key=natural_key))
        self.groups.append(JoinGroup(suggested_group_name(files), files))
        self._invalidate()
        self._render_groups(keep=len(self.groups) - 1)
        self.status.set(f'已添加 1 个拼接组（{len(files)} 个文件）。可改组名、调整组内顺序，再扫描预览。')

    def _add_group_folder(self):
        folder = filedialog.askdirectory(parent=self, title='选择一个作品文件夹')
        if not folder:
            return
        root = Path(folder)
        files = tuple(sorted(root.glob('*.flac'), key=natural_key))
        if not files:
            messagebox.showinfo('文件夹', '该文件夹下没有 FLAC 文件。', parent=self)
            return
        self.groups.append(JoinGroup(suggested_group_name(files) or root.name, files))
        self._invalidate()
        self._render_groups(keep=len(self.groups) - 1)
        self.status.set(f'已从文件夹添加 1 个拼接组（{len(files)} 个 FLAC）。')

    def _add_files(self):
        pos = self._selected_group()
        if pos is None:
            return
        paths = filedialog.askopenfilenames(parent=self, title='添加文件到当前组', filetypes=FLAC_TYPES)
        if not paths:
            return
        group = self.groups[pos]
        existing = set(group.files)
        added = [Path(p) for p in paths if Path(p) not in existing]
        group.files = tuple(sorted((*group.files, *added), key=natural_key))
        self._invalidate()
        self._render_files()

    def _rename_group(self):
        pos = self._selected_group()
        if pos is None:
            return
        name = self.group_name.get().strip()
        if not name:
            messagebox.showinfo('组名', '请输入作品标题。', parent=self)
            return
        self.groups[pos].name = name
        self._invalidate()
        self._render_groups(keep=pos)

    def _remove_group(self):
        pos = self._selected_group()
        if pos is not None:
            del self.groups[pos]
            self._invalidate()
            self._render_groups(keep=min(pos, len(self.groups) - 1))
            self.status.set('已移除选中组。')

    def _clear_groups(self):
        self.groups.clear()
        self._invalidate()
        self._render_groups()

    def _move_file(self, delta):
        pos = self._selected_group()
        selection = self.file_table.selection()
        if pos is None or not selection:
            return
        index = int(self.file_table.item(selection[0], 'values')[0]) - 1
        target = index + delta
        files = list(self.groups[pos].files)
        if not 0 <= target < len(files):
            return
        files[index], files[target] = files[target], files[index]
        self.groups[pos].files = tuple(files)
        self._invalidate()
        self._render_files()
        self.file_table.selection_set(self.file_rows[target])

    def _remove_file(self):
        pos = self._selected_group()
        selection = self.file_table.selection()
        if pos is None or not selection:
            return
        index = int(self.file_table.item(selection[0], 'values')[0]) - 1
        files = list(self.groups[pos].files)
        del files[index]
        self.groups[pos].files = tuple(files)
        self._invalidate()
        self._render_files()

    def _choose(self, var):
        value = filedialog.askdirectory(parent=self, initialdir=var.get() or str(self.app.app_dir))
        if value:
            var.set(value)

    def persist(self):
        self.app.settings.update(join_groups=[{'name': g.name, 'files': [str(p) for p in g.files]}
                                              for g in self.groups],
                                 join_output=self.output.get().strip(),
                                 join_compression=self.compression.get(),
                                 ffmpeg_dir=self.tool_dir.get().strip())
        self.app._persist()

    def _validate(self):
        if not self.output.get().strip():
            raise ValueError('请选择独立的输出目录。')
        if not self.groups:
            raise ValueError('请至少添加一个拼接组。')
        return self.groups, Path(self.output.get().strip())

    def preview(self):
        if self.busy:
            return
        try:
            groups, output = self._validate()
            self.persist()
        except Exception as exc:
            messagebox.showerror('拼接设置', str(exc), parent=self)
            return
        self.cancel.clear()
        self._stop_clock()
        self.batch_clock.reset()
        self.run_counts.clear()
        self.total_files = 0
        self.plan = None
        self.summary = None
        self.active_jobs.clear()
        self._set_busy(True)
        self.progress.configure(mode='indeterminate')
        self.progress.start(12)
        self.status.set('正在检查 FFmpeg 并逐组探测 FLAC 参数…')
        tool_dir = self.tool_dir.get().strip()

        def worker():
            try:
                tools = Toolchain.discover(tool_dir, self.cancel)
                plan = plan_join(groups, output, tools, self.cancel, self._emit)
                try:
                    save_settings(self.app.app_dir / 'reports' / '无损拼接预览.json',
                                  {'output': str(plan.output),
                                   'groups': [{'name': j.name, 'files': [str(p) for p in j.files],
                                               'action': j.action, 'detail': j.detail}
                                              for j in plan.groups]})
                except OSError:
                    pass
                self._emit('plan', (plan, tools))
            except Exception as exc:
                self._emit('error', str(exc))
        threading.Thread(target=worker, daemon=True).start()

    def start(self):
        if self.busy or self.plan is None:
            return
        try:
            groups, output = self._validate()
            if output != self.plan.output or [(g.name, g.files) for g in groups] != [(j.name, j.files) for j in self.plan.groups]:
                raise ValueError('拼接组或输出路径已变化，请重新预览。')
            compression = self.compression.get()
            if not 0 <= compression <= 12:
                raise ValueError('FLAC 压缩级别须在 0–12 之间。')
        except Exception as exc:
            messagebox.showerror('拼接设置', str(exc), parent=self)
            return
        self.cancel.clear()
        self.batch_clock.reset()
        self.run_counts.clear()
        self.total_files = sum(j.action == '拼接' for j in self.plan.groups)
        self._stop_clock()
        self.batch_clock.start()
        self._tick_clock()
        self._set_busy(True)
        self.progress.configure(mode='determinate', maximum=max(1, self.total_files), value=0)
        self.status.set(f'输出：{self.plan.output} · FLAC 压缩级别 {compression} · 源文件只读，逐比特校验后发布。')
        plan = self.plan

        def worker():
            began = time.monotonic()
            try:
                summary = run_join(plan, self.cancel, self._emit, compression)
                report = self.app.app_dir / 'reports' / f'无损拼接-{datetime.now():%Y%m%d-%H%M%S-%f}.json'
                try:
                    save_settings(report, summary)
                    summary['report'] = str(report)
                except OSError as exc:
                    summary['report_warning'] = str(exc)
                self._emit('done', summary)
            except Cancelled:
                self._emit('done', {'groups': [], 'counts': {}, 'cancelled': True,
                                    'seconds': time.monotonic() - began, 'output': str(plan.output)})
            except Exception as exc:
                self._emit('error', str(exc))
        threading.Thread(target=worker, daemon=True).start()

    def stop(self):
        self.cancel.set()
        self.stop_button.configure(state='disabled')
        self.status.set('正在取消、结束在途 FFmpeg 并清理临时文件；已通过校验的成品保留。')

    def open_output(self):
        if self.output.get().strip() and Path(self.output.get().strip()).is_dir():
            os.startfile(self.output.get().strip())

    def _row_for_name(self, name):
        return next((rid for pos, rid in self.rows.items()
                     if pos < len(self.groups) and self.groups[pos].name == name), None)

    def _poll(self):
        deadline = time.monotonic() + POLL_BUDGET
        counts_changed = False
        try:
            for _ in range(64):
                if time.monotonic() >= deadline:
                    break
                kind, data = self.events.get_nowait()
                if kind == 'scanning':
                    self.active.set('扫描：' + data)
                elif kind == 'planned':
                    pass  # The complete plan is rendered on 'plan'.
                elif kind == 'plan':
                    self.plan, self.tools = data
                    self.progress.stop()
                    self.progress.configure(mode='determinate', value=0)
                    self.total_files = sum(j.action == '拼接' for j in self.plan.groups)
                    summary = self.plan.summary()
                    self.stats.set(' · '.join(f'{k} {v}' for k, v in summary.items()))
                    self.status.set(f'共 {len(self.plan.groups)} 组 · 待拼接 {summary.get("拼接", 0)} · 冲突 {summary.get("冲突", 0)}。'
                                    f'输出：{self.plan.output} · {self.tools.version}。确认无误后点击“开始拼接”。')
                    self.active.set('')
                    self._render_groups(keep=self._selected_group())
                    self._set_busy(False)
                elif kind == 'started':
                    self.active_jobs[data] = 0
                    row = self._row_for_name(data)
                    if row:
                        self.group_table.set(row, 'status', '处理中')
                elif kind == 'progress':
                    name, fraction = data
                    if name in self.active_jobs:
                        self.active_jobs[name] = fraction
                elif kind == 'result':
                    self.run_counts[data['status']] += 1
                    self.active_jobs.pop(data['name'], None)
                    self.events.discard_progress(data['name'])
                    row = self._row_for_name(data['name'])
                    if row:
                        self.group_table.set(row, 'status', f'{data["status"]} · {data["detail"]}')
                        self.group_table.item(row, tags=(data['status'],))
                    counts_changed = True
                elif kind == 'done':
                    self.summary = data
                    c = data['counts']
                    self.run_counts = Counter(c)
                    self.progress['value'] = sum(c.values())
                    self.stats.set(' · '.join(f'{k} {v}' for k, v in c.items()))
                    self.status.set(f'{"已取消" if data.get("cancelled") else "完成"} · 已用时 {data["seconds"]:.1f}s · '
                                    f'已拼接 {c.get("已拼接", 0)} · 冲突 {c.get("冲突", 0)} · 失败 {c.get("失败", 0)}。'
                                    f'报告：{data.get("report", data.get("report_warning", ""))}')
                    self._stop_clock()
                    self.plan = None
                    self.active_jobs.clear()
                    self.active.set('')
                    self._set_busy(False)
                    counts_changed = False
                elif kind == 'error':
                    self.progress.stop()
                    self.status.set(data)
                    self.active_jobs.clear()
                    self.active.set('')
                    self._set_busy(False)
        except queue.Empty:
            pass
        except Exception:
            log_ui_error(self.app.app_dir)
            self.status.set('界面刷新异常已记录到 reports/gui-errors.log；后台任务继续，可取消。')
        finally:
            try:
                if counts_changed and self.plan is not None:
                    self.progress['value'] = sum(self.run_counts.values())
                    self._stop_clock()
                if self.active_jobs:
                    self.active.set(f'在途任务 {len(self.active_jobs)}：' +
                                    '；'.join(f'{name} {fraction:.0%}' for name, fraction in
                                              list(self.active_jobs.items())[:3]))
            except Exception:
                log_ui_error(self.app.app_dir)
            try:
                if self.winfo_exists():
                    self.after(16 if not self.events.empty() else 80, self._poll)
            except tk.TclError:
                pass
