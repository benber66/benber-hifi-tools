"""Keep GUI callbacks short; never call Tk from background work."""
import queue
import threading
import time
import traceback
from pathlib import Path

POLL_BUDGET = .008


class BatchClock:
    """Monotonic batch wall time, including pauses, frozen after completion."""
    def __init__(self, now=None):
        self.now = now or time.monotonic
        self.started = None
        self.elapsed = 0.

    def reset(self):
        self.started = None
        self.elapsed = 0.

    def start(self):
        self.elapsed = 0.
        self.started = self.now()

    def stop(self):
        if self.started is not None:
            self.elapsed = max(0., self.now() - self.started)
            self.started = None
        return self.elapsed

    def text(self):
        seconds = int(max(0., self.now() - self.started)) if self.started is not None else int(self.elapsed)
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        return f'{hours:02d}:{minutes:02d}:{seconds:02d}'


class LatestEvents(queue.Queue):
    """Reliable lifecycle events; bounded last-value storage for telemetry.

    Latest values are emitted only after queued reliable events are drained,
    preventing a finished job from reappearing as active due to stale progress.
    """
    def __init__(self):
        super().__init__()
        self.latest = {}
        self.latest_lock = threading.Lock()

    def put(self, item, block=True, timeout=None):
        kind, data = item
        if kind == 'result':
            with self.latest_lock:
                if hasattr(data, 'relative'):
                    self.latest.pop(('progress', data.relative), None)
        if kind in ('done', 'plan', 'error', 'quality_done'):
            self.clear_telemetry()
        if kind in ('progress', 'scanning'):
            key = (kind, data[0] if kind != 'scanning' else '')
            with self.latest_lock:
                self.latest[key] = item
            return
        super().put(item, block, timeout)

    def get_nowait(self):
        try:
            return super().get_nowait()
        except queue.Empty:
            with self.latest_lock:
                if not self.latest:
                    raise
                return self.latest.pop(next(iter(self.latest)))

    def empty(self):
        with self.latest_lock:
            return super().empty() and not self.latest

    def discard_progress(self, name):
        with self.latest_lock:
            self.latest.pop(('progress', name), None)

    def clear_telemetry(self):
        with self.latest_lock:
            self.latest.clear()


def log_ui_error(app_dir, exc_info=None):
    detail = ''.join(traceback.format_exception(*exc_info)) if exc_info else traceback.format_exc()
    message = time.strftime('%Y-%m-%d %H:%M:%S') + '\n' + detail + '\n'
    def write():
        try:
            target = Path(app_dir) / 'reports' / 'gui-errors.log'
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open('a', encoding='utf-8') as stream:
                stream.write(message)
        except OSError:
            pass
    threading.Thread(target=write, daemon=True).start()
