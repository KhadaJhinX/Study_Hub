"""KJ云学习 —— 启动入口。

本地跑（默认只监听本机，安全）：

    python run.py                 # http://127.0.0.1:8765
    python run.py --open          # 启动后自动打开浏览器
    pythonw run.py --open         # 静默后台运行（无窗口；双击 start.bat 即此模式）

容器里跑（监听所有网卡，端口走环境变量）：

    STUDY_HUB_HOST=0.0.0.0 STUDY_HUB_PORT=8001 python run.py
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import urllib.request
import webbrowser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.store import Store
from app.webapp import VERSION, Handler, StudyHubServer, log


def already_running(host: str, port: int) -> bool:
    """端口上是否已经跑着本程序，避免重复启动。"""
    probe = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    try:
        with urllib.request.urlopen(
            f"http://{probe}:{port}/api/health", timeout=1.5
        ) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return bool(payload.get("ok"))
    except Exception:  # noqa: BLE001 - 探测失败一律按“没在跑”处理
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description="KJ云学习")
    parser.add_argument(
        "--host",
        default=os.environ.get("STUDY_HUB_HOST", "127.0.0.1"),
        help="监听地址；本地默认 127.0.0.1，容器里用 0.0.0.0",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("STUDY_HUB_PORT", "8765")),
    )
    parser.add_argument("--db", default=None, help="sqlite 数据库路径")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = parser.parse_args()

    shown = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    page = f"http://{shown}:{args.port}/"

    # 重复双击 start.bat 不该报错，直接把已经开着的页面叫出来
    if already_running(args.host, args.port):
        log(f"检测到已有实例在 {page} 运行，跳过启动")
        if args.open:
            webbrowser.open(page)
        return

    root = os.path.dirname(os.path.abspath(__file__))
    store = Store(args.db)
    server = StudyHubServer(
        (args.host, args.port), Handler, store, os.path.join(root, "web")
    )

    log(f"KJ云学习 v{VERSION} 启动成功 → {page}")
    log(f"数据库文件：{store.path}")
    count = store.user_count()
    log(
        f"账号：{'已创建 ' + str(count) + ' 个' if count else '尚未初始化（首次打开会引导创建管理员）'}"
    )

    if args.open:
        threading.Timer(0.8, webbrowser.open, args=(page,)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("收到中断信号，正在退出…")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
