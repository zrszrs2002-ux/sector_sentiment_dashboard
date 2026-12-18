"""Local launcher: single instance per checkout, loopback only, no implicit collection."""

import argparse
import os
from http.client import HTTPConnection, HTTPException
from importlib.util import find_spec
from pathlib import Path
import socket
import subprocess
import sys
import time
import webbrowser

from filelock import FileLock, Timeout


ROOT = Path(__file__).resolve().parent
RUN = ROOT / ".dashboard-run"
HOST = "127.0.0.1"


def available_port(preferred: int = 8501) -> int:
    with socket.socket() as sock:
        try:
            sock.bind((HOST, preferred))
        except OSError:
            # Another program owns that port. Never open or stop that program.
            sock.bind((HOST, 0))
        return sock.getsockname()[1]


def healthy(port: int) -> bool:
    connection = HTTPConnection(HOST, port, timeout=1)
    try:
        connection.request("GET", "/_stcore/health")
        response = connection.getresponse()
        return response.status == 200 and response.read(8).strip() == b"ok"
    except (HTTPException, OSError):
        return False
    finally:
        connection.close()


def show(port: int, open_browser: bool) -> None:
    url = f"http://{HOST}:{port}/"
    print(f"看板已就绪：{url}", flush=True)
    if open_browser and not webbrowser.open(url):
        print("无法自动打开浏览器，请使用上面的地址。", flush=True)


def launch(*, open_browser: bool = True, stop: bool = False) -> None:
    RUN.mkdir(exist_ok=True)
    port_file = RUN / "port"
    stop_file = RUN / "stop"
    lock = FileLock(RUN / "launcher.lock")
    try:
        lock.acquire(timeout=0)
    except Timeout:
        if stop:
            stop_file.touch()
            with lock.acquire(timeout=15):
                print("看板已停止。")
            return
        # A second click can arrive before the first Streamlit process is ready.
        for _ in range(100):
            if port_file.exists():
                port = int(port_file.read_text(encoding="ascii"))
                if healthy(port):
                    show(port, open_browser)
                    return
            time.sleep(0.2)
        raise RuntimeError("已启动的看板暂时没有响应，请先停止再启动。")

    process = None
    try:
        port_file.unlink(missing_ok=True)
        stop_file.unlink(missing_ok=True)
        if stop:
            print("当前没有通过此启动器运行的看板。")
            return
        if find_spec("streamlit") is None:
            raise RuntimeError("未安装 Streamlit。请先按 README 配置 Python 环境。")
        port = available_port()
        print("正在启动财经舆情监测看板…", flush=True)
        process = subprocess.Popen([
            sys.executable, "-m", "streamlit", "run", "app.py",
            f"--server.address={HOST}", f"--server.port={port}",
            "--server.headless=true", "--browser.gatherUsageStats=false",
        ], cwd=ROOT, env={**os.environ, "DASHBOARD_LOCAL": "1"})
        deadline = time.monotonic() + 45
        while not healthy(port):
            if process.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("看板启动失败。请检查上方日志和项目依赖。")
            if stop_file.exists():
                return
            time.sleep(0.2)
        temp = RUN / "port.tmp"
        temp.write_text(str(port), encoding="ascii")
        temp.replace(port_file)
        show(port, open_browser)
        print("请保留此窗口。按 Ctrl+C 或双击“停止看板”退出。", flush=True)
        while process.poll() is None and not stop_file.exists():
            time.sleep(0.5)
        if process.returncode:
            raise RuntimeError(f"看板已退出，退出码 {process.returncode}。")
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        port_file.unlink(missing_ok=True)
        stop_file.unlink(missing_ok=True)
        lock.release()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true", help="Print the URL without opening a tab.")
    parser.add_argument("--stop", action="store_true", help="Stop only this project's launcher.")
    args = parser.parse_args()
    try:
        launch(open_browser=not args.no_browser, stop=args.stop)
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f"启动器：{exc}")
