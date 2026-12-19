"""Optional desktop-only collector. No OS jobs or implicit network calls on import."""
from __future__ import annotations

from datetime import datetime
from threading import Event, Lock, Thread, enumerate as active_threads

from filelock import Timeout

from src.release_watch import idle_delay

def fast_scan(**options):
    # A live Streamlit server can replace project modules. Do not pin an old
    # provider list or scheduler in a worker that survives page reruns.
    from src.news_collector import fast_scan as scan
    return scan(**options)


class LiveWatch:
    def __init__(self):
        self.lock = Lock()
        self.cancel = Event()
        self.worker = None
        self.message = ""

    def running(self):
        return self.worker is not None and self.worker.is_alive()

    def start(self):
        with self.lock:
            if not self.running():
                self.cancel.clear()
                self.message = "检查到期订阅…"
                self.worker = Thread(target=self._run, name="finance-watch", daemon=True)
                # Streamlit invalidates imported modules during a hot reload.
                # The existing process still owns this thread and must retain
                # its stop control instead of creating a second watcher.
                self.worker.finance_controller = self
                self.worker.start()

    def stop(self):
        self.cancel.set()

    def _run(self):
        while not self.cancel.is_set():
            try:
                scan = fast_scan(scheduled=True)
                if scan["feeds"]:
                    self.message = (f"{datetime.now():%H:%M:%S} · 可用 {scan['ok']}/{scan['feeds']} 路 · "
                                    f"新增 {scan['new_observations']} 条")
                    if scan.get("alerts"):
                        self.message += f" · 预警变化 {len(scan['alerts'])} 条"
                    elif scan.get("alerts") is None:
                        self.message += " · 预警核对未完成"
                elif self.message == "检查到期订阅…":
                    self.message = "等待下次到期"
            except Timeout:
                self.message = "其他采集正在执行"
            except Exception as exc:
                self.message = f"本轮未完成：{type(exc).__name__}"
            self.cancel.wait(idle_delay())


_idle = LiveWatch()


def desktop_watch():
    for worker in active_threads():
        if worker.name == "finance-watch" and hasattr(worker, "finance_controller"):
            return worker.finance_controller
    return _idle
