"""FLAC page; all filesystem, probe, and conversion work runs off the Tk thread."""
from __future__ import annotations

import os
import queue
import threading
import time
from dataclasses import asdict
from collections import Counter
from datetime import datetime
from itertools import islice
from pathlib import Path
from tkinter import ttk, filedialog, messagebox
import tkinter as tk

from preferences import save_settings
from flac_optimizer import (Toolchain, Optimizer, scan, validate_sources, canonical,
                            DEFAULT_WORKERS, DEFAULT_COMPRESSION,
                            Cancelled, validate_workers, validate_compression)
from ui_support import LatestEvents, POLL_BUDGET, log_ui_error, BatchClock

TARGET_LABELS = {'96 kHz · 保留位深': (96000, False), '48 kHz · 保留位深': (48000, False),
                 '44.1 kHz · 保留位深': (44100, False), '44.1 kHz · 最高16bit': (44100, True)}
DSD_LABELS = {f'DSD{m} · {m * .0441:g} MHz · DSF': m for m in (64, 128)}
TV_AAC_LABELS = {f'电视盒子 AAC-LC · {kbps} kbps': kbps for kbps in (128, 256, 320)}
AUDIO_SUFFIXES = {'.flac', '.dsf', '.dff', '.ogg'}


class SourcePicker(tk.Toplevel):
    """Select files and/or folders as audio sources, singly or in bulk."""
    def __init__(self, parent, paths, single=False):
        super().__init__(parent)
        self.single = single
        self.title('选择音频源' if single else '选择多个音频源')
        self.transient(parent.winfo_toplevel())
        self.geometry('850x530')
        self.minsize(680, 450)
        self.result = None
        self.paths = []
        self.location = tk.StringVar()
        self.count = tk.StringVar()
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        self.rowconfigure(5, weight=1)
        bar = ttk.Frame(self)
        bar.grid(row=0, column=0, sticky='ew', padx=14, pady=10)
        ttk.Button(bar, text='上一级', command=lambda: self.show(self.folder.parent)).pack(side='left')
        ttk.Button(bar, text='浏览位置…', command=self.browse).pack(side='right')
        field = ttk.Entry(bar, textvariable=self.location)
        field.pack(side='left', fill='x', expand=True, padx=8)
        field.bind('<Return>', lambda _: self.show(Path(self.location.get().strip())))
        hint = ('单击文件或文件夹选中，双击文件夹进入；可切换位置。' if single else
                '按 Ctrl 或 Shift 多选文件或文件夹，双击文件夹进入；可切换位置继续添加。')
        ttk.Label(self, text=hint).grid(row=1, column=0, sticky='w', padx=14)
        self.available = self.box(2, single=single)
        self.available.bind('<Double-1>', self.enter)
        actions = ttk.Frame(self)
        actions.grid(row=3, column=0, sticky='ew', padx=14, pady=5)
        if not single:
            ttk.Button(actions, text='添加选中 ↓', command=self.add_selected).pack(side='left')
            ttk.Button(actions, text='添加当前位置', command=lambda: self.add([self.folder])).pack(side='left', padx=8)
            ttk.Button(actions, text='清空列表', command=self.clear).pack(side='right')
            ttk.Button(actions, text='移除选中', command=self.remove).pack(side='right', padx=8)
        ttk.Label(self, textvariable=self.count).grid(row=4, column=0, sticky='w', padx=14)
        self.chosen = self.box(5, single=single)
        self.chosen.bind('<Delete>', lambda _: self.remove())
        if single:
            self.chosen.configure(state='disabled')
        footer = ttk.Frame(self)
        footer.grid(row=6, column=0, sticky='ew', padx=14, pady=12)
        ttk.Button(footer, text='确定', command=self.accept).pack(side='right')
        ttk.Button(footer, text='取消', command=self.destroy).pack(side='right', padx=8)
        note = '选择单个文件或文件夹作为音频源。' if single else '多个源默认合并到同一层，歌曲重名时自动编号；全选文件夹时可勾选“保留文件结构”。'
        ttk.Label(footer, text=note).pack(side='left')
        self.bind('<Escape>', lambda _: self.destroy())
        self.add(paths)
        self.folder = Path.home()
        initial = self.paths[-1].parent if self.paths else self.folder
        self.show(initial if initial.is_dir() else self.folder)
        self.grab_set()

    def box(self, row, single=False):
        frame = ttk.Frame(self)
        frame.grid(row=row, column=0, sticky='nsew', padx=14, pady=5)
        mode = 'browse' if single else 'extended'
        box = tk.Listbox(frame, selectmode=mode, exportselection=False, height=7)
        scroll = ttk.Scrollbar(frame, command=box.yview)
        scroll.pack(side='right', fill='y')
        box.configure(yscrollcommand=scroll.set)
        box.pack(fill='both', expand=True)
        box.bind('<Control-a>', lambda _: (box.selection_set(0, 'end'), 'break')[1])
        return box

    def show(self, folder):
        try:
            folder = folder.absolute()
            children = sorted((p for p in folder.iterdir()
                               if p.is_dir() or (p.is_file() and p.suffix.lower() in AUDIO_SUFFIXES)),
                              key=lambda p: (not p.is_dir(), p.name.casefold()))
        except OSError as exc:
            self.location.set(str(self.folder))
            messagebox.showerror('无法打开目录', str(exc), parent=self)
            return
        self.folder = folder
        self.location.set(str(folder))
        self.available.delete(0, 'end')
        for p in children:
            self.available.insert('end', p.name)

    def enter(self, event):
        if not self.available.curselection():
            return
        name = self.available.get(self.available.nearest(event.y))
        target = self.folder / name
        if target.is_dir():
            self.show(target)
        elif self.single:
            self.add([target])
            self.accept()
        else:
            self.add([target])

    def browse(self):
        path = filedialog.askdirectory(parent=self, initialdir=str(self.folder))
        if path:
            self.show(Path(path))

    def add_selected(self):
        self.add([self.folder / self.available.get(i) for i in self.available.curselection()])
        self.available.selection_clear(0, 'end')

    def add(self, paths):
        for path in paths:
            if Path(path) not in self.paths:
                self.paths.append(Path(path))
                self.chosen.insert('end', str(path))
        self.count.set(f'已添加 {len(self.paths)} 个音频源')

    def remove(self):
        for i in reversed(self.chosen.curselection()):
            self.chosen.delete(i)
            del self.paths[i]
        self.count.set(f'已添加 {len(self.paths)} 个音频源')

    def clear(self):
        self.chosen.selection_set(0, 'end')
        self.remove()

    def accept(self):
        if self.single:
            if self.available.curselection():
                self.paths = [self.folder / self.available.get(self.available.curselection()[0])]
            if not self.paths:
                messagebox.showinfo('音频源', '请选择一个文件或文件夹。', parent=self)
                return
            self.result = self.paths
            self.destroy()
            return
        self.add_selected()
        if not self.paths:
            messagebox.showinfo('音频源', '请至少选择一个文件或文件夹。', parent=self)
            return
        self.result = self.paths
        self.destroy()


class OptimizerPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=18)
        self.app = app
        s = app.settings
        paths = s.get('optimizer_sources') or [s.get('optimizer_source', '')]
        self.source = tk.StringVar(value=' | '.join(paths))
        self.output = tk.StringVar(value=s.get('optimizer_output', ''))
        self.tool_dir = tk.StringVar(value=s.get('ffmpeg_dir', ''))
        self.workers = tk.IntVar(value=s.get('optimizer_workers', DEFAULT_WORKERS))
        # One-time migration to the user's quality/size-first profile. Later
        # explicit compression choices remain persistent within this profile.
        self.pcm_workers = self.workers
        self.dsd_workers = tk.IntVar(value=s.get('optimizer_dsd_workers', 8))
        saved_level = s.get('optimizer_compression', DEFAULT_COMPRESSION)
        try:
            validate_compression(saved_level)
        except ValueError:
            saved_level = DEFAULT_COMPRESSION
        self.compression = tk.IntVar(value=saved_level
                                     if s.get('optimizer_encoding_profile') == 'cd16-level12-v1' else DEFAULT_COMPRESSION)
        saved_rate = s.get('optimizer_target_rate', 96000)
        saved_cd = saved_rate == 44100 and s.get('optimizer_cd_16bit', True)
        self.target = tk.StringVar(value=next((label for label,profile in TARGET_LABELS.items()
                                             if profile == (saved_rate, saved_cd)), next(iter(TARGET_LABELS))))
        saved_aac = s.get('optimizer_aac_kbps')
        if saved_aac in (128, 192, 256, 320):
            # Legacy 192 kbps and surround settings still migrate to stereo 128.
            kbps = saved_aac if saved_aac in (256, 320) and s.get('optimizer_aac_surround') is False else 128
            # All AAC tiers encode at 48 kHz; ignore any legacy saved rate.
            self.target.set(f'电视盒子 AAC-LC · {kbps} kbps')
        for label, m in DSD_LABELS.items():
            if s.get('optimizer_dsd_multiplier') == m:
                self.target.set(label)
        self.policy_text = tk.StringVar()
        self.preserve_structure = tk.BooleanVar(value=bool(s.get('optimizer_preserve_structure', False)))
        self.anticlip = tk.BooleanVar(value=s.get('optimizer_anticlip', True))
        self.notice_db = tk.DoubleVar(value=s.get('optimizer_notice_db', .5))
        self.red_db = tk.DoubleVar(value=s.get('optimizer_red_db', 1.))
        self.status = tk.StringVar(value='选择音频源（文件或文件夹）和独立输出目录，先扫描预览。DSD 输出单独记忆并行数，默认 8。')
        self.stats = tk.StringVar(value='尚未扫描')
        self.progress_text = tk.StringVar(value='已完成 0 / 0 · 已用时 00:00:00')
        self.batch_clock = BatchClock()
        self.clock_after = None
        self.total_files = 0
        self.active = tk.StringVar(value='')
        self.cancel = threading.Event()
        self.pause_event = threading.Event()
        self.batch_running = False
        self.events = LatestEvents()
        self.busy = False
        self.plan = None
        self.optimizer = None
        self.tools = None
        self.rows = {}
        self.active_jobs = {}
        self.controls = []
        self.summary = None
        self.pending_warnings = iter(())
        self.run_counts = Counter()
        self.columnconfigure(1, weight=1)
        self.rowconfigure(7, weight=1)
        ttk.Label(self, text='Benber HiFi Tools', style='Title.TLabel').grid(row=0, column=0, columnspan=4, sticky='w')
        ttk.Label(self, textvariable=self.policy_text,
                  style='Muted.TLabel').grid(row=1, column=0, columnspan=4, sticky='w', pady=(4, 12))
        for row, label, var in [(2, '音频源', self.source), (3, '输出目录', self.output), (4, 'FFmpeg bin目录', self.tool_dir)]:
            ttk.Label(self, text=label).grid(row=row, column=0, sticky='w', padx=(0, 12), pady=3)
            entry = ttk.Entry(self, textvariable=var)
            entry.grid(row=row, column=1, sticky='ew', ipady=4)
            button = ttk.Button(self, text='选择…', command=lambda v=var: self._choose(v))
            button.grid(row=row, column=2, padx=(10, 0), sticky='ew')
            if var is self.source:
                self.multi_button = ttk.Button(self, text='多选…', command=self._pick_sources)
                self.multi_button.grid(row=row, column=3, padx=(6, 0))
                self.controls.append(self.multi_button)
            self.controls.extend([entry, button])
        self.preserve_check = ttk.Checkbutton(self, text='保留文件结构', variable=self.preserve_structure)
        self.preserve_check.grid(row=3, column=3, padx=(6, 0))
        self.preserve_check.grid_remove()
        self.controls.append(self.preserve_check)
        settings_frame = ttk.Frame(self)
        settings_frame.grid(row=5, column=0, columnspan=4, sticky='ew', pady=(8, 6))
        options = ttk.Frame(settings_frame)
        options.pack(fill='x')
        ttk.Label(options, text='并行任务').pack(side='left')
        workers = ttk.Combobox(options, values=(1, 2, 4, 8, 16, 24, 32, 48, 64, 96, 128),
                               textvariable=self.workers, width=5)
        self.worker_selector = workers
        workers.pack(side='left', padx=(8, 16))
        ttk.Label(options, text='FLAC压缩级别 0～12（不影响音质）').pack(side='left')
        level = ttk.Spinbox(options, from_=0, to=12, textvariable=self.compression, width=4)
        level.pack(side='left', padx=8)
        level.bind('<FocusOut>', self._clamp_compression)
        level.bind('<Return>', self._clamp_compression)
        self.controls.extend([workers, level])
        ttk.Label(options, text='输出档位').pack(side='left', padx=(12, 4))
        self.target_selector = ttk.Combobox(options, textvariable=self.target, values=(*TARGET_LABELS, *DSD_LABELS, *TV_AAC_LABELS), width=36, state='readonly')
        self.target_selector.pack(side='left')
        self.controls.append(self.target_selector)
        advanced = ttk.Frame(settings_frame)
        advanced.pack(fill='x', pady=(5, 0))
        anticlip = ttk.Checkbutton(advanced, text='自动防削波（实测峰值，必要时统一衰减）', variable=self.anticlip)
        anticlip.pack(side='left')
        self.controls.append(anticlip)
        self.level_control = level
        self.anticlip_check = anticlip
        self.anticlip_controls = [anticlip]
        for label, variable in [('提醒阈值 dB', self.notice_db), ('红色阈值 dB', self.red_db)]:
            ttk.Label(advanced, text=label).pack(side='left', padx=(12, 4))
            control = ttk.Spinbox(advanced, from_=0, to=100, increment=.1, textvariable=variable, width=5)
            control.pack(side='left')
            self.controls.append(control)
            self.anticlip_controls.append(control)
        progress_info = ttk.Frame(self)
        progress_info.grid(row=6, column=0, columnspan=4, sticky='ew', pady=(0, 8))
        ttk.Label(progress_info, textvariable=self.progress_text, style='Progress.TLabel').pack(anchor='w')
        ttk.Label(progress_info, textvariable=self.stats, wraplength=900).pack(anchor='w')
        table_frame = ttk.Frame(self)
        table_frame.grid(row=7, column=0, columnspan=4, sticky='nsew')
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.table = ttk.Treeview(table_frame, columns=('path', 'action', 'detail'), show='headings', height=7)
        for key, title, width in [('path', '文件 / 相对路径', 300), ('action', '动作 / 状态', 90), ('detail', '参数 / 日志', 480)]:
            self.table.heading(key, text=title)
            self.table.column(key, width=width, minwidth=70, stretch=key != 'action')
        self.table.grid(row=0, column=0, sticky='nsew')
        sy = ttk.Scrollbar(table_frame, orient='vertical', command=self.table.yview)
        sy.grid(row=0, column=1, sticky='ns')
        sx = ttk.Scrollbar(table_frame, orient='horizontal', command=self.table.xview)
        sx.grid(row=1, column=0, sticky='ew')
        self.table.configure(yscrollcommand=sy.set, xscrollcommand=sx.set)
        self.table.bind('<Double-1>', self._details)
        for tag, color in [('失败', '#b42318'), ('冲突', '#a16207'), ('已转换', '#18794e'), ('已复制', '#18794e'), ('跳过', '#64748b')]:
            self.table.tag_configure(tag, foreground=color)
        self.table.tag_configure('red', foreground='#c00000')
        self.table.tag_configure('notice', foreground='#a16207')
        self.progress = ttk.Progressbar(self, mode='determinate')
        self.progress.grid(row=8, column=0, columnspan=4, sticky='ew', pady=8)
        ttk.Label(self, textvariable=self.active, wraplength=900, style='Muted.TLabel').grid(row=9, column=0, columnspan=4, sticky='ew')
        ttk.Label(self, textvariable=self.status, wraplength=900).grid(row=10, column=0, columnspan=4, sticky='ew', pady=5)
        bottom = ttk.Frame(self)
        bottom.grid(row=11, column=0, columnspan=4, sticky='ew', pady=(8, 0))
        self.preview_button = ttk.Button(bottom, text='扫描 / 预览', command=self.preview)
        self.preview_button.pack(side='left')
        self.start_button = ttk.Button(bottom, text='开始转换', command=self.start, state='disabled')
        self.start_button.pack(side='left', padx=8)
        self.stop_button = ttk.Button(bottom, text='取消', command=self.stop, state='disabled')
        self.stop_button.pack(side='left')
        self.pause_button = ttk.Button(bottom, text='暂停', command=self.toggle_pause, state='disabled')
        self.pause_button.pack(side='left', padx=(8, 0))
        self.quality_button = ttk.Button(bottom, text='合成信号质量验证', command=self.quality)
        self.quality_button.pack(side='left', padx=8)
        self.failure_button = ttk.Button(bottom, text='查看失败清单', command=self._failures, state='disabled')
        self.failure_button.pack(side='left')
        ttk.Button(bottom, text='打开输出目录', command=self.open_output).pack(side='right')
        warning_frame = ttk.LabelFrame(self, text='红色衰减警告（已通过验证；按衰减降序）')
        warning_frame.grid(row=12, column=0, columnspan=4, sticky='ew', pady=(6, 0))
        self.warning_table = ttk.Treeview(warning_frame, columns=('db', 'path'), show='headings', height=3)
        self.warning_table.heading('db', text='衰减 dB')
        self.warning_table.column('db', width=100, stretch=False)
        self.warning_table.heading('path', text='歌曲 / 相对路径')
        self.warning_table.tag_configure('red', foreground='#c00000')
        self.warning_table.pack(side='left', fill='x', expand=True)
        warning_scroll = ttk.Scrollbar(warning_frame, orient='vertical', command=self.warning_table.yview)
        warning_scroll.pack(side='right', fill='y')
        self.warning_table.configure(yscrollcommand=warning_scroll.set)
        self.source.trace_add('write', self._source_changed)
        for var in (self.output, self.tool_dir):
            var.trace_add('write', lambda *args: self._invalidate())
        self.preserve_structure.trace_add('write', lambda *args: self._invalidate())
        self.target.trace_add('write', lambda *args: self._target_changed())
        self._target_changed()
        self._update_preserve_visibility()
        self.after(80, self._poll)

    def _target_rate(self):
        return TARGET_LABELS.get(self.target.get(), (44100, False))[0]

    def _cd_16bit(self):
        return TARGET_LABELS.get(self.target.get(), (44100, False))[1]

    def _aac_kbps(self):
        return TV_AAC_LABELS.get(self.target.get(), 0)

    def _aac_rate(self):
        # Every AAC tier always encodes at 48 kHz; there is no rate selector.
        return 48000

    def _dsd_multiplier(self):
        return DSD_LABELS.get(self.target.get(), 0)

    def _target_changed(self):
        self.workers = self.dsd_workers if self._dsd_multiplier() else self.pcm_workers
        self.worker_selector.configure(textvariable=self.workers)
        if (m := self._dsd_multiplier()):
            self.policy_text.set(f'FLAC / Ogg / DSF / DFF → DSD{m} · 1 bit DSF · 双声道约 {m * .6615:g} MB/分钟 · 同档 DSF 直接复制')
        elif (kbps := self._aac_kbps()):
            rate = self._aac_rate() / 1000
            self.policy_text.set(f'电视盒子 · FLAC / Ogg / DSF / DFF → AAC-LC · {kbps} kbps · {rate:g} kHz · 双声道 · M4A · nmr 编码器 · ABR 码率控制')
        elif self._cd_16bit():
            self.policy_text.set('DSD 转 16bit · 采样率≤44.1 kHz、位深≤16bit · 超出时转换 · 降位深用TPDF抖动 · SoXR precision=33')
        else:
            rate = self._target_rate() / 1000
            self.policy_text.set(f'DSD 转 24bit · FLAC 保留源位深 · ≤{rate:g} kHz逐字节复制 · 更高采样率统一转至{rate:g} kHz · SoXR precision=33')
        self._invalidate()
        self._profile_controls()

    def _profile_controls(self):
        flac_only = 'disabled' if self.busy or self._aac_kbps() or self._dsd_multiplier() else 'normal'
        for widget in (self.level_control, self.quality_button):
            widget.configure(state=flac_only)
        # Anti-clipping applies to FLAC and AAC; DSD output is 1-bit re-modulation.
        anticlip_state = 'disabled' if self.busy or self._dsd_multiplier() else 'normal'
        for widget in self.anticlip_controls:
            widget.configure(state=anticlip_state)

    def _compression_level(self):
        try:
            level = self.compression.get()
        except (tk.TclError, ValueError):
            raise ValueError('FLAC 压缩级别必须为 0～12 的整数。')
        validate_compression(level)
        return level

    def _clamp_compression(self, *_):
        try:
            level = self.compression.get()
        except (tk.TclError, ValueError):
            level = DEFAULT_COMPRESSION
        clamped = min(max(level, 0), 12)
        if clamped != level:
            self.compression.set(clamped)

    def _paths(self):
        return [Path(p.strip()) for p in self.source.get().split('|') if p.strip()]

    def _can_preserve_structure(self):
        paths = self._paths()
        if len(paths) < 2:
            return False
        try:
            return all(path.is_dir() for path in paths)
        except OSError:
            return False

    def _preserve_active(self):
        return bool(self.preserve_structure.get()) and self._can_preserve_structure()

    def _update_preserve_visibility(self):
        if self._can_preserve_structure():
            self.preserve_check.grid()
        else:
            self.preserve_check.grid_remove()

    def _source_changed(self, *_):
        self._update_preserve_visibility()
        self._invalidate()

    def _pick_sources(self):
        dialog = SourcePicker(self, self._paths())
        self.wait_window(dialog)
        if dialog.result:
            self.source.set(' | '.join(map(str, dialog.result)))
            self.status.set(f'已选择 {len(dialog.result)} 个音频源（文件或文件夹）。全选文件夹时可勾选“保留文件结构”；未勾选时合并输出，重名自动编号。请重新扫描。')

    def _choose(self, var):
        if var is self.source:
            dialog = SourcePicker(self, self._paths(), single=True)
            self.wait_window(dialog)
            if dialog.result:
                var.set(str(dialog.result[0]))
            return
        value = filedialog.askdirectory(parent=self, initialdir=var.get() or str(self.app.app_dir))
        if value:
            var.set(value)

    def _invalidate(self):
        if not self.busy:
            self.plan = None
            self.start_button.configure(state='disabled')

    def persist(self):
        try:
            level = self._compression_level()
        except ValueError:
            level = DEFAULT_COMPRESSION
            self.compression.set(level)
        self.app.settings.update(optimizer_source=str(self._paths()[0]) if self._paths() else '',
                                 optimizer_sources=list(map(str, self._paths())), optimizer_output=self.output.get().strip(),
                                 ffmpeg_dir=self.tool_dir.get().strip(), optimizer_workers=self.pcm_workers.get(),
                                 optimizer_dsd_workers=self.dsd_workers.get(),
                                 optimizer_compression=level, optimizer_anticlip=self.anticlip.get(),
                                 optimizer_encoding_profile='cd16-level12-v1',
                                 optimizer_target_rate=self._target_rate(),
                                 optimizer_cd_16bit=self._cd_16bit(),
                                 optimizer_aac_kbps=self._aac_kbps(),
                                 optimizer_aac_rate=self._aac_rate(),
                                 optimizer_dsd_multiplier=self._dsd_multiplier(),
                                 optimizer_aac_surround=False,
                                 optimizer_preserve_structure=self.preserve_structure.get(),
                                 optimizer_notice_db=self.notice_db.get(), optimizer_red_db=self.red_db.get())
        self.app._persist()

    def _validate(self):
        if not self.source.get().strip() or not self.output.get().strip():
            raise ValueError('请选择音频源（文件或文件夹）和独立的输出目录。')
        source, output = validate_sources(self._paths(), Path(self.output.get().strip()))
        return source, output

    def _set_busy(self, value):
        self.busy = value
        for w in [*self.controls, self.preview_button, self.start_button, self.quality_button]:
            w.configure(state='disabled' if value else 'normal')
        if not value and self.plan is None:
            self.start_button.configure(state='disabled')
        if not value:
            self.target_selector.configure(state='readonly')
        self._profile_controls()
        self.stop_button.configure(state='normal' if value else 'disabled')
        self.pause_button.configure(state='normal' if value and self.batch_running else 'disabled')
        if not value:
            self._stop_clock()
            self.batch_running = False
            self.pause_event.clear()
            self.pause_button.configure(text='暂停')
            self.optimizer = None

    def _render_progress(self):
        completed = sum(n for status,n in self.run_counts.items() if status != '取消')
        self.progress_text.set(f'已完成 {completed} / {self.total_files} · 已用时 {self.batch_clock.text()}')

    def _tick_clock(self):
        self.clock_after = None
        self._render_progress()
        if self.batch_clock.started is not None:
            self.clock_after = self.after(1000, self._tick_clock)

    def _stop_clock(self):
        self.batch_clock.stop()
        if self.clock_after is not None:
            self.after_cancel(self.clock_after)
            self.clock_after = None
        self._render_progress()

    def _emit(self, kind, data):
        # Telemetry is coalesced inside LatestEvents, not queued per chunk.
        self.events.put((kind, data))

    def preview(self):
        if self.busy:
            return
        try:
            source, output = self._validate()
            workers = self.workers.get()
            validate_workers(workers)
            self._compression_level()
            self.persist()
        except Exception as exc:
            messagebox.showerror('转换设置', str(exc), parent=self)
            return
        self.cancel.clear()
        self._stop_clock()
        self.batch_clock.reset()
        self.run_counts.clear()
        self.total_files = 0
        self._render_progress()
        self.plan = None
        self.table.delete(*self.table.get_children())
        self.rows.clear()
        self.summary = None
        self.pending_warnings = iter(())
        self.warning_table.delete(*self.warning_table.get_children())
        self.failure_button.configure(state='disabled')
        self.active_jobs.clear()
        self._set_busy(True)
        self.progress.configure(mode='indeterminate')
        self.progress.start(12)
        self.status.set('正在检查 FFmpeg/SoXR 并扫描，文件哈希与增量校验可能需要时间…')
        tool_dir = self.tool_dir.get().strip()
        target_rate = self._target_rate()
        cd_16bit = self._cd_16bit()
        aac_kbps = self._aac_kbps()
        aac_rate = self._aac_rate()
        dsd_multiplier = self._dsd_multiplier()
        preserve_structure = self._preserve_active()

        def worker():
            try:
                tools = Toolchain.discover(tool_dir, self.cancel)
                plan = scan(source, output, tools, self.cancel, self._emit, None, target_rate, cd_16bit,
                            workers=workers, aac_kbps=aac_kbps, dsd_multiplier=dsd_multiplier, aac_rate=aac_rate,
                            preserve_structure=preserve_structure)
                try:
                    save_settings(self.app.app_dir / 'reports' / '音频转换预览.json', asdict(plan))
                except OSError:
                    pass
                self.events.put(('plan', (plan, tools)))
            except Exception as exc:
                self.events.put(('error', str(exc)))
        threading.Thread(target=worker, daemon=True).start()

    def start(self):
        if self.busy or self.plan is None:
            return
        try:
            source, output = self._validate()
            if (tuple(map(str, source)), str(output)) != (self.plan.sources, self.plan.output):
                raise ValueError('路径已变化，请重新预览。')
            selected_profile = (self._target_rate(), self._cd_16bit(), self._aac_kbps(), self._aac_rate(), False,
                                self._dsd_multiplier(), self._preserve_active())
            if selected_profile != (self.plan.target_rate, self.plan.cd_16bit, self.plan.aac_kbps, self.plan.aac_rate,
                                    self.plan.aac_surround, self.plan.dsd_multiplier, self.plan.preserve_structure):
                raise ValueError('输出档位已变化，请重新预览。')
            workers, level = self.workers.get(), self._compression_level()
            optimizer = Optimizer(self.tools, self.cancel, self._emit, workers, level,
                                  self.anticlip.get(), self.notice_db.get(), self.red_db.get(), pause=self.pause_event)
        except Exception as exc:
            messagebox.showerror('优化设置', str(exc), parent=self)
            return
        self.optimizer = optimizer
        self.cancel.clear()
        self.pause_event.clear()
        self.batch_running = True
        self.persist()
        self.run_counts.clear()
        self.total_files = len(self.plan.jobs)
        self._stop_clock()
        self.batch_clock.start()
        self._tick_clock()
        self._set_busy(True)
        self.progress.configure(mode='determinate', maximum=max(1, len(self.plan.jobs)), value=0)
        self.status.set(f'输出：{self.plan.output} · {self.plan.profile()} · {workers} 个并行任务')
        plan = self.plan

        def worker():
            try:
                summary = optimizer.run(plan)
                report = self.app.app_dir / 'reports' / f'音频转换-{datetime.now():%Y%m%d-%H%M%S-%f}.json'
                try:
                    save_settings(report, summary)
                    summary['report'] = str(report)
                except OSError as exc:
                    summary['report_warning'] = str(exc)
                self.events.put(('done', summary))
            except Exception as exc:
                self.events.put(('error', str(exc)))
        threading.Thread(target=worker, daemon=True).start()

    def quality(self):
        if self.busy or self._aac_kbps() or self._dsd_multiplier():
            return
        tool_dir = self.tool_dir.get().strip()
        target_rate = self._target_rate()
        cd_16bit = self._cd_16bit()
        self.cancel.clear()
        self._set_busy(True)
        self.status.set('正在用合成信号验证实际双遍SoXR 33链路的通带、混叠、位深和时长…')

        def worker():
            try:
                from optimizer_validation import quality_check
                tools = Toolchain.discover(tool_dir, self.cancel)
                report = self.app.app_dir / 'reports' / f'SoXR质量-{datetime.now():%Y%m%d-%H%M%S-%f}.json'
                result = quality_check(tools, self.cancel, target_rate, cd_16bit)
                save_settings(report, result)
                self.events.put(('quality_done', (result, report)))
            except Exception as exc:
                self.events.put(('error', str(exc)))
        threading.Thread(target=worker, daemon=True).start()

    def stop(self):
        self.cancel.set()
        self.pause_event.clear()
        self.worker_selector.configure(state='disabled')
        self.pause_button.configure(state='disabled')
        self.stop_button.configure(state='disabled')
        self.status.set('正在取消、结束在途FFmpeg并清理临时文件；已完成成品保留。')

    def toggle_pause(self):
        if not self.busy or not self.batch_running or self.cancel.is_set():
            return
        if self.pause_event.is_set():
            try:
                workers = self.workers.get()
                validate_workers(workers)
            except Exception as exc:
                messagebox.showerror('并行任务数', str(exc), parent=self)
                return
            if self.optimizer is not None:
                self.optimizer.set_workers(workers)
                self.persist()
            self.pause_event.clear()
            self.worker_selector.configure(state='disabled')
            self.pause_button.configure(text='暂停')
            self.status.set(f'继续处理剩余清单（{workers} 个并行任务）；已完成成品保留。')
        else:
            self.pause_event.set()
            self.pause_button.configure(text='继续')
            self.status.set('正在暂停：不领取新文件，等待在途任务完成校验并安全发布。仍可取消。')

    def open_output(self):
        if self.output.get().strip() and Path(self.output.get().strip()).is_dir():
            os.startfile(self.output.get().strip())

    def _details(self, event=None):
        ids = self.table.selection()
        if ids:
            detail = '\n'.join(self.table.item(ids[0], 'values'))
            if self.plan and self.plan.merged:
                job = next((j for j in self.plan.jobs if self.rows.get(j.relative) == ids[0]), None)
                if job:
                    detail += f'\n来源：{job.relative}\n目标：{job.destination}'
            elif self.summary and self.summary.get('merged'):
                source = next((path for path, item in self.rows.items() if item == ids[0]), '')
                dest = self.summary['destinations'].get(source, '')
                detail += f'\n来源：{source}\n目标：{dest}'
            messagebox.showinfo('完整结果', detail, parent=self)

    def _failures(self):
        failures = (self.summary or {}).get('failed_files', [])
        if not failures:
            return
        window = tk.Toplevel(self)
        window.title(f'失败清单（{len(failures)}项）')
        window.geometry('800x450')
        text = tk.Text(window, wrap='word', padx=12, pady=12)
        scroll = ttk.Scrollbar(window, command=text.yview)
        scroll.pack(side='right', fill='y')
        text.configure(yscrollcommand=scroll.set)
        text.pack(fill='both', expand=True)
        text.insert('end', '其他文件已继续处理。解决占用或权限问题后重新扫描；已验证的成功文件会跳过。\n\n')
        for item in failures:
            text.insert('end', item['relative'] + '\n' + item['detail'] + '\n\n')
        text.configure(state='disabled')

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
                    label = Path(data.relative).name if Path(data.relative).is_absolute() else data.relative
                    row = self.table.insert('', 'end', values=(label, data.action, data.detail), tags=(data.action,))
                    self.rows[data.relative] = row
                elif kind == 'plan':
                    self.plan, self.tools = data
                    self.total_files = len(self.plan.jobs)
                    self._render_progress()
                    self.progress.stop()
                    self.progress.configure(mode='determinate', value=0)
                    summary = self.plan.summary()
                    flacs = sum(j.kind == 'flac' for j in self.plan.jobs)
                    oggs = sum(j.kind == 'ogg' for j in self.plan.jobs)
                    dsds = sum(j.kind in ('dsf','dff') for j in self.plan.jobs)
                    self.stats.set(f'DSD {dsds} · FLAC {flacs} · Ogg {oggs} · 待复制 {summary.get("复制", 0)} · 待转换 {summary.get("转换", 0)} · 跳过 {summary.get("跳过", 0)} · 冲突 {summary.get("冲突", 0)} · 失败 {summary.get("失败", 0)}')
                    categories = '；'.join(f'{k}：{v["count"]}首 / {v["bytes"]/1e9:.2f} GB' for k, v in self.plan.categories.items())
                    self.status.set(f'{self.plan.profile()} · {len(self.plan.sources)} 个音频源' + (' · 保留文件结构' if self.plan.preserve_structure else '') + f' · 计划输出到：{self.plan.output}\n{categories}\n{self.tools.version}。确认上表动作后点击“开始转换”；已有文件不会覆盖。')
                    self.active.set('')
                    self._set_busy(False)
                elif kind == 'started':
                    self.active_jobs[data] = 0
                    row = self.rows.get(data)
                    if row:
                        self.table.set(row, 'action', '处理中')
                elif kind == 'progress':
                    name, fraction = data
                    if name in self.active_jobs:
                        self.active_jobs[name] = fraction
                elif kind == 'paused':
                    if data and self.pause_event.is_set():
                        self.status.set('已暂停：在途任务均已安全完成，剩余清单等待继续；恢复前可重新选择并行任务数，然后点“继续”。仍可取消。')
                        if self.busy and self.batch_running and not self.cancel.is_set():
                            self.worker_selector.configure(state='normal')
                    elif not data and not self.pause_event.is_set():
                        self.status.set('已继续处理剩余文件。')
                        self.worker_selector.configure(state='disabled')
                elif kind == 'result':
                    self.run_counts[data.status] += 1
                    self.active_jobs.pop(data.relative, None)
                    self.events.discard_progress(data.relative)
                    row = self.rows.get(data.relative)
                    if row:
                        self.table.item(row, values=(Path(data.relative).name if self.plan.merged else data.relative, data.status, f'{data.detail} · {data.seconds:.1f}s'), tags=(data.warning_level or data.status,))
                    counts_changed = True
                elif kind == 'done':
                    self.summary = data
                    self.failure_button.configure(state='normal' if data['failed_files'] else 'disabled')
                    c = data['counts']
                    self.run_counts = Counter(c)
                    self.progress['value'] = sum(c.values()) - c.get('取消', 0)
                    self.stats.set(f'总文件 {sum(c.values())}（FLAC {data["scanned_flac"]} · DSD {data.get("scanned_dsd",0)}） · 复制 {c.get("已复制",0)} · 转换 {c.get("已转换",0)+c.get("成功但有警告",0)} · 成功但有警告 {c.get("成功但有警告",0)} · 跳过 {c.get("跳过",0)} · 冲突 {c.get("冲突",0)} · 失败 {c.get("失败",0)} · 取消 {c.get("取消",0)}')
                    self.status.set(f'{"已取消" if data["cancelled"] else "完成"} · 本次成功音频：源 {data["successful_source_bytes"]/1e9:.3f} GB → 输出 {data["successful_output_bytes"]/1e9:.3f} GB；实际节省 {data["saved_bytes"]/1e9:.3f} GB（{data["saved_percent"]:.1f}%）。\n输出目录现有总大小 {data["actual_output_library_bytes"]/1e9:.3f} GB · 报告：{data.get("report", data.get("report_warning", ""))}')
                    self.batch_clock.stop()
                    self.status.set(self.status.get() + f'\n已用时 {self.batch_clock.text()} · {data["profile"]}')
                    if not data['aac_kbps'] and not data.get('dsd_multiplier'):
                        self.status.set(self.status.get() + f' · SoXR {data["soxr_precision"]} · FLAC {data["compression"]} · 防削波 {data["anticlip_files"]} 首 · 最大衰减 {data["max_attenuation_db"]:.4f} dB · 红色警告 {len(data["red_warnings"])} 首')
                    if data.get('index_warning'):
                        self.status.set(self.status.get() + '\n' + data['index_warning'])
                    self.warning_table.delete(*self.warning_table.get_children())
                    self.pending_warnings = iter(data['red_warnings'])
                    counts_changed = False
                    self.plan = None  # A second execution must rescan and revalidate.
                    self.active_jobs.clear()
                    self.active.set('')
                    self._set_busy(False)
                elif kind == 'quality_done':
                    result, report = data
                    self.status.set(f'合成信号质量验证：{"通过" if result["passed"] else "未通过"}。报告：{report}')
                    self._set_busy(False)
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
            self.status.set('界面刷新异常已记录到reports/gui-errors.log；后台任务继续，可暂停或取消。')
        finally:
            # A single malformed row must not permanently stop GUI polling.
            try:
                if counts_changed and self.plan is not None:
                    self.progress['value'] = sum(self.run_counts.values()) - self.run_counts['取消']
                    self._render_progress()
                    self.stats.set(' · '.join(f'{k} {v}' for k,v in self.run_counts.items()))
                if self.active_jobs:
                    visible = islice(self.active_jobs.items(), 4)
                    self.active.set(f'在途任务 {len(self.active_jobs)}：' + '；'.join(f'{name} {fraction:.0%}' for name,fraction in visible))
                elif self.busy and self.batch_running:
                    self.active.set('')
                while time.monotonic() < deadline:
                    warning = next(self.pending_warnings, None)
                    if warning is None:
                        break
                    self.warning_table.insert('', 'end', values=(f'{warning["audio"]["attenuation_db"]:.4f}', warning['relative']), tags=('red',))
            except Exception:
                log_ui_error(self.app.app_dir)
            try:
                if self.winfo_exists():
                    self.after(16 if not self.events.empty() else 80, self._poll)
            except tk.TclError:
                pass
