#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
QQ聊天记录导出台 · 独立原生桌面入口（兼顾源码直接运行与 PyInstaller 便携版打包）

用法：
    python run_app.py              # 启动内置本地服务并打开原生 Edge WebView2 桌面窗口
    python run_app.py --browser    # 改为用系统默认浏览器打开（不依赖 pywebview）
    python run_app.py --port 18928 # 指定本地回环端口（默认自动避让占用端口）
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)).resolve()
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from server import APP_ID, APP_VERSION, STATE, create_server

# WHATWG Fetch 规范禁用端口集合（随机分配时自动跳过，防止前端 fetch 拒连）
FORBIDDEN_FETCH_PORTS = {
    1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061,
    6000, 6566, 6665, 6666, 6667, 6668, 6669, 6697, 10080,
}


def pick_available_port(preferred: int = 18928) -> int:
    if preferred and preferred not in FORBIDDEN_FETCH_PORTS:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", preferred))
                return preferred
            except OSError:
                pass
    for _ in range(30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
            if port not in FORBIDDEN_FETCH_PORTS:
                return port
    return 18928


def wait_for_health(url: str, timeout_sec: float = 10.0) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.1)
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description=f"QQ聊天记录导出台 v{APP_VERSION}")
    parser.add_argument("--port", type=int, default=int(os.environ.get("QQ_EXPORTER_PORT") or 18928))
    parser.add_argument("--browser", action="store_true", help="使用默认浏览器打开而非原生窗口")
    parser.add_argument("--demo-dir", default="", help="启用隔离演示沙箱目录")
    args = parser.parse_args()

    if args.demo_dir:
        STATE.enable_demo_mode(Path(args.demo_dir))

    port = pick_available_port(args.port)
    server = create_server("127.0.0.1", port)
    server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.25}, daemon=True)
    server_thread.start()

    base_url = f"http://127.0.0.1:{port}/"
    wait_for_health(f"http://127.0.0.1:{port}/api/health", timeout_sec=10.0)

    use_webview = not args.browser
    if use_webview:
        try:
            import webview

            window = webview.create_window(
                title="QQ聊天记录导出台",
                url=base_url,
                width=1360,
                height=880,
                min_size=(880, 600),
                background_color="#F1EDE4",
            )
            webview.start(gui="edgechromium" if sys.platform == "win32" else None)
            server.shutdown()
            server.server_close()
            return
        except Exception:
            # 若缺少 pywebview 或 WebView2 环境，优雅降级到系统默认浏览器
            pass

    print(f"[{APP_ID} v{APP_VERSION}] 已启动：{base_url}（按 Ctrl+C 退出）", flush=True)
    webbrowser.open(base_url)
    try:
        while server_thread.is_alive():
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
