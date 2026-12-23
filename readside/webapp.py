# -*- coding: utf-8 -*-
"""只读 Web 服务：FastAPI REST + SSE（单 worker，默认 127.0.0.1:8770）。

设计要点与 docs/product/v0.1/requirements.md §3.3 对齐：

* 每次请求 / 每轮推送都用 :func:`readside.db.read_only` 打开 ``mode=ro`` 连接，
  PRAGMA ``query_only`` 已由 db 层锁死，本模块不写任何表；
* 后台只有一个循环，每 3 秒读一次库算版本号，版本变了才构建快照并广播，
  多个 SSE 客户端共享同一次读；
* 每个客户端一个**有界**队列（默认 64），队列满了丢最旧的，避免慢客户端拖垮服务；
* 每 15 秒发 ``: keep-alive`` 注释心跳 + ``heartbeat`` 事件；
* 连接建立先发 ``retry: 3000``，带 ``Last-Event-ID`` 时用内存环形缓冲回放，
  缓冲不够（服务重启 / 断线太久）则回落到全量快照；
* 只挂载 ``web/static``（存在时），绝不把仓库根目录暴露成静态目录。

市场温度（冰点/沸点）另有一条后台采集任务：读通达信本地日线、只写 ``config/``
下的文件，既不碰状态库也不影响上面的 SSE 循环，见 :mod:`readside.breadth`。

静态资源目录由另一条线维护，本模块只判断是否存在，不创建、不修改。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque
from pathlib import Path
from typing import Deque, Optional

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .db import ROOT_DIR, default_db_path
from . import breadth
from .picks_refresh import refresh_picks
from .webdata import (
    build_events_payload,
    build_equity_payload,
    build_funnel_payload,
    build_overview,
    build_pick_stats_payload,
    build_picks_payload,
    build_positions_payload,
    build_readyz,
    build_snapshot,
    build_status_payload,
    now_text,
    query_view,
    unavailable_equity,
    unavailable_events,
    unavailable_funnel,
    unavailable_overview,
    unavailable_pick_stats,
    unavailable_picks,
    unavailable_positions,
    unavailable_status,
)

LOGGER = logging.getLogger("readside.webapp")

SNAPSHOT_INTERVAL_SECONDS = 3.0
HEARTBEAT_INTERVAL_SECONDS = 15.0
SSE_RETRY_MS = 3000
RING_SIZE = 256
QUEUE_SIZE = 64
SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _format_sse(message: dict) -> str:
    data = json.dumps(message["data"], ensure_ascii=False)
    return "id: %d\nevent: %s\ndata: %s\n\n" % (message["id"], message["event"], data)


def _parse_last_event_id(raw) -> Optional[int]:
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


class StreamHub:
    """单 worker 内的 SSE 广播中心：一份快照、环形缓冲、有界客户端队列。"""

    def __init__(self, db_path, ring_size: int = RING_SIZE, queue_size: int = QUEUE_SIZE):
        self.db_path = str(db_path)
        self.queue_size = queue_size
        self._ring: Deque[dict] = deque(maxlen=ring_size)
        self._cache: dict = {}
        self._clients: set = set()
        self._seq = 0
        self._last_version = None
        self._last_data_ts: Optional[str] = None
        self._last_degraded = ""
        self._lock = asyncio.Lock()

    # ---- 客户端管理 ----

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=self.queue_size)
        self._clients.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._clients.discard(queue)

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def heartbeat_payload(self) -> dict:
        return {
            "ts": now_text(),
            "data_ts": self._last_data_ts,
            "degraded": self._last_degraded,
        }

    # ---- 快照与广播 ----

    def _publish(self, event: str, payload: dict) -> dict:
        self._seq += 1
        message = {"id": self._seq, "event": event, "data": payload}
        self._ring.append(message)
        self._cache[event] = message
        return message

    def _push(self, messages: list) -> None:
        """有界队列：满了丢最旧的，慢客户端不会阻塞广播。"""
        for queue in list(self._clients):
            for message in messages:
                while True:
                    try:
                        queue.put_nowait(message)
                        break
                    except asyncio.QueueFull:
                        try:
                            queue.get_nowait()
                        except asyncio.QueueEmpty:
                            pass

    async def refresh(self, broadcast: bool = True) -> list:
        """读一次库；版本未变直接返回空列表，变了才构建并广播。"""
        async with self._lock:
            snapshot = await asyncio.to_thread(build_snapshot, self.db_path)
            if snapshot["version"] == self._last_version:
                return []
            self._last_version = snapshot["version"]
            overview = self._publish("overview", snapshot["overview"])
            positions = self._publish("positions", snapshot["positions"])
            self._last_data_ts = snapshot["overview"].get("data_ts")
            self._last_degraded = snapshot["overview"].get("degraded") or ""
            messages = [overview, positions]
            if broadcast:
                self._push(messages)
            return messages

    async def ensure_snapshot(self) -> list:
        if "overview" in self._cache and "positions" in self._cache:
            return [self._cache["overview"], self._cache["positions"]]
        messages = await self.refresh(broadcast=True)
        if messages:
            return messages
        return [self._cache[event] for event in ("overview", "positions") if event in self._cache]

    def replay(self, last_id: int) -> Optional[list]:
        """按 Last-Event-ID 回放；None 表示缓冲不够，需要全量快照。"""
        if not self._ring:
            return None
        oldest = self._ring[0]["id"]
        newest = self._ring[-1]["id"]
        if last_id < oldest - 1 or last_id > newest:
            return None
        return [message for message in self._ring if message["id"] > last_id]

    async def run(self) -> None:
        """后台唯一读库循环：3 秒一轮，立即执行第一轮。"""
        while True:
            try:
                await self.refresh(broadcast=True)
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - 依赖运行环境
                LOGGER.exception("SSE 快照循环异常，下一轮重试")
            await asyncio.sleep(SNAPSHOT_INTERVAL_SECONDS)


def _is_loopback(host: str) -> bool:
    """只允许本机触发导入；不信任任何转发头。"""
    value = (host or "").strip().lower()
    return value in ("127.0.0.1", "::1", "localhost") or value.startswith("127.")


def _mount_static(app: FastAPI) -> None:
    """只挂 web/static；目录不存在时保持 API 模式，不把仓库根暴露出去。"""
    static_dir = Path(ROOT_DIR) / "web" / "static"
    if static_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="static")


async def event_stream(hub: StreamHub, last_event_id=None):
    """SSE 事件生成器：先重连回放 / 全量快照，之后增量推送 + 15 秒心跳。"""
    queue = hub.subscribe()
    try:
        yield "retry: %d\n\n" % SSE_RETRY_MS

        last_id = _parse_last_event_id(last_event_id)
        initial = hub.replay(last_id) if last_id is not None else None
        if initial is None:
            initial = await hub.ensure_snapshot()

        for message in initial:
            yield _format_sse(message)
        if initial:
            # ensure_snapshot 的广播与本连接的直接下发可能重叠，丢掉重复项。
            cutoff = max(message["id"] for message in initial)
            pending = []
            while True:
                try:
                    pending.append(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            for queued in pending:
                if queued["id"] > cutoff:
                    queue.put_nowait(queued)

        while True:
            try:
                message = await asyncio.wait_for(
                    queue.get(), timeout=HEARTBEAT_INTERVAL_SECONDS
                )
            except asyncio.TimeoutError:
                yield ": keep-alive\n\n"
                payload = json.dumps(hub.heartbeat_payload(), ensure_ascii=False)
                yield "event: heartbeat\ndata: %s\n\n" % payload
                continue
            yield _format_sse(message)
    finally:
        hub.unsubscribe(queue)


def create_app(db_path=None, start_broadcaster: bool = True, breadth_dir=None) -> FastAPI:
    """创建 FastAPI 应用；测试可传 ``start_broadcaster=False`` 避免后台任务。"""
    resolved_db = str(Path(db_path or default_db_path()).expanduser())
    hub = StreamHub(resolved_db)

    async def breadth_loop() -> None:
        """独立采集循环：只读日线 + 写 config/，异常不拖垮 Web。

        间隔自适应：有新鲜实时快照时缩到几秒（默认 5 秒），否则回到 180 秒的日线节奏，
        避免盘中还在按盘后频率刷「市场温度」。
        """
        while True:
            try:
                await asyncio.to_thread(
                    breadth.collect_and_store, tdx_root=None, directory=breadth_dir, min_gap=0
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - 依赖运行环境
                LOGGER.exception("市场温度采集异常，下一轮重试")
            await asyncio.sleep(breadth.effective_interval())

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        task = None
        breadth_task = None
        if start_broadcaster:
            task = asyncio.create_task(hub.run())
            if breadth.scan_enabled():
                breadth_task = asyncio.create_task(breadth_loop())
        try:
            yield
        finally:
            for pending in (task, breadth_task):
                if pending is not None:
                    pending.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await pending

    app = FastAPI(
        title="Trader Read-only Web",
        version="0.1",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.hub = hub
    app.state.breadth_dir = str(breadth_dir) if breadth_dir else None

    # ---- 健康检查 ----

    @app.get("/api/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/api/readyz")
    def readyz():
        return build_readyz(resolved_db)

    # ---- 只读数据 ----

    @app.get("/api/overview")
    def api_overview():
        return query_view(resolved_db, build_overview, unavailable_overview)

    @app.get("/api/positions")
    def api_positions():
        return query_view(resolved_db, build_positions_payload, unavailable_positions)

    @app.get("/api/equity")
    def api_equity(days: str = Query("90")):
        return query_view(
            resolved_db,
            build_equity_payload,
            lambda: unavailable_equity(days),
            days,
        )

    @app.get("/api/status")
    def api_status():
        return query_view(resolved_db, build_status_payload, unavailable_status)

    @app.get("/api/events")
    def api_events(since_id: Optional[str] = Query(None), limit: int = Query(200)):
        return query_view(
            resolved_db,
            build_events_payload,
            unavailable_events,
            since_id,
            limit,
        )

    # ---- 自动选股（只读；不触发选股、不写库） ----

    @app.get("/api/picks")
    def api_picks(
        date: Optional[str] = Query(None),
        batch: str = Query("funnel"),
        level: Optional[str] = Query(None),
    ):
        return query_view(
            resolved_db,
            build_picks_payload,
            lambda: unavailable_picks(date, batch, level),
            date,
            batch,
            level,
        )

    @app.get("/api/funnel")
    def api_funnel(days: str = Query("30")):
        return query_view(
            resolved_db,
            build_funnel_payload,
            lambda: unavailable_funnel(days),
            days,
        )

    @app.get("/api/pick-stats")
    def api_pick_stats(
        batch: str = Query("funnel"),
        group_by: str = Query("level"),
        date_from: Optional[str] = Query(None, alias="from"),
        date_to: Optional[str] = Query(None, alias="to"),
    ):
        return query_view(
            resolved_db,
            build_pick_stats_payload,
            lambda: unavailable_pick_stats(batch, group_by, date_from, date_to),
            batch,
            group_by,
            date_from,
            date_to,
        )

    @app.post("/api/picks/refresh")
    def api_picks_refresh(request: Request):
        """打开选股页时触发一次导入；写库只发生在隔离子进程。

        只接受本机回环来源，不接受任何路径参数：来源目录来自
        ``PICKER_DIR`` / ``PICKER_TDX`` 环境变量或部署文档缺省值。
        """
        host = request.client.host if request.client else ""
        if not _is_loopback(host):
            return JSONResponse(
                status_code=403,
                content={
                    "status": "error",
                    "imported": 0,
                    "duration_ms": 0,
                    "message": "仅允许本机调用该接口",
                },
            )
        return refresh_picks(resolved_db)

    # ---- 市场温度（冰点/沸点）：只读日线 + 只写 config/，与状态库无关 ----

    @app.get("/api/breadth")
    def api_breadth():
        try:
            return breadth.build_payload(directory=breadth_dir)
        except Exception:  # pragma: no cover - 兜底，页面要能显示原因
            LOGGER.exception("市场温度数据组装失败")
            return breadth.unavailable_payload()

    @app.get("/api/breadth/config")
    def api_breadth_config():
        try:
            return breadth.config_payload_for_page(directory=breadth_dir)
        except Exception:  # pragma: no cover - 同上
            LOGGER.exception("市场温度配置读取失败")
            return {
                "status": "error",
                "message": "阈值配置不可读",
                "indices": [],
                "config": {"source": "invalid", "path": "", "error": "", "updated_at": None, "enabled": True},
            }

    @app.post("/api/breadth/config")
    def api_breadth_config_save(body: dict, request: Request):
        """保存阈值：只写 ``config/breadth.json``，不写状态库。"""
        host = request.client.host if request.client else ""
        if not _is_loopback(host):
            return JSONResponse(
                status_code=403,
                content={"status": "error", "message": "仅允许本机调用该接口"},
            )
        try:
            saved = breadth.save_config(body, override=breadth_dir)
        except breadth.ConfigError as exc:
            return JSONResponse(
                status_code=400,
                content={"status": "error", "message": str(exc)},
            )
        except Exception:  # pragma: no cover - 兜底
            LOGGER.exception("市场温度阈值保存失败")
            return JSONResponse(
                status_code=500,
                content={"status": "error", "message": "阈值保存失败"},
            )
        changes = breadth.reevaluate_and_store(directory=breadth_dir)
        payload = breadth.build_payload(directory=breadth_dir, config_payload=saved)
        return {
            "status": "ok",
            "message": "阈值已保存" + ("，状态变化 %d 条" % len(changes) if changes else "，状态未变化"),
            "changes": len(changes),
            "data": payload,
        }

    @app.post("/api/breadth/latch")
    def api_breadth_latch_release(body: dict, request: Request):
        """手动解除锁存（本机）：只改 config/ 下的状态文件与留痕。"""
        host = request.client.host if request.client else ""
        if not _is_loopback(host):
            return JSONResponse(
                status_code=403,
                content={"status": "error", "message": "仅允许本机调用该接口"},
            )
        code = body.get("code") if isinstance(body, dict) else None
        if code is not None:
            code = str(code).strip() or None
            if code and code not in breadth.DEF_BY_CODE:
                return JSONResponse(
                    status_code=400,
                    content={"status": "error", "message": "不支持的指数代码：%s" % code},
                )
        try:
            result = breadth.manual_release(code=code, directory=breadth_dir)
        except Exception:  # pragma: no cover - 兜底
            LOGGER.exception("市场温度手动解除失败")
            return JSONResponse(
                status_code=500,
                content={"status": "error", "message": "手动解除失败"},
            )
        result["data"] = breadth.build_payload(directory=breadth_dir)
        return result

    @app.post("/api/breadth/refresh")
    def api_breadth_refresh(request: Request):
        """立即采集一次（本机；10 秒节流 + 跨进程单飞）。"""
        host = request.client.host if request.client else ""
        if not _is_loopback(host):
            return JSONResponse(
                status_code=403,
                content={"status": "error", "message": "仅允许本机调用该接口"},
            )
        result = breadth.collect_and_store(
            directory=breadth_dir,
            min_gap=breadth.DEFAULT_REFRESH_GAP,
        )
        result["data"] = breadth.build_payload(directory=breadth_dir)
        return result

    # ---- SSE ----

    @app.get("/api/stream")
    async def api_stream(request: Request):
        return StreamingResponse(
            event_stream(hub, request.headers.get("last-event-id")),
            media_type="text/event-stream",
            headers=dict(SSE_HEADERS),
        )

    _mount_static(app)
    return app
