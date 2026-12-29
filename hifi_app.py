"""Benber HiFi Tools — Windows audio converter."""
import sys
import tempfile
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk

from optimizer_gui import OptimizerPage
from join_gui import JoinPage
from preferences import load_settings, save_settings
from ui_support import log_ui_error

VERSION = Path(__file__).with_name('VERSION').read_text(encoding='utf8').strip()
APP_DIR = Path(sys.executable if getattr(sys, 'frozen', False) else __file__).resolve().parent


class Application(tk.Tk):
    def __init__(self):
        super().__init__()
        self.app_dir = APP_DIR
        self.settings = load_settings(self.app_dir / 'settings.json')
        self.title(f'Benber HiFi Tools · {VERSION}')
        width = min(1180, self.winfo_screenwidth() - 40)
        height = min(900, self.winfo_screenheight() - 90)
        self.geometry(f'{width}x{height}')
        self.minsize(min(980,width), min(720,height))
        style = ttk.Style(self)
        style.theme_use('vista' if 'vista' in style.theme_names() else 'clam')
        for name in ('TFrame', 'TLabel', 'TCheckbutton'):
            style.configure(name, background='#f4f6f9', font=('Microsoft YaHei UI', 10))
        style.configure('Title.TLabel', font=('Segoe UI', 21, 'bold'), foreground='#132d48')
        style.configure('Progress.TLabel', font=('Microsoft YaHei UI', 11, 'bold'), foreground='#175871')
        style.configure('Muted.TLabel', foreground='#53687b')
        style.configure('TButton', font=('Microsoft YaHei UI', 10), padding=(10, 5))
        style.configure('Treeview', font=('Microsoft YaHei UI', 10), rowheight=29)
        style.configure('Treeview.Heading', font=('Microsoft YaHei UI', 10, 'bold'))
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill='both', expand=True)
        self.optimizer = OptimizerPage(self.notebook, self)
        self.joiner = JoinPage(self.notebook, self)
        self.notebook.add(self.optimizer, text='优化转换')
        self.notebook.add(self.joiner, text='无损拼接')
        self.protocol('WM_DELETE_WINDOW', self.close)

    @property
    def busy(self):
        return self.optimizer.busy or self.joiner.busy

    def _persist(self):
        save_settings(self.app_dir / 'settings.json', self.settings)

    def report_callback_exception(self, exc_type, value, tb):
        log_ui_error(self.app_dir, (exc_type, value, tb))
        page = self.joiner if self.notebook.index('current') == 1 else self.optimizer
        page.status.set('界面错误已记录到 reports/gui-errors.log。')

    def destroy(self):
        # Tk timers may outlive a withdrawn window in a multi-window test run.
        for timer in self.tk.splitlist(self.tk.call('after', 'info')):
            self.tk.call('after', 'cancel', timer)  # Owning widget frees its command.
        self.update_idletasks()  # Drain pending ttk theme events before teardown.
        super().destroy()

    def close(self):
        if self.busy:
            if not messagebox.askyesno('任务进行中', '停止当前任务并退出？已完成的文件会保留。', parent=self):
                return
            for page in (self.optimizer, self.joiner):
                if page.busy:
                    page.stop()
            self.withdraw()
            self.wait_for_stop()
        else:
            self.destroy()

    def wait_for_stop(self):
        if self.busy:
            self.after(100, self.wait_for_stop)
        else:
            self.destroy()


def main():
    global APP_DIR
    if '--optimizer-tests' in sys.argv:
        sys.modules.setdefault('hifi_app', sys.modules[__name__])
        from test_optimizer import run
        report = Path(sys.argv[sys.argv.index('--optimizer-tests')+1]).resolve()
        with tempfile.TemporaryDirectory() as sandbox:
            APP_DIR = Path(sandbox)
            return run(report)
    if '--optimizer-quality' in sys.argv or '--optimizer-benchmark' in sys.argv:
        from optimizer_validation import cli
        return cli(sys.argv, APP_DIR)
    Application().mainloop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
