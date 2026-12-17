#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动只读 Web 服务（FastAPI + SSE，单 worker）。

用法::

    python scripts/run_web.py

* 默认监听 ``127.0.0.1:8765``，只绑本机回环；
* 端口用环境变量 ``WEB_PORT`` 覆盖；
* 状态库路径沿用 ``TRADER_STATE_DB`` / ``readside.db.default_db_path()``；
* 端口被占用时直接以非 0 退出，**不会**自动换端口；
* 固定单 worker，避免 SSE 连接与只读连接跨进程复制。
"""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def resolve_port() -> int:
    raw = os.environ.get("WEB_PORT", str(DEFAULT_PORT)).strip()
    try:
        port = int(raw)
    except ValueError:
        print("[run_web] WEB_PORT 不是整数: %r" % raw, file=sys.stderr)
        raise SystemExit(2)
    if not 1 <= port <= 65535:
        print("[run_web] WEB_PORT 超出范围: %d" % port, file=sys.stderr)
        raise SystemExit(2)
    return port


def port_available(port: int) -> bool:
    """预检端口；占用时返回 False，由调用方直接失败退出。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((HOST, port))
        except OSError as exc:
            print(
                "[run_web] 端口 %s:%d 已被占用（%s）。"
                "请先停止占用进程，或用 WEB_PORT 指定其它端口。" % (HOST, port, exc),
                file=sys.stderr,
            )
            return False
    return True


def main() -> int:
    port = resolve_port()
    if not port_available(port):
        return 1

    try:
        import uvicorn
    except ModuleNotFoundError:
        print(
            "[run_web] 缺少依赖 uvicorn。请先安装：pip install fastapi uvicorn",
            file=sys.stderr,
        )
        return 2
    try:
        from readside.webapp import create_app
    except ModuleNotFoundError as exc:
        print(
            "[run_web] 缺少依赖 %s。请先安装：pip install fastapi uvicorn" % exc.name,
            file=sys.stderr,
        )
        return 2

    app = create_app()
    print("[run_web] 只读服务启动: http://%s:%d" % (HOST, port))
    print("[run_web] 状态库: %s" % app.state.hub.db_path)
    print("[run_web] 单 worker · WEB_PORT 可配 · 端口占用直接失败")
    uvicorn.run(app, host=HOST, port=port, workers=1, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
